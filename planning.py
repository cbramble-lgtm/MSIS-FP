"""Schedule workflow: drafts, edits, overrides, sign off, release. All the governance rules live here.

Rules (from our Future State design):
  * The AI drafts (agent level 2). A person signs off. Nothing is released without a person.
  * Nobody changes a seat inside the 7 day freeze alone: a manager can, with a reason, but then a
    different manager must sign off (segregation of duties).
  * The person who drafts or submits a schedule cannot sign it off.
  * Rule flags (hard builds back to back, past takt, sequences that caused problems before) must be
    fixed or overridden with a written reason before sign off.
  * Red seats (part short) block sign off until they are resolved.
"""
import json
from datetime import datetime

import agent
import assistant
import clock
import db
import edits
import integrations
import scheduler


Blocked = edits.Blocked   # a governance rule stopped the action; the message is shown to the user
EDITABLE = edits.EDITABLE


def get(conn, schedule_id):
    return conn.execute("SELECT * FROM schedules WHERE schedule_id = ?", (schedule_id,)).fetchone()


def view(conn, sched, with_changed=False):
    """World, seats, overrides, per seat result, metrics, unseated orders. Unsaved edits are shown on top."""
    world = scheduler.World(conn, db.params(sched), sched["scenario_group"])
    seats = scheduler.load_seats(conn, sched["schedule_id"])
    seats, changed = edits.with_pending(conn, world, sched["schedule_id"], seats)
    if with_changed:
        overrides = scheduler.load_overrides(conn, sched["schedule_id"])
        result, metrics, unscheduled = scheduler.evaluate(world, seats, overrides)
        return world, seats, overrides, result, metrics, unscheduled, changed
    overrides = scheduler.load_overrides(conn, sched["schedule_id"])
    result, metrics, unscheduled = scheduler.evaluate(world, seats, overrides)
    return world, seats, overrides, result, metrics, unscheduled


def describe_params(params):
    parts = []
    s = params.get("shortage")
    if s and s.get("part_id"):
        parts.append(f"{s['part_id']} shipments {s['delay_days']} days late")
    r = params.get("rush")
    if r:
        parts.append(f"rush order SO {r['order_no']}")
    return ", ".join(parts) or "no what-ifs"


# ---------------------------------------------------------------- create drafts

