"""ProdTogo's scheduling engine.

This is the "planning solver" from our design. In production it runs as ProdTogo's own service on BTP
and writes planned orders through released SAP APIs. PP/DS could take over after the move to S/4HANA.
The language model only explains results and reads typed requests. Here it is a small,
deterministic heuristic so every run gives the same answer and every seat can be explained.

A schedule is a dict of seats: (line_id, build_date, slot) -> {"order_id": id} or
{"forecast": model_code} or None for an open seat.
"""
from collections import defaultdict
from datetime import date, timedelta

import clock

PAINT_NAMES = {"STD": "Standard", "YEL": "Safety yellow", "BLU": "Custom blue"}

OBJECTIVES = {
    "on_time": {"label": "Most on time orders", "late": 60, "slack": 1.0, "risk": 6, "hard": 10,
                "ot": 0.3, "chg": 3, "issue": 12, "mix": 2},
    "smooth": {"label": "Smoothest mix", "late": 20, "slack": 0.4, "risk": 10, "hard": 60,
               "ot": 2.0, "chg": 25, "issue": 40, "mix": 10, "hard_cap": 2},
    "least_ot": {"label": "Least overtime", "late": 20, "slack": 0.5, "risk": 8, "hard": 40,
                 "ot": 8.0, "chg": 1, "issue": 25, "mix": 2, "hard_cap": 2},
    "repair": {"label": "Fix the flags, keep the plan", "late": 40, "slack": 0.7, "risk": 8, "hard": 30,
               "ot": 1.5, "chg": 8, "issue": 25, "mix": 5},
    "balanced": {"label": "Balanced", "late": 40, "slack": 0.7, "risk": 8, "hard": 30,
                 "ot": 1.5, "chg": 8, "issue": 25, "mix": 5},
}

# Rule flags that a manager must clear (fix or override with a reason) before sign off.
RULES = {
    "HARD_B2B": "Hard to build models back to back",
    "TAKT": "Station past takt time",
    "ISSUE": "Sequence caused a problem before",
}
# A couple of seats are held on purpose before the plain forecast holds, each with a reason the planner can read.
# Every other forecast hold sits after the booked orders on its line.
EARLY_HOLDS = {
    ("L1", "2027-01-12"): {"model": "8FG35U",
                           "reason": "Held for a pending Summit Retail Group rush order (8FG35U, quote sent Dec 11). "
                                     "The dealer confirms by Dec 18. If not, the next booked order moves up."},
    ("L2", "2027-01-05"): {"model": "4260",
                           "reason": "Held for a Keystone Home Centers 4260 waiting on credit approval (expected Dec 22). "
                                     "Parts for it are already counted in."},
}


def hold_reason(key, seat):
    """Why an early hold exists, or None for a plain forecast hold."""
    if not seat or not seat.get("forecast"):
        return None
    r = EARLY_HOLDS.get((key[0], key[1]))
    return r["reason"] if r and r["model"] == seat["forecast"] else None


MAX_PULL_AHEAD_DAYS = 21   # do not build a truck more than 3 weeks before the dealer needs it
RISK_WINDOW_DAYS = 2       # a part that lands less than 2 days before build is "at risk"


def d(x):
    return x if isinstance(x, date) else date.fromisoformat(x)


# ---------------------------------------------------------------- loading the world

