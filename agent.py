"""The ProdTogo planning agent: language in, solver settings out.

This is the "LLM plus solver" pattern. The agent never writes the schedule itself. It:
  1. reads what the planner typed and turns it into settings for one tool, prodtogo.solve
  2. calls the deterministic solver (scheduler.generate) with those settings
  3. compares the new schedule with the old one and explains the tradeoffs in plain sentences
A person then accepts or discards the result, and a manager still signs off.

In production step 1 and step 3 are a language model (Azure OpenAI through SAP Generative AI Hub on
SAP AI Core, swappable, called from a CAP backend on BTP, with Joule as the front door), and step 2 is
ProdTogo's own solver on BTP. PP/DS could take over after the move to S/4HANA. In this prototype step 1 is a keyword parser that fills the same
tool schema, so the demo works offline and gives the same answer every time.
"""
import re
from datetime import date

import clock
import scheduler

TOOL_NAME = "prodtogo.solve"
TOOL_SCHEMA = {
    "name": TOOL_NAME,
    "description": "Re-run the production scheduling solver for the weeks after the 7 day freeze.",
    "parameters": {
        "objective": "on_time | smooth | least_ot | balanced",
        "priority_dealers": "list of dealer ids to pull ahead",
        "priority_regions": "list of dealer regions to pull ahead",
        "weights": "overrides for solver weights: late, slack, risk, hard, ot, chg, issue, mix",
        "deadlines": "map of order number to the latest build date",
        "shortage": "part id and delay in days for a supplier delay what-if",
    },
}

REGIONS = ["midwest", "plains", "southeast", "south", "west", "northeast", "national"]
PART_WORDS = [  # most specific first
    (r"reach battery|36v", "P-B36"), (r"battery|batteries|48v|lithium", "P-B48"),
    (r"reach mast", "P-RMST"), (r"heavy mast|8k mast", "P-MST8"), (r"\bmasts?\b", "P-MST3"),
    (r"harness|heater", "P-CSH"), (r"blue paint|paint kit", "P-BLU"), (r"counterweight|casting", "P-CW"),
    (r"motor", "P-DMT"), (r"diesel", "P-DSL"), (r"lpg|engine", "P-LPG"),
]
EDIT_WORDS = r"\b(swap|move|push|rush order|rush \d{4})\b"


def is_direct_edit(text):
    """'move 1042 to Dec 22' is a seat edit, not a request to re-plan."""
    t = text.lower()
    return re.search(EDIT_WORDS, t) is not None and not re.search(r"\b(prioriti[sz]e|focus|favor|favour)\b", t)


def _dealers(world, t):
    found = []
    for dl in world.dealers.values():
        first = dl["name"].split()[0].lower()
        if re.search(r"\b" + re.escape(first) + r"\b", t):
            found.append(dl["dealer_id"])
    if re.search(r"national accounts?\b", t) and not found:
        found = [dl["dealer_id"] for dl in world.dealers.values() if dl["national"]]
    return found


def _date(t):
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (\d{1,2})\b", t)
    if not m:
        return None
    months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    month = months.index(m.group(1)) + 1
    year = clock.today().year if month >= clock.today().month else clock.today().year + 1
    return date(year, month, int(m.group(2))).isoformat()


def interpret(world, text, current_objective="balanced", current_params=None):
    """Turn a planner's sentence into a prodtogo.solve tool call. Returns dict(ok, args, understood)."""
    t = " " + text.lower().strip() + " "
    params = current_params or {}
    args = {"objective": current_objective, "priority_dealers": [], "priority_regions": [], "weights": {},
            "deadlines": {}, "shortage": params.get("shortage")}
    understood = []

    wants_priority = re.search(r"\b(prioriti[sz]e|priority|focus|favor|favour|first|ahead|vip|spike|spiked|"
                               r"bump|up front|sooner|earlier)\b", t)
    dealers = _dealers(world, t)
    if dealers and (wants_priority or "order" in t or "account" in t):
        args["priority_dealers"] = dealers
        names = [world.dealers[x]["name"] for x in dealers]
        n = sum(1 for o in world.orders.values() if o["dealer_id"] in dealers)
        understood.append(f"Pull ahead {', '.join(names)}: {n} open orders.")
    regions = [r for r in REGIONS if re.search(r"\b" + r + r"\b", t) and r != "national"]
    if regions and wants_priority:
        args["priority_regions"] = [r.capitalize() for r in regions]
        understood.append(f"Pull ahead dealers in the {', '.join(r.capitalize() for r in regions)} region.")
    if re.search(r"\b(a lot|really|hard|strongly|top|vip|must)\b", t) and (dealers or regions):
        args["priority_boost"] = 80
        understood.append("Treat that as a strong priority.")

    if re.search(r"changeover|paint together|group (the )?paint|smooth", t):
        args["objective"] = "smooth"
        args["weights"]["chg"] = 35
        understood.append("Keep paint changeovers low (smoothest mix, changeover weight raised).")
    if re.search(r"overtime|takt|no ot\b|crew", t):
        args["objective"] = "least_ot"
        args["weights"]["ot"] = 10
        understood.append("Keep stations inside takt time (least overtime).")
    if re.search(r"on time|due dates?|late orders|nothing late", t):
        args["objective"] = "on_time"
        args["weights"]["late"] = 80
        understood.append("Protect dealer due dates (most on time).")

    m = re.search(r"(\d+)\s*(?:days?|d)\s*(?:late|behind|delayed|slip)", t) or \
        re.search(r"(?:late|delayed|slip(?:s|ped)?) (?:by )?(\d+)\s*days?", t)
    if m:
        part = next((pid for pat, pid in PART_WORDS if re.search(pat, t)), None)
        if part:
            args["shortage"] = {"part_id": part, "delay_days": int(m.group(1))}
            understood.append(f"What-if: {world.parts[part]['name']} shipments arrive {m.group(1)} days late.")

    by = re.search(r"\b(\d{4})\b.*?\b(?:by|before|no later than)\b", t)
    when = _date(t)
    if by and when:
        no = by.group(1)
        order = next((o for o in world.orders.values() if o["order_no"] == no), None)
        if order:
            args["deadlines"][no] = when
            understood.append(f"SO {no} must build by {clock.nice(when)}.")

    if not understood:
        return {"ok": False, "args": args, "understood": [
            "I could not turn that into solver settings. Try: prioritize the Summit national account this week, "
            "keep paint changeovers low, or the battery shipment is 5 days late."]}
    understood.append(f"Objective: {scheduler.OBJECTIVES[args['objective']]['label'].lower()}. "
                      f"The 7 day freeze stays as it is.")
    return {"ok": True, "args": args, "understood": understood}