def create_scenarios(conn, user, shortage=None, rush=None, objectives=("repair", "on_time", "smooth")):
    """Build two or three draft versions from the released schedule and mark the best one."""
    if user["role"] not in ("planner", "manager"):
        raise Blocked("Only planners and managers can generate schedules.")
    base = integrations.current_released(conn)
    group = "G" + datetime.now().strftime("%Y%m%d%H%M%S%f")
    params = {}
    if shortage and shortage.get("part_id") and int(shortage.get("delay_days") or 0) > 0:
        params["shortage"] = {"part_id": shortage["part_id"], "delay_days": int(shortage["delay_days"])}
    if rush and rush.get("model_code"):
        n = conn.execute("SELECT MAX(CAST(order_no AS INTEGER)) FROM orders").fetchone()[0] + 1
        cur = conn.execute("INSERT INTO orders (order_no, dealer_id, model_code, paint, cold_storage, due_date, priority, "
                           "status, scenario_group, created_at) VALUES (?,?,?,?,?,?,'rush','what_if',?,?)",
                           (str(n), int(rush["dealer_id"]), rush["model_code"], rush.get("paint", "STD"),
                            1 if rush.get("cold_storage") else 0, rush["due_date"], group, db.now()))
        params["rush"] = {"order_id": cur.lastrowid, "order_no": str(n)}

    world = scheduler.World(conn, params, group)
    frozen = scheduler.load_seats(conn, base["schedule_id"]) if base else {}
    base_overrides = conn.execute("SELECT * FROM overrides WHERE schedule_id = ?",
                                  (base["schedule_id"],)).fetchall() if base else []
    frozen_orders = {s["order_id"] for k, s in frozen.items() if s and s.get("order_id") and clock.is_frozen(k[1])}

    made = []
    for obj in objectives:
        if obj == "repair":
            # keep today's plan and only fix what is flagged: booked trucks stay in their seats unless a swap
            # clears a flag (part lands too late or the day before, late truck, sequencing rule)
            keep = {k for k, v in frozen.items() if v and v.get("order_id") and not clock.is_frozen(k[1])}
            seats = scheduler.generate(world, "balanced", frozen, locked=keep)
            carried = {(o["order_id"], o["rule_code"]) for o in base_overrides if o["order_id"] in frozen_orders}
            frozen_keys = {k for k in scheduler.seat_keys(world) if clock.is_frozen(k[1])}
            seats, _ = scheduler.improve(world, seats, frozen_keys, carried, budget=10.0)
            # a truck that would still build without its part (red) is never left in a draft: when keeping
            # today's order cannot clear it, rebuild the open weeks around the part and repair again
            res = scheduler.evaluate(world, seats, carried)[0]
            if any(info["status"] == "red" and k not in frozen_keys for k, info in res.items()):
                seats = scheduler.generate(world, "balanced", frozen)
                seats, _ = scheduler.improve(world, seats, frozen_keys, carried, budget=10.0)
        else:
            seats = scheduler.generate(world, obj, frozen)
        label = scheduler.OBJECTIVES[obj]["label"]
        cur = conn.execute("INSERT INTO schedules (name, objective, status, scenario_group, params, base_id, created_by, "
                           "created_at) VALUES (?,?,?,?,?,?,?,?)",
                           (f"{label} · {describe_params(params)}", obj, "draft", group, json.dumps(params),
                            base["schedule_id"] if base else None, user["user_id"], db.now()))
        sid = cur.lastrowid
        scheduler.save_seats(conn, sid, seats)
        edits.snapshot(conn, sid)
        for o in base_overrides:   # decisions already made on frozen seats carry forward
            if o["order_id"] in frozen_orders:
                conn.execute("INSERT INTO overrides (schedule_id, order_id, rule_code, reason, user_id, created_at) "
                             "VALUES (?,?,?,?,?,?)", (sid, o["order_id"], o["rule_code"], o["reason"], o["user_id"],
                                                      o["created_at"]))
        _, m, _ = scheduler.evaluate(world, seats, scheduler.load_overrides(conn, sid))
        made.append((m["score"], sid))
    best = min(made)[1]
    conn.execute("UPDATE schedules SET recommended = 1 WHERE schedule_id = ?", (best,))
    db.audit(conn, user, "schedule.generate", f"group {group}",
             f"AI drafted {len(made)} scenarios ({describe_params(params)}); recommended schedule {best}")
    return group, [sid for _, sid in made]


def manual_draft(conn, user, base):
    """Start a hand edit: copy the released schedule into a draft the planner can change seat by seat.
    Reuses this person's open manual draft of the same release, so clicking twice does not pile up copies."""
    if user["role"] not in ("planner", "manager"):
        raise Blocked("Only planners and managers can edit the schedule.")
    if base is None or base["status"] != "released":
        raise Blocked("Start a manual edit from the released schedule.")
    old = conn.execute("SELECT schedule_id FROM schedules WHERE status = 'draft' AND base_id = ? AND created_by = ? "
                       "AND objective = ? AND name LIKE 'Manual edit%' ORDER BY schedule_id DESC LIMIT 1",
                       (base["schedule_id"], user["user_id"], base["objective"])).fetchone()
    if old:
        return old["schedule_id"]
    cur = conn.execute("INSERT INTO schedules (name, objective, status, scenario_group, params, base_id, created_by, "
                       "created_at) VALUES (?,?,?,?,?,?,?,?)",
                       (f"Manual edit of v{base['schedule_id']}", base["objective"], "draft", base["scenario_group"],
                        base["params"], base["schedule_id"], user["user_id"], db.now()))
    sid = cur.lastrowid
    scheduler.save_seats(conn, sid, scheduler.load_seats(conn, base["schedule_id"]))
    edits.snapshot(conn, sid)
    conn.execute("INSERT INTO overrides (schedule_id, order_id, rule_code, reason, user_id, created_at) "
                 "SELECT ?, order_id, rule_code, reason, user_id, created_at FROM overrides WHERE schedule_id = ?",
                 (sid, base["schedule_id"]))
    db.audit(conn, user, "schedule.manual", f"schedule {sid}", f"Started a manual edit of released v{base['schedule_id']}")
    return sid


# ---------------------------------------------------------------- edits

def _check_editable(user, sched):
    allowed = EDITABLE.get(user["role"], ())
    if sched["status"] not in allowed:
        if not allowed:
            raise Blocked("Your role can view schedules but not change them.")
        raise Blocked(f"A {sched['status']} schedule cannot be edited by a {user['role']}.")