class World:
    """Everything the solver reads, loaded once. Mirrors the knowledge graph in kg.py."""

    def __init__(self, conn, params=None, scenario_group=None):
        params = params or {}
        self.params = params
        self.lines = {r["line_id"]: dict(r) for r in conn.execute("SELECT * FROM lines ORDER BY line_id")}
        self.stations = [dict(r) for r in conn.execute("SELECT * FROM stations ORDER BY seq")]
        self.station_names = {s["station_id"]: s["name"] for s in self.stations}
        self.models = {r["model_code"]: dict(r, minutes={}, parts={}) for r in conn.execute("SELECT * FROM models")}
        self.families = {r["family_id"]: dict(r) for r in conn.execute("SELECT * FROM families")}
        for r in conn.execute("SELECT * FROM model_station"):
            self.models[r["model_code"]]["minutes"][r["station_id"]] = r["minutes"]
        self.options = {r["option_code"]: dict(r, parts={}) for r in conn.execute("SELECT * FROM options")}
        for r in conn.execute("SELECT * FROM bom"):
            owner = self.models.get(r["owner"]) or self.options.get(r["owner"])
            owner["parts"][r["part_id"]] = r["qty"]
        for m in self.models.values():
            takt = self.lines[m["line_id"]]["takt_min"]
            m["hard"] = any(v > takt for v in m["minutes"].values())
        self.parts = {r["part_id"]: dict(r) for r in conn.execute("SELECT * FROM parts")}
        self.suppliers = {r["supplier_id"]: dict(r) for r in conn.execute("SELECT * FROM suppliers")}
        self.dealers = {r["dealer_id"]: dict(r) for r in conn.execute("SELECT * FROM dealers")}

        shortage = params.get("shortage") or {}
        self.shipments = []
        for r in conn.execute("SELECT * FROM shipments ORDER BY arrival_date, shipment_id"):
            s = dict(r)
            s["planned_arrival"] = s["arrival_date"]
            if (shortage.get("part_id") == s["part_id"] and int(shortage.get("delay_days", 0)) > 0
                    and shortage.get("asn") in (None, "", s["asn"])):
                s["arrival_date"] = (d(s["arrival_date"]) + timedelta(days=int(shortage["delay_days"]))).isoformat()
            self.shipments.append(s)

        sql = "SELECT * FROM orders WHERE status = 'open'"
        args = ()
        if scenario_group:
            sql += " OR (status = 'what_if' AND scenario_group = ?)"
            args = (scenario_group,)
        self.orders = {r["order_id"]: dict(r) for r in conn.execute(sql, args)}
        self.forecast = defaultdict(int)
        for r in conn.execute("SELECT week_start, model_code, SUM(qty) q FROM forecast GROUP BY 1, 2"):
            self.forecast[(r["week_start"], r["model_code"])] = r["q"]
        # Make to order: booked orders use up the planned demand (PIR) for their due week first.
        # Only what is left becomes a held seat, which is the anticipation part.
        self.planned = dict(self.forecast)
        for o in self.orders.values():
            key = (week_start(o["due_date"]), o["model_code"])
            if key in self.forecast:
                self.forecast[key] = max(0, self.forecast[key] - 1)
        self.issues = [dict(r) for r in conn.execute("SELECT * FROM issues ORDER BY issue_id")]
        self.days = clock.build_days()

    # --- one truck ---
    def truck_options(self, order):
        opts = []
        if order["paint"] != "STD":
            opts.append(order["paint"])
        if order["cold_storage"]:
            opts.append("CS")
        return opts

    def truck_minutes(self, order):
        mins = dict(self.models[order["model_code"]]["minutes"])
        for o in self.truck_options(order):
            opt = self.options[o]
            mins[opt["station_id"]] = mins.get(opt["station_id"], 0) + opt["extra_minutes"]
        return mins

    def truck_parts(self, order):
        parts = dict(self.models[order["model_code"]]["parts"])
        for o in self.truck_options(order):
            for p, q in self.options[o]["parts"].items():
                parts[p] = parts.get(p, 0) + q
        return parts

    def describe(self, order):
        m = self.models[order["model_code"]]["name"]
        extras = [PAINT_NAMES[order["paint"]] + " paint"] if order["paint"] != "STD" else []
        if order["cold_storage"]:
            extras.append("cold storage")
        return m + (" (" + ", ".join(extras) + ")" if extras else "")

    def matching_issues(self, order, prev_order):
        """Past problems that match this truck, alone or right after the truck before it."""
        found = []
        opts = set(self.truck_options(order))
        for i in self.issues:
            if i["model_code"] != order["model_code"]:
                continue
            if i["option_code"] and i["option_code"] not in opts:
                continue
            if i["prev_model"]:
                if prev_order is None or prev_order["model_code"] != i["prev_model"]:
                    continue
            found.append(i)
        return found


# ---------------------------------------------------------------- parts ledger

class Ledger:
    """Walks build days in order and uses up parts, like a simple MRP check."""

    def __init__(self, world):
        self.world = world
        self.used = defaultdict(int)

    def supply(self, part_id, by_date):
        p = self.world.parts[part_id]
        return p["on_hand"] + sum(s["qty"] for s in self.world.shipments
                                  if s["part_id"] == part_id and d(s["arrival_date"]) <= by_date)

    def check(self, parts, build_date):
        """Returns (status, details) where status is ok, risk, or short."""
        build = d(build_date)
        worst, details = "ok", []
        for part_id, qty in sorted(parts.items()):
            need = self.used[part_id] + qty
            full = self.supply(part_id, build - timedelta(days=1))
            safe = self.supply(part_id, build - timedelta(days=RISK_WINDOW_DAYS))
            if full < need:
                status = "short"
                worst = "short"
            elif safe < need:
                status = "risk"
                if worst == "ok":
                    worst = "risk"
            else:
                status = "ok"
            details.append({"part_id": part_id, "qty": qty, "status": status,
                            "next_arrival": self.next_arrival(part_id, need)})
        return worst, details

    def next_arrival(self, part_id, need):
        """The date total supply first covers `need` units, or None if never in the plan."""
        p = self.world.parts[part_id]
        total = p["on_hand"]
        if total >= need:
            return None
        for s in sorted((s for s in self.world.shipments if s["part_id"] == part_id),
                        key=lambda s: s["arrival_date"]):
            total += s["qty"]
            if total >= need:
                return s["arrival_date"]
        return "not planned"

    def consume(self, parts):
        for part_id, qty in parts.items():
            self.used[part_id] += qty


# ---------------------------------------------------------------- seat order helpers

def seat_keys(world):
    """Every seat in build order: day, then slot, then line (both lines run in parallel)."""
    keys = []
    for day in world.days:
        for slot in range(1, max(l["slots_per_day"] for l in world.lines.values()) + 1):
            for line_id, line in world.lines.items():
                if slot <= line["slots_per_day"]:
                    keys.append((line_id, day, slot))
    return keys