def solver_settings(args):
    """The part of the tool call the solver itself reads."""
    out = {k: args[k] for k in ("priority_dealers", "priority_regions", "weights", "deadlines") if args.get(k)}
    if "priority_boost" in args:
        out["priority_boost"] = args["priority_boost"]
    return out


def run(conn, sched, args):
    """Call the solver as a tool. Returns (world, new_seats)."""
    params = dict(scheduler_params(sched))
    if args.get("shortage"):
        params["shortage"] = args["shortage"]
    world = scheduler.World(conn, params, sched["scenario_group"])
    current = scheduler.load_seats(conn, sched["schedule_id"])
    frozen = {k: v for k, v in current.items() if clock.is_frozen(k[1])}
    if not frozen:
        frozen = {("_", "_", 0): None}   # keeps generate() in "respect the freeze" mode
    seats = scheduler.generate(world, args["objective"], frozen, settings=solver_settings(args))
    return world, params, seats


def scheduler_params(sched):
    import json
    return json.loads(sched["params"] or "{}")


def summarize(world, before, after, m_before, m_after, args):
    """Plain sentences on who gained, who slipped, and what the numbers did."""
    def where(seats):
        return {s["order_id"]: k for k, s in seats.items() if s and s.get("order_id")}
    b, a = where(before), where(after)
    gained, slipped, newly_late = [], [], []
    for oid, ka in a.items():
        kb = b.get(oid)
        if kb is None:
            continue
        shift = (date.fromisoformat(ka[1]) - date.fromisoformat(kb[1])).days
        o = world.orders[oid]
        pri = scheduler.is_priority(world, o, solver_settings(args))
        if shift < 0 and pri:
            gained.append((o, -shift))
        elif shift > 0 and not pri:
            slipped.append((o, shift))
            due = args.get("deadlines", {}).get(o["order_no"], o["due_date"])
            if ka[1] > due >= kb[1]:
                newly_late.append(o)
    out = []
    if gained:
        avg = sum(s for _, s in gained) / len(gained)
        out.append(f"{len(gained)} priority orders move earlier, by {avg:.1f} days on average "
                   f"({', '.join('SO ' + o['order_no'] for o, _ in gained[:6])}{'…' if len(gained) > 6 else ''}).")
    elif args.get("priority_dealers") or args.get("priority_regions"):
        out.append("The priority orders were already in the earliest seats their parts allow.")
    if slipped:
        out.append(f"{len(slipped)} other orders move later to make room, the most by {max(s for _, s in slipped)} days.")
    if newly_late:
        out.append("Now late: " + ", ".join(f"SO {o['order_no']} ({world.dealers[o['dealer_id']]['name']})"
                                            for o in newly_late[:5]) + ". A planner should call these dealers.")
    elif slipped:
        out.append("None of the orders that slip go past their dealer due date.")
    for key, label, better in [("rule_flags", "open rule flags", "down"), ("changeovers", "paint changeovers", "down"),
                               ("overtime", "overtime minutes", "down"), ("late", "late trucks", "down"),
                               ("red", "short seats", "down")]:
        x, y = m_before.get(key, 0), m_after.get(key, 0)
        if x != y:
            out.append(f"{label.capitalize()}: {x} to {y}.")
    if not out:
        out.append("The solver found the same schedule. Nothing changes.")
    return out