def move(conn, user, sched, a, b, reason=""):
    """Swap two seats on the same line. Frozen seats need a manager and a reason."""
    _check_editable(user, sched)
    a, b = tuple(a), tuple(b)
    if a[0] != b[0]:
        raise Blocked("Trucks can only move to seats on the line that builds their model.")
    if a == b:
        raise Blocked("Pick a different seat.")
    frozen = clock.is_frozen(a[1]) or clock.is_frozen(b[1])
    if frozen:
        if user["role"] != "manager":
            raise Blocked("That seat is inside the 7 day freeze. Only a manager can change it, with a reason.")
        if len(reason.strip()) < 10:
            raise Blocked("Changing a frozen seat needs a reason of at least 10 characters.")
    seats = scheduler.load_seats(conn, sched["schedule_id"])
    if not seats.get(a) and not seats.get(b):
        raise Blocked("Both seats are empty.")
    names = []
    for k in (a, b):
        s = seats.get(k)
        names.append("SO " + conn.execute("SELECT order_no FROM orders WHERE order_id = ?", (s["order_id"],)).fetchone()[0]
                     if s and s.get("order_id") else ("forecast seat" if s else "open seat"))
    seats = scheduler.swap(seats, a, b)
    scheduler.save_seats(conn, sched["schedule_id"], seats)
    detail = f"{names[0]} {a[1]} {'ABCDEF'[a[2]-1]} <-> {names[1]} {b[1]} {'ABCDEF'[b[2]-1]} on {a[0]}"
    if frozen:
        conn.execute("INSERT INTO freeze_exceptions (schedule_id, user_id, reason, detail, created_at) VALUES (?,?,?,?,?)",
                     (sched["schedule_id"], user["user_id"], reason.strip(), detail, db.now()))
        db.audit(conn, user, "freeze.exception", f"schedule {sched['schedule_id']}", detail + " · reason: " + reason.strip())
    else:
        db.audit(conn, user, "seat.move", f"schedule {sched['schedule_id']}", detail + (" · " + reason if reason else ""))
    return detail


def resolve_shortages(conn, user, sched, reason=""):
    """Apply the AI's first swap suggestion for every red seat, one at a time. Returns how many swaps."""
    _check_editable(user, sched)
    world = scheduler.World(conn, db.params(sched), sched["scenario_group"])
    done = 0
    for _ in range(40):
        seats = scheduler.load_seats(conn, sched["schedule_id"])
        overrides = scheduler.load_overrides(conn, sched["schedule_id"])
        result, m, _ = scheduler.evaluate(world, seats, overrides)
        red = [k for k, i in result.items() if i["status"] == "red"]
        applied = False
        for key in red:
            sugg = scheduler.swap_suggestions(world, seats, key, overrides, limit=1)
            if sugg:
                move(conn, user, sched, key, sugg[0]["to"], reason)
                done += 1
                applied = True
                break
        if not applied:
            break
    if done == 0:
        raise Blocked("No swap clears a short seat without creating a new one. Try a different scenario.")
    return done


def recovery_options(conn, sched, part_id):
    """Three ways out of a part shortage, each one checked by the solver before it is offered."""
    world, seats, overrides, _, m_now, _ = view(conn, sched)
    opts = []
    a_seats, a_moves = scheduler.resequence(world, dict(seats), overrides)
    m_a = scheduler.evaluate(world, a_seats, overrides)[1]
    opts.append({"code": "resequence", "title": "Swap with later trucks that don't need the part",
                 "detail": f"{len(a_moves)} swaps. Short trucks move to after the shipment lands, and trucks that don't "
                           f"use {world.parts[part_id]['name'].lower()} take their seats. No lost output.",
                 "cost": f"{sum(1 for x in a_moves if clock.is_frozen(x[0][1]) or clock.is_frozen(x[1][1]))} freeze changes, "
                         f"so a second manager signs off", "m": m_a, "moves": len(a_moves)})
    exp = scheduler.expedite(world, seats, overrides, part_id)
    if exp:
        opts.append({"code": "expedite", "title": f"Expedite {exp['qty']} units by {clock.nice(exp['by'])}",
                     "detail": f"Ask {world.suppliers[world.parts[part_id]['supplier_id']]['name']} to split the late shipment "
                               f"and send {exp['qty']} units early. The schedule doesn't change.",
                     "cost": "Freight cost and supplier yes are unknown. A buyer has to confirm it in SAP.",
                     "m": exp["metrics"], "moves": 0})
    c_seats, c_moves = scheduler.hold_open(world, dict(seats), overrides)
    m_c = scheduler.evaluate(world, c_seats, overrides)[1]
    opts.append({"code": "hold", "title": "Hold the seats open and build those trucks later",
                 "detail": f"{len(c_moves)} short trucks move to open seats after the parts land. Nobody else moves.",
                 "cost": f"{len(c_moves)} empty seats in the freeze week (lost output)", "m": m_c, "moves": len(c_moves)})
    clears = [o for o in opts if o["m"].get("red", 0) == 0 and o["code"] != "expedite"]
    best = min(clears, key=lambda o: (o["code"] != "resequence", o["m"].get("late", 0))) if clears else opts[0]
    for o in opts:
        o["recommended"] = o is best
    return world, m_now, opts