def week_start(day):
    x = d(day)
    return (x - timedelta(days=x.weekday())).isoformat()


def pair_overtime(world, line_id, prev_order, order):
    """Minutes over takt when two trucks follow each other at each station (a rolling pair check)."""
    if prev_order is None:
        return 0, None
    takt = world.lines[line_id]["takt_min"]
    a, b = world.truck_minutes(prev_order), world.truck_minutes(order)
    worst, worst_station = 0, None
    for st in world.station_names:
        over = a.get(st, 0) + b.get(st, 0) - 2 * takt
        if over > worst:
            worst, worst_station = over, st
    return worst, worst_station


def changeover(prev_order, order):
    return prev_order is not None and prev_order["paint"] != order["paint"]


# ---------------------------------------------------------------- generate

def pair_cost(world, w, line_id, a, b):
    """Sequencing cost of truck b right after truck a, using the objective's weights."""
    if a is None or b is None:
        return 0
    cost = 0
    if world.models[a["model_code"]]["hard"] and world.models[b["model_code"]]["hard"]:
        cost += w["hard"]
    ot, _ = pair_overtime(world, line_id, a, b)
    cost += w["ot"] * ot
    if changeover(a, b):
        cost += w["chg"]
    if any(i["prev_model"] for i in world.matching_issues(b, a)):
        cost += w["issue"]
    return cost


def sequence_day(world, w, line_id, seats_in_day):
    """Try every order of the trucks in one line-day and keep the cheapest (6 seats = 720 tries)."""
    from itertools import permutations
    orders = [world.orders.get(s["order_id"]) if s and s.get("order_id") else None for s in seats_in_day]

    def total(seq):
        return sum(pair_cost(world, w, line_id, seq[i - 1][1], seq[i][1]) for i in range(1, len(seq)))

    items = list(zip(seats_in_day, orders))
    best, best_cost = items, total(items)
    for perm in permutations(items):
        c = total(perm)
        if c < best_cost - 1e-9:
            best, best_cost = list(perm), c
    return [s for s, _ in best]


def is_priority(world, order, settings):
    dealer = world.dealers[order["dealer_id"]]
    return (order["dealer_id"] in settings.get("priority_dealers", ()) or
            dealer["region"] in settings.get("priority_regions", ()))


