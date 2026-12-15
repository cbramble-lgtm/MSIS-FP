"""Typed change requests, such as "move the Summit order up a week".

In production a language model (Azure OpenAI through SAP Generative AI Hub, with Joule as the front door) reads the
request and turns it into a structured move, and the planning solver checks it. In this prototype
a small rule based parser plays the language model, so the demo works offline and gives the same
answer every time. Either way the assistant only drafts: a person previews and accepts every change,
and it can never touch the 7 day freeze (agent level 5: never).
"""
import re
from datetime import date, timedelta

import clock
import scheduler

MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                      "nov", "dec"], start=1)}
NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}

EXAMPLES = ["move the Summit order up a week", "move 1042 to Dec 22", "swap 1150 and 1152",
            "rush order 1131", "push 1120 back 2 days"]


def _find_orders(world, seats, text):
    by_no = {o["order_no"]: o for o in world.orders.values()}
    found = [by_no[n] for n in re.findall(r"\b(\d{4})\b", text) if n in by_no]
    if found:
        return found, None
    on_chart = {s["order_id"] for s in seats.values() if s and s.get("order_id")}
    for dealer in world.dealers.values():
        first = dealer["name"].split()[0].lower()
        if re.search(r"\b" + re.escape(first) + r"\b", text):
            orders = sorted((o for o in world.orders.values()
                             if o["dealer_id"] == dealer["dealer_id"] and o["order_id"] in on_chart),
                            key=lambda o: o["order_no"])
            return orders, dealer
    return [], None


def _parse_date(text):
    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if m:
        return date.fromisoformat(m.group(1))
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (\d{1,2})\b", text)
    if m:
        month, day = MONTHS[m.group(1)], int(m.group(2))
        year = clock.today().year if month >= clock.today().month else clock.today().year + 1
        return date(year, month, day)
    m = re.search(r"\b(\d{1,2})/(\d{1,2})\b", text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = clock.today().year if month >= clock.today().month else clock.today().year + 1
        return date(year, month, day)
    return None


def _shift(text):
    m = re.search(r"\b(up|earlier|forward|sooner|ahead|back|later|out)\b(?: by)? (\d+|a|an|one|two|three|four|five) "
                  r"(week|day)s?", text)
    if not m:
        return None
    n = int(m.group(2)) if m.group(2).isdigit() else NUMBERS[m.group(2)]
    days = n * (7 if m.group(3) == "week" else 1)
    return -days if m.group(1) in ("up", "earlier", "forward", "sooner", "ahead") else days


def _where(seats, order_id):
    for k, s in seats.items():
        if s and s.get("order_id") == order_id:
            return k
    return None


def _nearest_day(world, target):
    """Closest build day to the target date that is outside the freeze."""
    open_days = [x for x in world.days if not clock.is_frozen(x)]
    if not open_days:
        return None
    return min(open_days, key=lambda x: (abs((date.fromisoformat(x) - target).days), x))


def _pick_seat(world, seats, line_id, day, protect):
    """Best seat on a day for an incoming truck: open, then forecast-held, then the truck with the most slack."""
    keys = [(line_id, day, s) for s in range(1, world.lines[line_id]["slots_per_day"] + 1)]
    for k in keys:
        if not seats.get(k):
            return k
    for k in keys:
        if seats[k].get("forecast"):
            return k
    movable = [k for k in keys if seats[k].get("order_id") not in protect]
    if not movable:
        return None
    return max(movable, key=lambda k: (world.orders[seats[k]["order_id"]]["due_date"], k[2]))


def plan(world, seats, text):
    """Turn a typed request into a list of seat swaps. Returns dict(ok, message, moves)."""
    t = " " + text.lower().strip() + " "
    orders, dealer = _find_orders(world, seats, t)
    if not orders:
        return {"ok": False, "moves": [], "message": "I could not find an order number or dealer name in that. "
                "Try something like: " + "; ".join(EXAMPLES[:3]) + "."}

    if re.search(r"\bswap\b", t):
        if len(orders) < 2:
            return {"ok": False, "moves": [], "message": "To swap I need two order numbers."}
        a, b = _where(seats, orders[0]["order_id"]), _where(seats, orders[1]["order_id"])
        if not a or not b:
            return {"ok": False, "moves": [], "message": "One of those orders is not on this schedule."}
        if a[0] != b[0]:
            return {"ok": False, "moves": [], "message": "Those trucks are built on different lines, so they cannot swap."}
        if clock.is_frozen(a[1]) or clock.is_frozen(b[1]):
            return _frozen_refusal()
        return {"ok": True, "moves": [[list(a), list(b)]],
                "message": f"Swap SO {orders[0]['order_no']} ({clock.nice(a[1])}) with SO {orders[1]['order_no']} "
                           f"({clock.nice(b[1])})."}

    shift = _shift(t)
    target = _parse_date(t)
    rush = re.search(r"\b(rush|asap|as soon as possible|first open|earliest)\b", t) is not None
    if shift is None and target is None and not rush:
        return {"ok": False, "moves": [], "message": "I found the order but not what to do with it. Say a date "
                "(to Dec 22), a shift (up a week, back 2 days), rush, or swap."}

    work = dict(seats)
    moves, notes = [], []
    protect = {o["order_id"] for o in orders}
    for o in orders:
        here = _where(work, o["order_id"])
        if here is None:
            notes.append(f"SO {o['order_no']} is not on this schedule, so I skipped it.")
            continue
        if clock.is_frozen(here[1]):
            notes.append(f"SO {o['order_no']} is inside the 7 day freeze, so I left it alone.")
            continue
        if rush:
            want = date.fromisoformat(clock.build_days()[0])
        elif target is not None:
            want = target
        else:
            want = date.fromisoformat(here[1]) + timedelta(days=shift)
        day = _nearest_day(world, want)
        if day is None:
            continue
        if clock.is_frozen(want.isoformat()) and not rush and want < clock.freeze_end():
            notes.append(f"{clock.nice(want)} is inside the freeze, so SO {o['order_no']} goes to the first open day, "
                         f"{clock.nice(day)}.")
        if day == here[1]:
            notes.append(f"SO {o['order_no']} is already on {clock.nice(day)}.")
            continue
        to = _pick_seat(world, work, here[0], day, protect)
        if to is None:
            notes.append(f"No seat could be freed on {clock.nice(day)} for SO {o['order_no']}.")
            continue
        bumped = work.get(to)
        work = scheduler.swap(work, here, to)
        moves.append([list(here), list(to)])
        line = f"SO {o['order_no']}: {clock.nice(here[1])} to {clock.nice(day)}"
        if bumped and bumped.get("order_id"):
            line += f", and SO {world.orders[bumped['order_id']]['order_no']} moves to {clock.nice(here[1])} to make room"
        elif bumped and bumped.get("forecast"):
            line += " (takes a seat held for Forkcast demand)"
        notes.append(line + ".")
    who = f"{dealer['name']} ({len(orders)} orders)" if dealer else ", ".join("SO " + o["order_no"] for o in orders)
    if not moves:
        return {"ok": False, "moves": [], "message": f"Nothing to move for {who}. " + " ".join(notes)}
    return {"ok": True, "moves": moves, "message": f"Plan for {who}: " + " ".join(notes)}


def _frozen_refusal():
    return {"ok": False, "moves": [], "message": "That truck is inside the 7 day freeze. The assistant can never move "
            "frozen seats (agent level 5). A manager can move it by hand and must give a reason."}


def apply(seats, moves):
    for a, b in moves:
        seats = scheduler.swap(seats, tuple(a), tuple(b))
    return seats