def hold_open(conn, user, sched, reason=""):
    _check_editable(user, sched)
    world, seats, overrides, _, _, _ = view(conn, sched)
    _, moves = scheduler.hold_open(world, dict(seats), overrides)
    if not moves:
        raise Blocked("No short truck could be moved to an open seat.")
    for a, b in moves:
        move(conn, user, sched, a, b, reason)
    return len(moves)


def request_expedite(conn, user, sched, part_id):
    if user["role"] not in ("planner", "manager"):
        raise Blocked("Only planners and managers can draft an expedite request.")
    world, seats, overrides, _, _, _ = view(conn, sched)
    exp = scheduler.expedite(world, seats, overrides, part_id)
    if not exp:
        raise Blocked("Nothing is short of that part.")
    sup = world.suppliers[world.parts[part_id]["supplier_id"]]["name"]
    db.integration_event(conn, "SAP MM (released API)", "out",
                         f"Draft expedite request: {exp['qty']} x {part_id} from {sup} by {exp['by']} (waiting for a buyer)")
    db.audit(conn, user, "agent.expedite_draft", part_id, f"{exp['qty']} units by {exp['by']} from {sup}. Agent level 2: draft only.")
    return exp


def override(conn, user, sched, order_id, rule_code, reason):
    if user["role"] != "manager":
        raise Blocked("Only a plant operations manager can override a sequencing rule.")
    if sched["status"] not in ("draft", "submitted"):
        raise Blocked("Overrides are only possible before sign off.")
    if rule_code not in scheduler.RULES:
        raise Blocked("Unknown rule.")
    if len((reason or "").strip()) < 10:
        raise Blocked("An override needs a reason of at least 10 characters.")
    conn.execute("INSERT INTO overrides (schedule_id, order_id, rule_code, reason, user_id, created_at) VALUES (?,?,?,?,?,?)",
                 (sched["schedule_id"], order_id, rule_code, reason.strip(), user["user_id"], db.now()))
    no = conn.execute("SELECT order_no FROM orders WHERE order_id = ?", (order_id,)).fetchone()[0]
    db.audit(conn, user, "rule.override", f"schedule {sched['schedule_id']}",
             f"SO {no} {rule_code} ({scheduler.RULES[rule_code]}): {reason.strip()}")


def keep_risk(conn, user, sched, part_id, reason=""):
    """The planner leaves a run of yellow trucks where they are because the part is expected on time.
    Every truck on this schedule at risk for that part gets the note; the decision is in the audit log."""
    if user["role"] not in ("planner", "manager"):
        raise Blocked("Only planners and managers can make this call.")
    if sched["status"] not in ("draft", "submitted"):
        raise Blocked("Open an edit copy first.")
    world, seats, overrides, result, _, _ = view(conn, sched)
    hit = [i for i in result.values() if i["order"] and any(p["part_id"] == part_id and p["status"] == "risk"
                                                            for p in i["parts"])
           and (i["order"]["order_id"], "PART_RISK") not in set(overrides)]
    why = (reason or "").strip() or "Supplier confirmed the shipment, expected on time"
    for i in hit:
        conn.execute("INSERT INTO overrides (schedule_id, order_id, rule_code, reason, user_id, created_at) "
                     "VALUES (?,?,?,?,?,?)", (sched["schedule_id"], i["order"]["order_id"], "PART_RISK", why,
                                              user["user_id"], db.now()))
    db.audit(conn, user, "risk.keep", f"schedule {sched['schedule_id']}",
             f"Kept {len(hit)} trucks waiting on {part_id} in place: {why}")
    return len(hit)


def override_all(conn, user, sched, reason):
    """One reason applied to every open rule flag. Each one is still saved and logged on its own."""
    if user["role"] != "manager":
        raise Blocked("Only a plant operations manager can override a sequencing rule.")
    _, _, _, result, _, _ = view(conn, sched)
    n = 0
    for info in result.values():
        for code in info["needs_override"]:
            override(conn, user, sched, info["order"]["order_id"], code, reason)
            n += 1
    if n == 0:
        raise Blocked("There are no open rule flags.")
    return n