def generate(world, objective, frozen_seats=None, sequence=True, settings=None, locked=None):
    """Fill the seat chart. Frozen seats are copied as is and never moved.

    `settings` is what the planning agent passes when it calls the solver as a tool:
      weights           overrides for the objective weights (for example {"chg": 30})
      priority_dealers  dealer ids to pull ahead; priority_regions the same by region
      priority_boost    how hard to pull them ahead (cost points, default 45)
      deadlines         {order_no: "YYYY-MM-DD"} must build by this date
    """
    settings = settings or {}
    w = dict(OBJECTIVES[objective])
    w.update(settings.get("weights") or {})
    by_no = {o["order_no"]: o["order_id"] for o in world.orders.values()}
    deadlines = {by_no[k]: v for k, v in (settings.get("deadlines") or {}).items() if k in by_no}
    boost = settings.get("priority_boost", 45)
    frozen_seats = frozen_seats or {}
    locked = set(locked or ())

    def fixed(k):
        """Seats the solver must keep: inside the freeze, or locked by a person (re-solve from here)."""
        return bool(frozen_seats) and (clock.is_frozen(k[1]) or k in locked)
    seats = {}
    placed = set()
    ledger = Ledger(world)
    forecast_left = dict(world.forecast)
    keys = seat_keys(world)
    day_model_count = defaultdict(int)

    for key in keys:
        line_id, day, slot = key
        if fixed(key):
            seat = frozen_seats.get(key)
            seats[key] = seat
            if seat and seat.get("order_id") in world.orders:
                order = world.orders[seat["order_id"]]
                placed.add(order["order_id"])
                ledger.consume(world.truck_parts(order))
                day_model_count[(line_id, day, order["model_code"])] += 1
            continue

        early = EARLY_HOLDS.get((line_id, day))
        if early and slot == world.lines[line_id]["slots_per_day"]:
            seats[key] = {"forecast": early["model"]}
            continue

        prev = seats.get((line_id, day, slot - 1))
        prev_order = world.orders.get(prev["order_id"]) if prev and prev.get("order_id") else None
        best, best_cost = None, None
        for order in world.orders.values():
            if order["order_id"] in placed:
                continue
            if world.models[order["model_code"]]["line_id"] != line_id:
                continue
            due = deadlines.get(order["order_id"], order["due_date"])
            slack = (d(due) - d(day)).days
            priority = is_priority(world, order, settings)
            if slack > MAX_PULL_AHEAD_DAYS + (14 if priority else 0):
                continue
            status, _ = ledger.check(world.truck_parts(order), day)
            if status == "short":
                continue
            cost = w["late"] * max(0, -slack) + w["slack"] * max(0, slack)
            if order["priority"] == "rush" or order["order_id"] in deadlines:
                cost -= 40
            if priority:
                cost -= boost
            if status == "risk":
                cost += w["risk"]
            if prev_order is not None:
                if world.models[prev_order["model_code"]]["hard"] and world.models[order["model_code"]]["hard"]:
                    cost += w["hard"]
                ot, _ = pair_overtime(world, line_id, prev_order, order)
                cost += w["ot"] * ot
                if changeover(prev_order, order):
                    cost += w["chg"]
            if any(i["prev_model"] for i in world.matching_issues(order, prev_order)):
                cost += w["issue"]
            same = day_model_count[(line_id, day, order["model_code"])]
            if same >= 3:
                cost += w["mix"] * (same - 2)
            if world.models[order["model_code"]]["hard"]:
                hard_today = sum(day_model_count[(line_id, day, mc)] for mc, mm in world.models.items() if mm["hard"])
                if hard_today >= w.get("hard_cap", 99):
                    continue
                if hard_today >= 3:
                    cost += w["hard"] * 2
            rank = (cost, order["due_date"], order["order_no"])
            if best_cost is None or rank < best_cost:
                best, best_cost = order, rank

        if best is not None:
            seats[key] = {"order_id": best["order_id"]}
            placed.add(best["order_id"])
            ledger.consume(world.truck_parts(best))
            day_model_count[(line_id, day, best["model_code"])] += 1
            continue

        # No real order fits: hold the seat for Forkcast demand if any is left for this week.
        wk = week_start(day)
        options = sorted(((forecast_left.get((wk, m), 0), m) for m, row in world.models.items()
                          if row["line_id"] == line_id), reverse=True)
        if options and options[0][0] > 0:
            forecast_left[(wk, options[0][1])] -= 1
            seats[key] = {"forecast": options[0][1]}
        else:
            seats[key] = None

    # Auto seat: every booked order due in the horizon gets a seat. If the best pass left one out,
    # it takes the first forecast hold or open seat on its line once its parts are there.
    last_day = d(world.days[-1])
    waiting = sorted((o for o in world.orders.values()
                      if o["order_id"] not in placed and d(o["due_date"]) <= last_day),
                     key=lambda o: (o["due_date"], o["order_no"]))
    for order in waiting:
        line_id = world.models[order["model_code"]]["line_id"]
        free = [k for k in keys if k[0] == line_id and not fixed(k)
                and not (seats.get(k) or {}).get("order_id")]
        if not free:
            continue
        for key in free:
            if key[0] != line_id or fixed(key):
                continue
            seat = seats.get(key)
            if seat and seat.get("order_id"):
                continue
            status, _ = ledger.check(world.truck_parts(order), key[1])
            if status == "short":
                continue
            seats[key] = {"order_id": order["order_id"]}
            placed.add(order["order_id"])
            ledger.consume(world.truck_parts(order))
            break
        else:
            # parts look tight everywhere: still seat it in the last open seat, so it shows on the chart
            # as a parts flag instead of sitting in a list
            key = free[-1]
            seats[key] = {"order_id": order["order_id"]}
            placed.add(order["order_id"])
            ledger.consume(world.truck_parts(order))

    compact_holds(world, seats, keys, fixed, settings)

    if sequence:
        for line_id, line in world.lines.items():
            for day in world.days:
                keys_day = [(line_id, day, sl) for sl in range(1, line["slots_per_day"] + 1)]
                if any(fixed(k) for k in keys_day):
                    continue
                new = sequence_day(world, w, line_id, [seats.get(k) for k in keys_day])
                for k, seat in zip(keys_day, new):
                    seats[k] = seat
    if frozen_seats:
        # repair pass: clear the yellow and rule flags the greedy pass left behind
        seats, _ = improve(world, seats, {k for k in keys if fixed(k)}, budget=2.0)
    return seats


def compact_holds(world, seats, keys, fixed, settings):
    """Booked orders first, plain forecast holds after. Each early hold or open seat takes the soonest due
    booked order from later on its line, if it is due within the pull ahead window and no seat turns red."""
    def score():
        _, m, _ = evaluate(world, seats)
        return m["red"], m["late"]
    base = score()
    for line_id in world.lines:
        lk = [k for k in keys if k[0] == line_id and not fixed(k)]
        for i, k in enumerate(lk):
            s = seats.get(k)
            if (s and s.get("order_id")) or hold_reason(k, s):
                continue
            later = []
            for j in range(i + 1, len(lk)):
                t = seats.get(lk[j])
                if t and t.get("order_id"):
                    o = world.orders[t["order_id"]]
                    reach = MAX_PULL_AHEAD_DAYS + (14 if is_priority(world, o, settings or {}) else 0)
                    # a truck already seated past its due date is waiting on parts, so it cannot come earlier
                    if d(o["due_date"]) >= d(lk[j][1]) and (d(o["due_date"]) - d(k[1])).days <= reach:
                        later.append((o["due_date"], o["order_no"], lk[j]))
            for _, _, kj in sorted(later)[:6]:
                seats[k], seats[kj] = seats.get(kj), seats.get(k)
                now = score()
                if now[0] <= base[0] and now[1] <= base[1]:
                    base = now
                    break
                seats[k], seats[kj] = seats.get(kj), seats.get(k)


# ---------------------------------------------------------------- evaluate

def evaluate(world, seats, overrides=()):
    """Score every seat and the whole schedule. `overrides` is a set of (order_id, rule_code)."""
    overrides = set(overrides)
    ledger = Ledger(world)
    result = {}
    m = defaultdict(int)
    placed = set()
    for key in seat_keys(world):
        line_id, day, slot = key
        seat = seats.get(key)
        frozen = clock.is_frozen(day)
        info = {"key": key, "line_id": line_id, "day": day, "slot": slot, "frozen": frozen,
                "order": None, "forecast": None, "flags": [], "parts": [], "status": "open",
                "needs_override": [], "hold_reason": None}
        result[key] = info
        if not seat:
            m["open"] += 1
            continue
        if seat.get("forecast"):
            info["forecast"] = seat["forecast"]
            info["hold_reason"] = hold_reason(key, seat)
            info["status"] = "planned"
            m["planned"] += 1
            continue
        order = world.orders.get(seat["order_id"])
        if order is None:
            info["status"] = "open"
            m["open"] += 1
            continue
        info["order"] = order
        placed.add(order["order_id"])
        m["scheduled"] += 1
        parts = world.truck_parts(order)
        pstatus, pdetails = ledger.check(parts, day)
        info["parts"] = pdetails
        if pstatus != "short":
            ledger.consume(parts)

        prev = seats.get((line_id, day, slot - 1))
        prev_order = world.orders.get(prev["order_id"]) if prev and prev.get("order_id") else None
        flags = []
        if pstatus == "short":
            short = [p for p in pdetails if p["status"] == "short"]
            flags.append({"code": "PART_SHORT", "level": "red",
                          "text": "Short: " + ", ".join(world.parts[p["part_id"]]["name"] +
                                                       f" (next arrival {p['next_arrival']})" for p in short)})
            m["red"] += 1
        risk_ok = False
        if pstatus == "risk":
            risky = [p for p in pdetails if p["status"] == "risk"]
            risk_ok = (order["order_id"], "PART_RISK") in overrides
            flags.append({"code": "PART_RISK", "level": "yellow", "overridden": risk_ok,
                          "text": "At risk: " + ", ".join(world.parts[p["part_id"]]["name"] +
                                                         f" lands {p['next_arrival']}" for p in risky)
                          + (". Planner kept it: the part is expected on time." if risk_ok else "")})
            if not risk_ok:
                m["risk"] += 1
        if prev_order is not None:
            if world.models[prev_order["model_code"]]["hard"] and world.models[order["model_code"]]["hard"]:
                flags.append({"code": "HARD_B2B", "level": "rule",
                              "text": f"Hard build right after another hard build ({prev_order['order_no']})"})
            ot, st = pair_overtime(world, line_id, prev_order, order)
            if ot > 0:
                flags.append({"code": "TAKT", "level": "rule",
                              "text": f"{world.station_names[st]} runs {ot} min past takt with the truck before it"})
                m["overtime"] += ot
            if changeover(prev_order, order):
                m["changeovers"] += 1
                info["changeover"] = True
        for issue in world.matching_issues(order, prev_order):
            if issue["prev_model"]:
                flags.append({"code": "ISSUE", "level": "rule", "issue": issue,
                              "text": f"Past problem {issue['code']} after a {world.models[issue['prev_model']]['name']}: "
                                      f"{issue['title']}"})
            else:
                flags.append({"code": "WARN", "level": "warn", "issue": issue,
                              "text": f"Build error warning {issue['code']}: {issue['title']}. "
                                      f"Shown to the line lead at {world.station_names[issue['station_id']]}."})
                m["warnings"] += 1
        if d(day) > d(order["due_date"]):
            flags.append({"code": "LATE", "level": "yellow",
                          "text": f"Builds {(d(day) - d(order['due_date'])).days} days after the dealer due date"})
            m["late"] += 1
        else:
            m["on_time"] += 1

        for f in flags:
            if f["level"] == "rule":
                f["overridden"] = (order["order_id"], f["code"]) in overrides
                if f["overridden"]:
                    m["overridden"] += 1
                else:
                    info["needs_override"].append(f["code"])
                    m["rule_flags"] += 1
        info["flags"] = flags
        if pstatus == "short":
            info["status"] = "red"
        elif (pstatus == "risk" and not risk_ok) or info["needs_override"] or any(f["code"] == "LATE" for f in flags):
            info["status"] = "yellow"
        else:
            info["status"] = "green"

    last_day = d(world.days[-1])
    unscheduled = [o for o in world.orders.values()
                   if o["order_id"] not in placed and d(o["due_date"]) <= last_day]
    m["unscheduled"] = len(unscheduled)
    m["seats"] = len(result)
    m["flagged"] = sum(1 for i in result.values() if i["status"] in ("yellow", "red"))
    m["on_time_pct"] = round(100 * m["on_time"] / m["scheduled"]) if m["scheduled"] else 0
    m["score"] = round(m["late"] * 10 + m["unscheduled"] * 12 + m["rule_flags"] * 6 +
                       m["changeovers"] * 1.5 + m["overtime"] / 5 + m["risk"] * 8 + m["red"] * 25, 1)
    return result, dict(m), unscheduled