# ---------------------------------------------------------------- typed change requests

def preview_change(conn, user, sched, text):
    """A typed request. Seat edits ('move 1042 to Dec 22') go to the edit assistant. Everything else goes to
    the planning agent, which turns the words into solver settings and calls the solver as a tool."""
    _check_editable(user, sched)
    world, seats, overrides, before, m_before, _ = view(conn, sched)
    if agent.is_direct_edit(text):
        p = assistant.plan(world, seats, text)
        m_after = None
        if p["ok"]:
            _, m_after, _ = scheduler.evaluate(world, assistant.apply(seats, p["moves"]), overrides)
        plan = {"kind": "edit", "moves": p["moves"]}
        message, ok = p["message"], p["ok"]
    else:
        it = agent.interpret(world, text, sched["objective"], db.params(sched))
        ok, m_after = it["ok"], None
        plan = {"kind": "solve", "args": it["args"], "understood": it["understood"], "summary": []}
        if ok:
            new_world, _, new_seats = agent.run(conn, sched, it["args"])
            _, m_after, _ = scheduler.evaluate(new_world, new_seats, overrides)
            _, m_now, _ = scheduler.evaluate(new_world, seats, overrides)
            plan["summary"] = agent.summarize(new_world, seats, new_seats, m_now, m_after, it["args"])
            plan["metrics"] = {"before": m_now, "after": m_after}
        message = " ".join(it["understood"])
    cur = conn.execute("INSERT INTO change_requests (schedule_id, text, plan, message, status, user_id, created_at) "
                       "VALUES (?,?,?,?,?,?,?)", (sched["schedule_id"], text.strip(), json.dumps(plan), message,
                                                  "preview" if ok else "rejected", user["user_id"], db.now()))
    action = "agent.tool_call" if plan["kind"] == "solve" else "change_request.preview"
    detail = (f'"{text.strip()}" -> {agent.TOOL_NAME}({json.dumps(agent.solver_settings(plan["args"]) | {"objective": plan["args"]["objective"]})})'
              if plan["kind"] == "solve" and ok else f'"{text.strip()}" -> {message}')
    db.audit(conn, user, action, f"schedule {sched['schedule_id']}", detail)
    return cur.lastrowid, plan, m_before, m_after


def apply_change(conn, user, cr_id):
    cr = conn.execute("SELECT * FROM change_requests WHERE cr_id = ?", (cr_id,)).fetchone()
    if cr is None or cr["status"] != "preview":
        raise Blocked("That change request is not waiting for approval.")
    sched = get(conn, cr["schedule_id"])
    _check_editable(user, sched)
    plan = json.loads(cr["plan"])
    if isinstance(plan, list):          # older edit-only format
        plan = {"kind": "edit", "moves": plan}
    if plan["kind"] == "solve":
        # The solver is deterministic, so running it again gives exactly the schedule that was previewed.
        _, params, seats = agent.run(conn, sched, plan["args"])
        params["agent"] = agent.solver_settings(plan["args"])
        scheduler.save_seats(conn, sched["schedule_id"], seats)
        edits.snapshot(conn, sched["schedule_id"])
        conn.execute("UPDATE schedules SET objective = ?, params = ? WHERE schedule_id = ?",
                     (plan["args"]["objective"], json.dumps(params), sched["schedule_id"]))
    else:
        seats = scheduler.load_seats(conn, sched["schedule_id"])
        for a, b in plan["moves"]:
            if clock.is_frozen(a[1]) or clock.is_frozen(b[1]):
                raise Blocked("The assistant cannot change frozen seats.")
        scheduler.save_seats(conn, sched["schedule_id"], assistant.apply(seats, plan["moves"]))
    conn.execute("UPDATE change_requests SET status = 'applied' WHERE cr_id = ?", (cr_id,))
    db.audit(conn, user, "change_request.apply", f"schedule {sched['schedule_id']}", f'"{cr["text"]}" accepted by a person')
    return sched


# ---------------------------------------------------------------- dealer spec changes