# ---------------------------------------------------------------- explain and suggest

def explain(world, info, seats):
    """Plain sentences for 'why is this truck in this seat'. In production a language model words this from the same facts."""
    order = info["order"]
    if order is None:
        if info["forecast"]:
            why = hold_reason(info["key"], {"forecast": info["forecast"]})
            if why:
                return [why]
            return [f"No confirmed dealer order fit this seat, so it is held for Forkcast demand "
                    f"({world.models[info['forecast']]['name']}). A real order replaces it when one comes in, "
                    f"and Instant Quote can offer this seat as a build window."]
        return ["Open seat. No order or forecast demand fits here yet, so Instant Quote can offer it."]
    out = []
    if info["status"] == "red":
        out.append("This seat is red: a part will not land before the build date. It was seated before the "
                   "shortage was known, and it sits inside the freeze, so only a manager can move it.")
    slack = (d(order["due_date"]) - d(info["day"])).days
    if slack >= 0:
        out.append(f"The dealer needs it by {clock.nice(order['due_date'])}, so this seat leaves {slack} days of slack.")
    else:
        out.append(f"This seat is {-slack} days after the dealer due date. No earlier seat had its parts and rules clear.")
    if order["priority"] == "rush":
        out.append("It is a rush order, so the scheduler pulled it as early as parts allowed.")
    covered = [p for p in info["parts"] if p["status"] == "ok"]
    if info["parts"] and len(covered) == len(info["parts"]) and info["status"] != "red":
        out.append(f"All {len(covered)} key parts are covered by stock or shipments that land at least "
                   f"{RISK_WINDOW_DAYS} days before the build.")
    prev = seats.get((info["line_id"], info["day"], info["slot"] - 1))
    prev_order = world.orders.get(prev["order_id"]) if prev and prev.get("order_id") else None
    if prev_order:
        ot, _ = pair_overtime(world, info["line_id"], prev_order, order)
        if ot == 0:
            out.append(f"It follows {prev_order['order_no']} ({world.models[prev_order['model_code']]['name']}), "
                       f"and every station stays inside takt time.")
        if not changeover(prev_order, order):
            out.append("Same paint as the truck before it, so there is no paint changeover.")
    if not any(f["code"] == "ISSUE" for f in info["flags"]):
        out.append("The knowledge graph has no past build problems for this combination.")
    if info["frozen"]:
        out.append("This seat is inside the 7 day freeze. The AI will not move it, and dealer spec changes are closed.")
    return out


def swap_suggestions(world, seats, key, overrides=(), limit=3):
    """For a red (short) seat, find swaps on the same line that clear the shortage without creating a new one.
    Prefers swaps that add the fewest rule flags, then the nearest date."""
    base, base_m, _ = evaluate(world, seats, overrides)
    if base[key]["status"] != "red":
        return []
    line_id = key[0]
    found = []
    for other in seat_keys(world):
        if other == key or other[0] != line_id or d(other[1]) <= d(key[1]):
            continue
        trial = swap(seats, key, other)
        res, m, _ = evaluate(world, trial, overrides)
        if m.get("red", 0) < base_m.get("red", 0) and res[other]["status"] != "red":
            found.append({"to": other, "other": seats.get(other), "metrics": m,
                          "new_flags": m.get("rule_flags", 0) - base_m.get("rule_flags", 0)})
            if len(found) >= 12:
                break
    found.sort(key=lambda f: (f["new_flags"], f["to"][1], f["to"][2]))
    return found[:limit]


FIXABLE = ("PART_RISK", "LATE", "HARD_B2B", "TAKT", "ISSUE")


def _open_flags(info):
    return [f for f in info["flags"] if f["code"] in FIXABLE + ("PART_SHORT",) and not f.get("overridden")]


def _clash(world, seats, a, b):
    """True when swapping seats a and b would put a hard build right next to another hard build,
    or pull a hold or open seat up into the booked trucks."""
    def hard(seat):
        oid = (seat or {}).get("order_id")
        return bool(oid) and world.models[world.orders[oid]["model_code"]]["hard"]
    trial = {a: seats.get(b), b: seats.get(a)}
    # a forecast hold or open seat never moves up between booked trucks (no stray holds in the plan)
    for src, dst in ((a, b), (b, a)):
        if not (seats.get(src) or {}).get("order_id") and (dst[1], dst[2]) < (src[1], src[2]):
            return True
    for key in (a, b):
        if not hard(trial[key]):
            continue
        for nb in ((key[0], key[1], key[2] - 1), (key[0], key[1], key[2] + 1)):
            if hard(trial.get(nb, seats.get(nb))):
                return True
    return False


def improve(world, seats, fixed, overrides=(), max_moves=40, window=10, budget=4.0):
    """Repair pass the solver runs after building a draft, and that Re-solve runs after a hand change.
    It walks the flagged trucks (yellow, red, rule flags) and makes the swap on the same line that clears the
    most trouble: a part at risk moves to a seat after the part lands (or trades with a truck that does not
    need it), a late truck trades with an earlier truck that has slack, a sequencing flag trades with a
    neighbor. Seats in `fixed` (freeze, hand placed) never move. Returns the list of swaps made."""
    seats = dict(seats)
    res, m, _ = evaluate(world, seats, overrides)
    score = _trouble(m)
    days = world.days
    moves = []
    tried = set()
    import time
    stop = time.monotonic() + budget   # keep Optimize and Re-solve quick enough for a live demo
    while len(moves) < max_moves and time.monotonic() < stop:
        flagged = [k for k in seat_keys(world) if k not in fixed and res[k]["order"] and _open_flags(res[k])
                   and k not in tried]
        if not flagged:
            break
        k = flagged[0]
        info = res[k]
        codes = {f["code"] for f in _open_flags(info)}
        order = info["order"]
        i = days.index(k[1])
        risky = {p["part_id"] for p in info["parts"] if p["status"] != "ok"}
        cands = []
        line_keys = [x for x in seat_keys(world) if x[0] == k[0] and x not in fixed]
        risk_fix = bool(codes & {"PART_RISK", "PART_SHORT"}) and not codes & {"LATE"}
        for other in line_keys:
            if other == k:
                continue
            j = days.index(other[1])
            mate = seats.get(other)
            mate_order = world.orders.get(mate["order_id"]) if mate and mate.get("order_id") else None
            if risk_fix:
                if j <= i or j > i + window:
                    continue
                # trade with a booked truck that does not need the part (pulling a forecast hold up between
                # booked trucks would leave a stray hold in the plan)
                if not mate_order or risky & set(world.truck_parts(mate_order)):
                    continue
                if d(other[1]) > d(order["due_date"]):
                    continue
            elif "LATE" in codes:
                if j >= i:
                    continue
                if mate_order and d(mate_order["due_date"]) < d(k[1]):
                    continue
            else:
                if abs(j - i) > 3:
                    continue
            if _clash(world, seats, k, other):
                continue
            cands.append(((0, abs(j - i)), k, other))
        if risk_fix:
            # A run of yellows means too many trucks need the part before it lands. Any truck that needs it
            # and builds a little earlier can trade with a later truck that does not, which frees one part
            # for this seat. That spreads the fix out instead of stacking hard builds on one day.
            for a in line_keys:
                ia = days.index(a[1])
                if a == k or ia < i - 4 or a >= k:
                    continue
                oa = (seats.get(a) or {}).get("order_id")
                if not oa or not risky & set(world.truck_parts(world.orders[oa])):
                    continue
                for other in line_keys:
                    j = days.index(other[1])
                    if j <= i or j > i + window or d(other[1]) > d(world.orders[oa]["due_date"]):
                        continue
                    mate = seats.get(other)
                    mate_order = world.orders.get(mate["order_id"]) if mate and mate.get("order_id") else None
                    if not mate_order or risky & set(world.truck_parts(mate_order)):
                        continue
                    if _clash(world, seats, a, other):
                        continue
                    cands.append(((1, j - ia), a, other))
        best = None
        for _, a, other in sorted(cands)[:40]:
            trial = swap(seats, a, other)
            r2, m2, _ = evaluate(world, trial, overrides)
            sc = _trouble(m2)
            if sc < score and (best is None or sc < best[0]):
                best = (sc, (a, other), trial, r2)
                if not _open_flags(r2[other]) and not _open_flags(r2[a]) and not _open_flags(r2[k]):
                    break
        if best is None:
            tried.add(k)
            continue
        score, pair, seats, res = best
        moves.append(pair)
        tried.clear()   # the swap changed the picture, so earlier dead ends may work now
    return seats, moves


def _trouble(m):
    return m.get("red", 0) * 25 + m.get("late", 0) * 10 + m.get("rule_flags", 0) * 6 + m.get("risk", 0) * 8