def spec_change(conn, user, order_id, paint, cold_storage):
    if user["role"] not in ("planner", "manager"):
        raise Blocked("Only planners and managers enter dealer change requests.")
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        raise Blocked("Order not found.")
    sched = integrations.current_released(conn)
    if sched is not None:
        row = conn.execute("SELECT build_date FROM assignments WHERE schedule_id = ? AND order_id = ?",
                           (sched["schedule_id"], order_id)).fetchone()
        if row and clock.is_frozen(row["build_date"]):
            raise Blocked(f"SO {order['order_no']} builds {clock.nice(row['build_date'])}, inside the 7 day freeze. "
                          "Dealers can change specs up to 7 days before build, so this one is locked.")
    if paint not in scheduler.PAINT_NAMES:
        raise Blocked("Unknown paint.")
    conn.execute("UPDATE orders SET paint = ?, cold_storage = ? WHERE order_id = ?", (paint, 1 if cold_storage else 0, order_id))
    db.audit(conn, user, "order.spec_change", f"SO {order['order_no']}",
             f"paint {order['paint']} -> {paint}, cold storage {order['cold_storage']} -> {1 if cold_storage else 0}")
    return order


# ---------------------------------------------------------------- sign off and release

def submit(conn, user, sched):
    if user["role"] not in ("planner", "manager"):
        raise Blocked("Only planners and managers can submit a schedule.")
    if sched["status"] != "draft":
        raise Blocked("Only a draft can be submitted.")
    if edits.pending(conn, sched["schedule_id"]):
        raise Blocked("Save or discard your unsaved changes before you submit.")
    conn.execute("UPDATE schedules SET status = 'submitted', submitted_by = ?, submitted_at = ? WHERE schedule_id = ?",
                 (user["user_id"], db.now(), sched["schedule_id"]))
    db.audit(conn, user, "schedule.submit", f"schedule {sched['schedule_id']}", "Sent to production control for sign off")


def send_back(conn, user, sched, note):
    if user["role"] != "manager":
        raise Blocked("Only a manager can send a schedule back.")
    if sched["status"] != "submitted":
        raise Blocked("Only a submitted schedule can be sent back.")
    conn.execute("UPDATE schedules SET status = 'draft', note = ? WHERE schedule_id = ?", (note, sched["schedule_id"]))
    db.audit(conn, user, "schedule.send_back", f"schedule {sched['schedule_id']}", note)


def signoff_blockers(conn, user, sched):
    """Every reason this user cannot sign off this schedule right now. Empty list means go."""
    out = []
    if user["role"] != "manager":
        out.append("Only a plant operations manager can sign off.")
    if sched["status"] != "submitted":
        out.append("The schedule has to be submitted first.")
    if user["user_id"] in (sched["created_by"], sched["submitted_by"]):
        out.append("You drafted or submitted this schedule. A different manager has to sign off (segregation of duties).")
    fx = conn.execute("SELECT DISTINCT user_id FROM freeze_exceptions WHERE schedule_id = ?", (sched["schedule_id"],)).fetchall()
    if any(r["user_id"] == user["user_id"] for r in fx):
        out.append("You changed a frozen seat in this schedule. A second manager has to sign off.")
    if edits.pending(conn, sched["schedule_id"]):
        out.append("There are unsaved changes. Save or discard them first.")
    _, _, _, result, m, _ = view(conn, sched)
    if m.get("red"):
        out.append(f"{m['red']} seats are red (part short). Swap or move them first.")
    if m.get("rule_flags"):
        out.append(f"{m['rule_flags']} rule flags are open. Fix them or override each one with a reason.")
    return out


def signoff(conn, user, sched):
    blockers = signoff_blockers(conn, user, sched)
    if blockers:
        raise Blocked(" ".join(blockers))
    conn.execute("UPDATE schedules SET status = 'approved', approved_by = ?, approved_at = ? WHERE schedule_id = ?",
                 (user["user_id"], db.now(), sched["schedule_id"]))
    db.audit(conn, user, "schedule.signoff", f"schedule {sched['schedule_id']}", "Human sign off recorded")


def release(conn, user, sched):
    if user["role"] != "manager":
        raise Blocked("Only a manager can release a schedule.")
    if sched["status"] != "approved":
        raise Blocked("A schedule has to be signed off before release.")
    sid = sched["schedule_id"]
    conn.execute("UPDATE schedules SET status = 'superseded' WHERE status = 'released'")
    conn.execute("UPDATE schedules SET status = 'discarded' WHERE scenario_group = ? AND status = 'draft'",
                 (sched["scenario_group"],))
    conn.execute("UPDATE schedules SET status = 'released', released_by = ?, released_at = ? WHERE schedule_id = ?",
                 (user["user_id"], db.now(), sid))
    conn.execute("UPDATE orders SET status = 'open' WHERE status = 'what_if' AND scenario_group = ?",
                 (sched["scenario_group"],))
    params = db.params(sched)
    if params.get("shortage"):   # the what-if was real news: the delay is now the plan
        s = params["shortage"]
        conn.execute("UPDATE shipments SET arrival_date = date(arrival_date, ?) WHERE part_id = ?",
                     (f"+{int(s['delay_days'])} days", s["part_id"]))
        db.integration_event(conn, "SAP MM", "in", f"Supplier delay confirmed: {s['part_id']} shipments +{s['delay_days']} days")
    world = scheduler.World(conn)
    seats = scheduler.load_seats(conn, sid)
    conn.execute("DELETE FROM mes_messages WHERE status = 'sent'")
    n_po, n_msg = integrations.release_messages(conn, sid, seats, world)
    db.audit(conn, user, "schedule.release", f"schedule {sid}",
             f"{n_po} planned orders to SAP, {n_msg} trucks sent to the AS/400 MES line screens (simulated)")
    return n_po, n_msg


def confirm_yes_go(conn, user, msg_id):
    if user["role"] not in ("line_lead", "manager"):
        raise Blocked("Only a line lead confirms trucks on the line screen.")
    msg = conn.execute("SELECT * FROM mes_messages WHERE msg_id = ?", (msg_id,)).fetchone()
    if msg is None or msg["status"] != "sent":
        raise Blocked("That truck is not waiting for confirmation.")
    conn.execute("UPDATE mes_messages SET status = 'confirmed', confirmed_by = ?, confirmed_at = ? WHERE msg_id = ?",
                 (user["user_id"], db.now(), msg_id))
    no = conn.execute("SELECT order_no FROM orders WHERE order_id = ?", (msg["order_id"],)).fetchone()[0]
    db.integration_event(conn, "AS/400 MES", "in", f"Yes Go confirmed for SO {no} on {msg['line_id']} slot {msg['slot']}")
    db.audit(conn, user, "mes.yes_go", f"SO {no}", f"{msg['line_id']} {msg['build_date']} slot {msg['slot']}")


# ---------------------------------------------------------------- parts at risk (not short yet)

def parts_at_risk(result):
    """Parts that land less than 2 days before the trucks that need them. Not short yet, but close."""
    out = {}
    for info in result.values():
        if not info["order"]:
            continue
        for p in info["parts"]:
            if p["status"] in ("risk", "short"):
                r = out.setdefault(p["part_id"], {"part_id": p["part_id"], "seats": [], "short": 0})
                r["seats"].append(info)
                r["short"] += p["status"] == "short"
    for r in out.values():
        r["seats"].sort(key=lambda i: (i["day"], i["line_id"], i["slot"]))
        r["first"] = r["seats"][0]["day"]
    return sorted(out.values(), key=lambda r: r["first"])