def fix_suggestion(world, seats, key, overrides=(), window=7, exclude=()):
    """One click AI fix for a yellow or rule flag: the swap on the same line, within about a week and outside
    the freeze, that clears this truck's flags and leaves the schedule better overall. None if nothing works."""
    base, base_m, _ = evaluate(world, seats, overrides)
    info = base[key]
    todo = [f for f in info["flags"] if f["code"] in FIXABLE and not f.get("overridden")]
    if not info["order"] or not todo or clock.is_frozen(key[1]):
        return None
    days = world.days
    i = days.index(key[1])
    if any(f["code"] == "LATE" for f in todo):
        # a late truck needs an earlier seat: look back to the freeze line
        near = set(days[:i])
    else:
        near = set(days[max(0, i - window):i + window + 1])
    best = None
    for other in seat_keys(world):
        if other == key or other[0] != key[0] or other[1] not in near or clock.is_frozen(other[1]) or other in exclude:
            continue
        mate = seats.get(other)
        if mate and mate.get("order_id") and other[1] < key[1] and \
                d(world.orders[mate["order_id"]]["due_date"]) < d(key[1]):
            continue   # that truck would turn late in the later seat
        trial = swap(seats, key, other)
        res, m, _ = evaluate(world, trial, overrides)
        left = [f for f in res[other]["flags"] if f["code"] in FIXABLE and not f.get("overridden")]
        if left or res[other]["status"] == "red":
            continue
        gain = _trouble(base_m) - _trouble(m)
        if gain <= 0:
            continue
        rank = (-gain, abs(days.index(other[1]) - i), other[2])
        if best is None or rank < best[0]:
            best = (rank, other, m)
    if best is None:
        return None
    return {"to": best[1], "other": seats.get(best[1]), "metrics": best[2],
            "clears": [f["code"] for f in todo]}


def swap(seats, a, b):
    new = dict(seats)
    new[a], new[b] = seats.get(b), seats.get(a)
    return new


# ---------------------------------------------------------------- storage

def load_seats(conn, schedule_id):
    seats = {}
    for r in conn.execute("SELECT * FROM assignments WHERE schedule_id = ?", (schedule_id,)):
        key = (r["line_id"], r["build_date"], r["slot"])
        if r["order_id"]:
            seats[key] = {"order_id": r["order_id"]}
        elif r["forecast_model"]:
            seats[key] = {"forecast": r["forecast_model"]}
    return seats


def save_seats(conn, schedule_id, seats):
    conn.execute("DELETE FROM assignments WHERE schedule_id = ?", (schedule_id,))
    for (line_id, day, slot), seat in seats.items():
        if not seat:
            continue
        conn.execute("INSERT INTO assignments (schedule_id, line_id, build_date, slot, order_id, forecast_model) "
                     "VALUES (?,?,?,?,?,?)", (schedule_id, line_id, day, slot, seat.get("order_id"),
                                              seat.get("forecast")))


def load_overrides(conn, schedule_id):
    return {(r["order_id"], r["rule_code"]) for r in
            conn.execute("SELECT order_id, rule_code FROM overrides WHERE schedule_id = ?", (schedule_id,))}


# ---------------------------------------------------------------- shortage recovery options

def resequence(world, seats, overrides=(), max_moves=40):
    """Option A: swap each short truck with a later truck that does not need the part."""
    moves = []
    for _ in range(max_moves):
        result, _, _ = evaluate(world, seats, overrides)
        red = [k for k, i in result.items() if i["status"] == "red"]
        done = False
        for key in red:
            sugg = swap_suggestions(world, seats, key, overrides, limit=1)
            if sugg:
                seats = swap(seats, key, sugg[0]["to"])
                moves.append((key, sugg[0]["to"]))
                done = True
                break
        if not done:
            break
    return seats, moves


def hold_open(world, seats, overrides=()):
    """Option C: move each short truck to the first open or forecast seat after its parts land,
    and leave its old seat empty. Costs output in the freeze week but moves nobody else."""
    result, m, _ = evaluate(world, seats, overrides)
    moves = []
    for key in sorted(k for k, i in result.items() if i["status"] == "red"):
        info = result[key]
        land = max((p["next_arrival"] for p in info["parts"] if p["status"] == "short" and p["next_arrival"]
                    and p["next_arrival"] != "not planned"), default=None)
        if land is None:
            continue
        for k in seat_keys(world):
            if k[0] != key[0] or k[1] <= land or clock.is_frozen(k[1]):
                continue
            target = seats.get(k)
            if not target or target.get("forecast"):
                trial = dict(seats)
                trial[k] = trial[key]
                trial[key] = None
                _, m2, _ = evaluate(world, trial, overrides)
                if m2["red"] >= m["red"]:   # the late seat would only push the shortage onto another truck
                    continue
                seats, m = trial, m2
                moves.append((key, k))
                break
    return seats, moves


def expedite(world, seats, overrides, part_id):
    """Option B: how many units would have to arrive early, and by when, to clear every short seat."""
    result, _, _ = evaluate(world, seats, overrides)
    red = [i for i in result.values() if i["status"] == "red" and any(p["part_id"] == part_id for p in i["parts"])]
    if not red:
        return None
    qty = sum(world.truck_parts(i["order"]).get(part_id, 0) for i in red)
    first = min(i["day"] for i in red)
    by = max(d(first) - timedelta(days=RISK_WINDOW_DAYS), clock.today() + timedelta(days=1)).isoformat()
    world.shipments.append({"shipment_id": -1, "part_id": part_id, "qty": qty, "arrival_date": by,
                            "planned_arrival": by, "asn": "EXPEDITE"})
    try:
        _, m, _ = evaluate(world, seats, overrides)
    finally:
        world.shipments.pop()
    return {"qty": qty, "by": by, "metrics": m}