def risk_options(conn, sched, part_id, user):
    """Ways to protect the schedule when a manager is nervous a part will not arrive in time."""
    world, seats, overrides, result, m_now, _ = view(conn, sched)
    hit = [i for i in result.values() if i["order"] and any(p["part_id"] == part_id and p["status"] != "ok"
                                                             for p in i["parts"])]
    hit.sort(key=lambda i: (i["day"], i["line_id"], i["slot"]))
    opts = []
    # 1. buffer: swap each truck at risk with a later truck that does not use the part
    new, swaps = dict(seats), []
    for info in hit:
        key = info["key"]
        if clock.is_frozen(key[1]) and user["role"] != "manager":
            continue
        best = None
        for k in scheduler.seat_keys(world):
            if k[0] != key[0] or k[1] <= key[1] or (scheduler.d(k[1]) - scheduler.d(key[1])).days > 14:
                continue
            other = new.get(k)
            if not other or not other.get("order_id") or clock.is_frozen(k[1]):
                continue
            if part_id in world.truck_parts(world.orders[other["order_id"]]):
                continue
            trial = scheduler.swap(new, key, k)
            res, m, _ = scheduler.evaluate(world, trial, overrides)
            if res[k]["status"] in ("red",) or res[key]["status"] == "red":
                continue
            still = any(p["part_id"] == part_id and p["status"] != "ok" for p in res[k]["parts"])
            rank = (still, m.get("late", 0), m.get("rule_flags", 0))
            if best is None or rank < best[0]:
                best = (rank, k, trial)
            if not still and m.get("late", 0) <= m_now.get("late", 0):
                break
        if best:
            new = best[2]
            swaps.append((key, best[1]))
    m_buf = scheduler.evaluate(world, new, overrides)[1]
    opts.append({"code": "buffer", "title": "Build those trucks later, after the parts land",
                 "detail": f"{len(swaps)} swaps with later trucks that don't use this part. The at-risk trucks get "
                           f"more time and nobody loses a seat.",
                 "cost": "Some dealers get their trucks a few days later. Check the late count.",
                 "m": m_buf, "moves": swaps})
    # 2. expedite for a safety margin
    if hit:
        qty = sum(world.truck_parts(i["order"]).get(part_id, 0) for i in hit)
        by = max(scheduler.d(hit[0]["day"]) - scheduler.timedelta(days=4), clock.today() + scheduler.timedelta(days=1)).isoformat()
        world.shipments.append({"shipment_id": -1, "part_id": part_id, "qty": qty, "arrival_date": by,
                                "planned_arrival": by, "asn": "EXPEDITE"})
        try:
            m_exp = scheduler.evaluate(world, seats, overrides)[1]
        finally:
            world.shipments.pop()
        sup = world.suppliers[world.parts[part_id]["supplier_id"]]["name"]
        opts.append({"code": "expedite", "title": f"Ask for {qty} units by {clock.nice(by)}",
                     "detail": f"Ask {sup} to send part of the next shipment early, so it lands 4 days before the first "
                               f"truck instead of 2. The schedule doesn't change.",
                     "cost": "Freight cost. A buyer confirms it in SAP.", "m": m_exp, "moves": [], "qty": qty, "by": by})
    # 3. test it
    opts.append({"code": "test", "title": "Test it: what if the shipment is 3 days late?",
                 "detail": "Generate three draft schedules that assume a 3 day delay, and compare them before deciding.",
                 "cost": "Nothing changes until someone picks a draft.", "m": None, "moves": []})
    return world, m_now, hit, opts


def upcoming_shipments(conn, part_id):
    return conn.execute("SELECT * FROM shipments WHERE part_id = ? AND arrival_date >= ? ORDER BY arrival_date",
                        (part_id, clock.today().isoformat())).fetchall()


def late_shipment_plan(conn, sched, part_id, asn, days, user):
    """One shipment will land `days` late. Which trucks does that hit, and where can each one move?
    Each hit truck swaps with the first later seat on its line (a truck that does not need the part,
    a hold or an open seat) where neither seat ends up short. No full optimization run."""
    params = dict(db.params(sched))
    params["shortage"] = {"part_id": part_id, "asn": asn, "delay_days": days}
    world = scheduler.World(conn, params, sched["scenario_group"])
    seats = scheduler.load_seats(conn, sched["schedule_id"])
    overrides = scheduler.load_overrides(conn, sched["schedule_id"])
    seats, _ = edits.with_pending(conn, world, sched["schedule_id"], seats)
    res, m_before, _ = scheduler.evaluate(world, seats, overrides)
    hit = sorted((i for i in res.values() if i["order"] and i["status"] == "red"
                  and any(p["part_id"] == part_id and p["status"] == "short" for p in i["parts"])),
                 key=lambda i: (i["day"], i["line_id"], i["slot"]))
    new, moves, stuck = dict(seats), [], []
    for info in hit:
        key = info["key"]
        if clock.is_frozen(key[1]) and user["role"] != "manager":
            stuck.append(info)
            continue
        done = False
        for k in scheduler.seat_keys(world):
            if k[0] != key[0] or k <= key or clock.is_frozen(k[1]):
                continue
            other = new.get(k)
            if other and other.get("order_id") and part_id in world.truck_parts(world.orders[other["order_id"]]):
                continue
            trial = scheduler.swap(new, key, k)
            r, _, _ = scheduler.evaluate(world, trial, overrides)
            if r[k]["status"] == "red" or r[key]["status"] == "red":
                continue
            new, done = trial, True
            moves.append((key, k))
            break
        if not done:
            stuck.append(info)
    _, m_after, _ = scheduler.evaluate(world, new, overrides)
    return {"world": world, "hit": hit, "moves": moves, "stuck": stuck, "before": m_before, "after": m_after,
            "new": new}


def stage_moves(conn, user, sched, moves, reason):
    world, seats, *_ = view(conn, sched)
    base = scheduler.load_seats(conn, sched["schedule_id"])
    for a, b in moves:
        edits.stage(conn, user, sched, world, base, "swap", a, b, reason)
    return len(moves)
