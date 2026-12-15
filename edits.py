"""Staged seat edits. A person can try changes on a draft, see what else moves, and only Save makes them real.

Three kinds of edit, all on one line:
  swap    two seats trade places
  insert  a truck moves into a seat and the trucks in between shift one seat over (the rest of the line adjusts)
  place   an order that has no seat yet goes into a seat (the truck there, if any, loses its seat)
The same rules as every other change apply: only drafts (and submitted ones for managers), frozen seats need a
manager plus a reason, and a manager who changes a frozen seat cannot be the one who signs off.
"""
import clock
import db
import scheduler


class Blocked(Exception):
    pass


EDITABLE = {"planner": ("draft",), "manager": ("draft", "submitted")}


def sid(key):
    return f"{key[0]}_{key[1]}_{key[2]}"


def parse(text):
    line_id, day, slot = text.split("_")
    return (line_id, day, int(slot))


def can_edit(user, sched):
    return sched["status"] in EDITABLE.get(user["role"], ())


def line_keys(world, line_id):
    return [k for k in scheduler.seat_keys(world) if k[0] == line_id]


def touched(world, kind, a, b):
    """Every seat an edit changes."""
    if kind in ("place", "hold"):
        return [b]
    if kind == "swap":
        return [a, b]
    keys = line_keys(world, a[0])
    if kind == "remove":
        return keys[keys.index(a):]
    i, j = keys.index(a), keys.index(b)
    return keys[min(i, j):max(i, j) + 1]


def apply(world, seats, kind, a, b, order_id=None):
    """Returns (new seats, list of (seat before, seat after) for every truck that moved, bumped order id or None)."""
    new = dict(seats)
    moved, bumped = [], None
    if kind == "swap":
        new[a], new[b] = seats.get(b), seats.get(a)
        if seats.get(a):
            moved.append((a, b))
        if seats.get(b):
            moved.append((b, a))
    elif kind == "insert":
        keys = line_keys(world, a[0])
        i, j = keys.index(a), keys.index(b)
        truck = seats.get(a)
        if i < j:      # moving later: trucks in between move one seat earlier
            for k in range(i, j):
                new[keys[k]] = seats.get(keys[k + 1])
                if seats.get(keys[k + 1]):
                    moved.append((keys[k + 1], keys[k]))
        else:          # moving earlier: trucks in between move one seat later
            for k in range(i, j, -1):
                new[keys[k]] = seats.get(keys[k - 1])
                if seats.get(keys[k - 1]):
                    moved.append((keys[k - 1], keys[k]))
        new[b] = truck
        moved.insert(0, (a, b))
    elif kind == "remove":     # drop a hold: every truck behind it on the line moves up one seat
        keys = line_keys(world, a[0])
        i = keys.index(a)
        for k in range(i, len(keys) - 1):
            new[keys[k]] = seats.get(keys[k + 1])
            if seats.get(keys[k + 1]):
                moved.append((keys[k + 1], keys[k]))
        new[keys[-1]] = None
    elif kind == "hold":       # order_id carries nothing; the model rides in model_code via apply_row
        new[b] = {"forecast": order_id} if order_id else None
        moved.append((None, b))
    elif kind == "place":
        old = seats.get(b)
        if old and old.get("order_id"):
            bumped = old["order_id"]
        new[b] = {"order_id": order_id}
        moved.append((None, b))
    return new, moved, bumped


def check(world, user, sched, kind, a, b, reason="", order_id=None):
    if not can_edit(user, sched):
        if user["role"] not in EDITABLE:
            raise Blocked("Your role can view schedules but not change them.")
        raise Blocked(f"A {sched['status']} schedule cannot be edited by a {user['role'].replace('_', ' ')}.")
    if kind == "hold":
        pass
    elif kind == "place":
        if order_id not in world.orders:
            raise Blocked("Unknown order.")
        if world.models[world.orders[order_id]["model_code"]]["line_id"] != b[0]:
            raise Blocked("That order's model is built on the other line.")
    else:
        if a[0] != b[0]:
            raise Blocked("Trucks can only move to seats on the line that builds their model.")
        if a == b and kind != "remove":
            raise Blocked("Pick a different seat.")
    if any(clock.is_frozen(k[1]) for k in touched(world, kind, a, b)):
        if user["role"] != "manager":
            raise Blocked("That change touches the 7 day freeze. Only a manager can make it, with a reason.")
        if len((reason or "").strip()) < 10:
            raise Blocked("Changing a frozen seat needs a reason of at least 10 characters.")


def label(world, seats, kind, a, b, order_id=None):
    def what(k):
        s = seats.get(k)
        if s and s.get("order_id"):
            o = world.orders[s["order_id"]]
            return f"SO {o['order_no']} {o['model_code']}"
        return f"held {s['forecast']}" if s else "open seat"

    def where(k):
        return f"{clock.nice(k[1])} {'ABCDEF'[k[2] - 1]}"
    if kind == "swap":
        return f"Swap {what(a)} ({where(a)}) with {what(b)} ({where(b)})"
    if kind == "hold":
        return (f"Hold {where(b)} for {order_id}" if order_id else f"Open {where(b)}") + f" (was {what(b)})"
    if kind == "remove":
        n = sum(1 for k in touched(world, kind, a, b)[1:] if (seats.get(k) or {}).get("order_id"))
        cut = " (dealer cut it)" if (seats.get(a) or {}).get("order_id") else ""
        return f"Remove {what(a)}{cut} ({where(a)}), {n} booked truck{'s' if n != 1 else ''} move up"
    if kind == "insert":
        n = len(touched(world, kind, a, b)) - 1
        return f"Move {what(a)} from {where(a)} to {where(b)}, {n} seat{'s' if n != 1 else ''} shift"
    o = world.orders[order_id]
    return f"Place SO {o['order_no']} {o['model_code']} in {where(b)}" + (f", replacing {what(b)}" if seats.get(b) else "")


def _arg(e):
    return e["model_code"] if e["kind"] == "hold" else e["order_id"]


def pending(conn, schedule_id):
    return conn.execute("SELECT * FROM pending_edits WHERE schedule_id = ? ORDER BY edit_id", (schedule_id,)).fetchall()


def with_pending(conn, world, schedule_id, seats):
    """Seats after the unsaved edits, plus the set of seats that changed."""
    changed = set()
    for e in pending(conn, schedule_id):
        a = parse(e["a"]) if e["a"] else None
        seats, moved, _ = apply(world, seats, e["kind"], a, parse(e["b"]), _arg(e))
        changed.update(k for pair in moved for k in pair if k)
    return seats, changed


def stage(conn, user, sched, world, seats, kind, a, b, reason="", order_id=None):
    check(world, user, sched, kind, a, b, reason, order_id)
    seats, _ = with_pending(conn, world, sched["schedule_id"], seats)
    if kind != "place" and not seats.get(a) and not seats.get(b):
        raise Blocked("Both seats are empty.")
    text = label(world, seats, kind, a, b, order_id)
    conn.execute("INSERT INTO pending_edits (schedule_id, kind, a, b, order_id, reason, label, user_id, created_at) "
                 "VALUES (?,?,?,?,?,?,?,?,?)", (sched["schedule_id"], kind, sid(a) if a else None, sid(b), order_id,
                                                (reason or "").strip(), text, user["user_id"], db.now()))
    return text


def save(conn, user, sched, world):
    rows = pending(conn, sched["schedule_id"])
    if not rows:
        raise Blocked("There are no unsaved changes.")
    if not can_edit(user, sched):
        raise Blocked("You cannot change this schedule.")
    seats = scheduler.load_seats(conn, sched["schedule_id"])
    for e in rows:
        a = parse(e["a"]) if e["a"] else None
        b = parse(e["b"])
        check(world, user, sched, e["kind"], a, b, e["reason"], _arg(e))
        if e["kind"] == "remove" and (seats.get(a) or {}).get("order_id"):
            oid = seats[a]["order_id"]
            conn.execute("UPDATE orders SET status = 'cancelled' WHERE order_id = ?", (oid,))
            db.audit(conn, user, "order.cancel", f"order {oid}",
                     f"{e['label']}" + (f" · reason: {e['reason']}" if e["reason"] else ""))
        seats, _, _ = apply(world, seats, e["kind"], a, b, _arg(e))
        if any(clock.is_frozen(k[1]) for k in touched(world, e["kind"], a, b)):
            conn.execute("INSERT INTO freeze_exceptions (schedule_id, user_id, reason, detail, created_at) "
                         "VALUES (?,?,?,?,?)", (sched["schedule_id"], user["user_id"], e["reason"], e["label"], db.now()))
            db.audit(conn, user, "freeze.exception", f"schedule {sched['schedule_id']}", e["label"] + " · reason: " + e["reason"])
        else:
            db.audit(conn, user, "seat.edit", f"schedule {sched['schedule_id']}", e["label"])
    scheduler.save_seats(conn, sched["schedule_id"], seats)
    conn.execute("DELETE FROM pending_edits WHERE schedule_id = ?", (sched["schedule_id"],))
    db.audit(conn, user, "schedule.save", f"schedule {sched['schedule_id']}", f"{len(rows)} changes saved")
    return len(rows)


def impact(world, overrides, before, after):
    """AI check of a hand edit: new flags on the trucks the edit moved, worded for the planner."""
    res_a, m_a, _ = scheduler.evaluate(world, before, overrides)
    res_b, m_b, _ = scheduler.evaluate(world, after, overrides)
    where = {}
    for k, info in res_a.items():
        if info["order"]:
            where[info["order"]["order_id"]] = {f["code"] for f in info["flags"]}
    notes = []
    for k, info in res_b.items():
        o = info["order"]
        if not o:
            continue
        old = where.get(o["order_id"], set())
        for f in info["flags"]:
            if f["code"] not in old:
                notes.append(f"SO {o['order_no']} {o['model_code']}: {f['text']}")
    for key, word in (("late", "late truck"), ("red", "red seat"), ("changeovers", "paint changeover")):
        dv = m_b.get(key, 0) - m_a.get(key, 0)
        if dv:
            notes.append(f"{'+' if dv > 0 else ''}{dv} {word}{'s' if abs(dv) != 1 else ''} overall")
    return notes


def hold_to_end(conn, user, sched, world, seats, key):
    """Stage one hold to the end of its line; the trucks behind it move up one seat."""
    now, _ = with_pending(conn, world, sched["schedule_id"], seats)
    if not (now.get(key) or {}).get("forecast"):
        raise Blocked("That seat is not a forecast hold.")
    keys = [k for k in line_keys(world, key[0]) if not clock.is_frozen(k[1])]
    last_order = max((i for i, k in enumerate(keys) if (now.get(k) or {}).get("order_id")), default=-1)
    if key not in keys or keys.index(key) >= last_order:
        raise Blocked("This hold is already behind every booked order.")
    return stage(conn, user, sched, world, seats, "insert", key, keys[last_order])


def remove_hold(conn, user, sched, world, seats, key, reason=""):
    """Stage deleting a seat: a hold that is not coming, or a truck the dealer cut from the order.
    The trucks behind it move up and the last seat opens. A cut order is cancelled when the change is saved."""
    now, _ = with_pending(conn, world, sched["schedule_id"], seats)
    if not now.get(key):
        raise Blocked("That seat is already open.")
    return stage(conn, user, sched, world, seats, "remove", key, key, reason)


def holds_to_end(conn, user, sched, world, seats, line_id=None):
    """Stage 'move to end' for every plain forecast hold that has booked orders after it.
    Each hold goes to the last seat of its line and the trucks behind it move up one seat.
    This includes holds kept on purpose: the planner uses it when those orders are not coming."""
    n = 0
    for lid in ([line_id] if line_id else list(world.lines)):
        keys = [k for k in line_keys(world, lid) if not clock.is_frozen(k[1])]
        for _ in range(len(keys)):
            now, _ = with_pending(conn, world, sched["schedule_id"], seats)
            last_order = max((i for i, k in enumerate(keys) if (now.get(k) or {}).get("order_id")), default=-1)
            hold = next((k for k in keys[:last_order] if (now.get(k) or {}).get("forecast")), None)
            if hold is None:
                break
            stage(conn, user, sched, world, seats, "insert", hold, keys[last_order])
            n += 1
    return n


FORECAST = "Forecast update"


def refresh_holds(conn, user, sched, world, seats):
    """The demand plan changed in Forkcast. Booked trucks stay exactly where they are; only hold and open
    seats outside the freeze are recomputed from the new forecast. Staged, so the planner saves it."""
    if not can_edit(user, sched):
        raise Blocked("Open an edit copy first.")
    sid_ = sched["schedule_id"]
    conn.execute("DELETE FROM pending_edits WHERE schedule_id = ? AND reason = ?", (sid_, FORECAST))
    now, _ = with_pending(conn, world, sid_, seats)
    keys = scheduler.seat_keys(world)
    locked = {k for k in keys if (now.get(k) or {}).get("order_id")}
    target = scheduler.generate(world, sched["objective"], frozen_seats=now, locked=locked)
    from collections import Counter
    changes = {}
    for line_id in world.lines:
        free = [k for k in keys if k[0] == line_id and k not in locked and not clock.is_frozen(k[1])]
        weeks = {}
        for k in free:
            weeks.setdefault(scheduler.week_start(k[1]), []).append(k)
        for wk, ks in weeks.items():
            have = Counter((now.get(k) or {}).get("forecast") for k in ks if (now.get(k) or {}).get("forecast"))
            want = Counter((target.get(k) or {}).get("forecast") for k in ks if (target.get(k) or {}).get("forecast"))
            # seats to give up: the latest holds of models that now have too many
            spare = []
            for m, q in have.items():
                extra = q - want.get(m, 0)
                if extra > 0:
                    spare += [k for k in ks if (now.get(k) or {}).get("forecast") == m][-extra:]
            spare.sort()
            opens = [k for k in ks if not now.get(k)]
            need = [m for m, q in want.items() for _ in range(max(0, q - have.get(m, 0)))]
            for m in need:
                if spare:
                    changes[spare.pop(0)] = m
                elif opens:
                    changes[opens.pop(0)] = m
            for k in spare:
                changes[k] = None
    n = 0
    for k in sorted(changes):
        model = changes[k]
        lbl = label(world, now, "hold", None, k, model)
        conn.execute("INSERT INTO pending_edits (schedule_id, kind, a, b, order_id, reason, label, user_id, created_at, "
                     "model_code) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (sid_, "hold", None, sid(k), None, FORECAST, lbl, user["user_id"], db.now(), model))
        n += 1
    return n


RESOLVE = "AI re-solve from here"


def resolve_from_here(conn, user, sched, world, seats):
    """After a hand change, let the AI reseat only the trucks after it. Seats a person placed stay locked,
    everything before the change and inside the freeze stays as it is. The result is staged as swaps
    tagged RESOLVE, so the planner can save it or undo just this step."""
    if not can_edit(user, sched):
        raise Blocked("Open an edit copy first.")
    sid_ = sched["schedule_id"]
    conn.execute("DELETE FROM pending_edits WHERE schedule_id = ? AND reason = ?", (sid_, RESOLVE))
    rows = pending(conn, sid_)
    if not rows:
        raise Blocked("Make a change first, then re-solve from there.")
    locked, dates = set(), []
    for e in rows:
        a = parse(e["a"]) if e["a"] else None
        b = parse(e["b"])
        dates += [k[1] for k in (a, b) if k]
        if e["kind"] in ("swap",):
            locked |= {a, b}
        elif e["kind"] in ("insert", "place"):
            locked.add(b)
    start = max(min(dates), clock.freeze_end().isoformat())
    now, _ = with_pending(conn, world, sid_, seats)
    keys = scheduler.seat_keys(world)
    locked |= {k for k in keys if k[1] < start}
    overrides = scheduler.load_overrides(conn, sid_)
    cur, n = dict(now), 0
    # clean up after the change: fix each flagged truck behind it with the smallest swap that helps,
    # never touching the seats the person placed
    for _ in range(12):
        res, _, _ = scheduler.evaluate(world, cur, overrides)
        todo = [k for k in keys if k not in locked and not clock.is_frozen(k[1]) and res[k]["order"]
                and any(f["code"] in scheduler.FIXABLE and not f.get("overridden") for f in res[k]["flags"])]
        progress = False
        for k in todo:
            fx = scheduler.fix_suggestion(world, cur, k, overrides, exclude=locked)
            if fx:
                stage(conn, user, sched, world, seats, "swap", k, fx["to"], RESOLVE)
                cur = scheduler.swap(cur, k, fx["to"])
                n += 1
                progress = True
                break
        if not progress:
            break
    moved = sum(1 for k in keys if (cur.get(k) or {}).get("order_id") and cur.get(k) != now.get(k))
    return {"swaps": n, "moved": moved, "before": now, "after": cur, "start": start}


def undo_resolve(conn, sched):
    return conn.execute("DELETE FROM pending_edits WHERE schedule_id = ? AND reason = ?",
                        (sched["schedule_id"], RESOLVE)).rowcount


def discard(conn, user, sched):
    n = conn.execute("DELETE FROM pending_edits WHERE schedule_id = ?", (sched["schedule_id"],)).rowcount
    if n:
        db.audit(conn, user, "schedule.discard_changes", f"schedule {sched['schedule_id']}", f"{n} unsaved changes thrown away")
    return n


def snapshot(conn, schedule_id):
    """Keep the AI's version so a person can always go back to it."""
    conn.execute("DELETE FROM ai_assignments WHERE schedule_id = ?", (schedule_id,))
    conn.execute("INSERT INTO ai_assignments SELECT schedule_id, line_id, build_date, slot, order_id, forecast_model "
                 "FROM assignments WHERE schedule_id = ?", (schedule_id,))


def reset_to_ai(conn, user, sched):
    if not can_edit(user, sched):
        raise Blocked("You cannot change this schedule.")
    sid_ = sched["schedule_id"]
    if not conn.execute("SELECT COUNT(*) FROM ai_assignments WHERE schedule_id = ?", (sid_,)).fetchone()[0]:
        raise Blocked("There is no AI version saved for this schedule.")
    conn.execute("DELETE FROM assignments WHERE schedule_id = ?", (sid_,))
    conn.execute("INSERT INTO assignments SELECT * FROM ai_assignments WHERE schedule_id = ?", (sid_,))
    conn.execute("DELETE FROM pending_edits WHERE schedule_id = ?", (sid_,))
    conn.execute("DELETE FROM freeze_exceptions WHERE schedule_id = ?", (sid_,))
    db.audit(conn, user, "schedule.reset", f"schedule {sid_}", "Reset to the AI's version. Manual changes removed.")


def delete_draft(conn, user, sched):
    if user["role"] not in ("planner", "manager"):
        raise Blocked("Only planners and managers can delete a draft.")
    if sched["status"] not in EDITABLE[user["role"]]:
        raise Blocked("Only a schedule that is not signed off or released can be deleted.")
    conn.execute("UPDATE schedules SET status = 'discarded' WHERE schedule_id = ?", (sched["schedule_id"],))
    conn.execute("DELETE FROM pending_edits WHERE schedule_id = ?", (sched["schedule_id"],))
    db.audit(conn, user, "schedule.delete", f"schedule {sched['schedule_id']}", f"{sched['name']} deleted before sign off")


def options_for_seat(world, seats, overrides, user, sched, key, limit=8):
    """What could go in this seat, and what each choice does to the rest of the schedule."""
    base = scheduler.evaluate(world, seats, overrides)
    base_res, base_m = base[0], base[1]
    day = key[1]
    out = []
    keys = line_keys(world, key[0])
    frozen_ok = user["role"] == "manager"
    cands = []
    for k in keys:
        if k == key or not seats.get(k) or (clock.is_frozen(k[1]) and not frozen_ok):
            continue
        s = seats[k]
        due = world.orders[s["order_id"]]["due_date"] if s.get("order_id") else "9999"
        cands.append((abs((scheduler.d(due) - scheduler.d(day)).days) if due != "9999" else 99, k))
    cands.sort()
    seated = {s["order_id"] for s in seats.values() if s and s.get("order_id")}
    loose = [o for o in world.orders.values() if o["order_id"] not in seated
             and world.models[o["model_code"]]["line_id"] == key[0]
             and (scheduler.d(o["due_date"]) - scheduler.d(day)).days <= scheduler.MAX_PULL_AHEAD_DAYS]
    loose.sort(key=lambda o: o["due_date"])

    def score(new):
        res, m, _ = scheduler.evaluate(world, new, overrides)
        return res, m

    def diff(m):
        return {k: m.get(k, 0) - base_m.get(k, 0) for k in ("late", "red", "risk", "rule_flags", "changeovers", "overtime")}

    for o in loose[:3]:
        new, moved, bumped = apply(world, seats, "place", None, key, o["order_id"])
        res, m = score(new)
        out.append({"kind": "place", "from": None, "order": o, "forecast": None, "here": res[key],
                    "delta": diff(m), "moved": len(moved), "bumped": bumped})
    for _, k in cands[:limit]:
        s = seats[k]
        for kind in ("swap", "insert"):
            if kind == "insert" and any(clock.is_frozen(t[1]) for t in touched(world, kind, k, key)) and not frozen_ok:
                continue
            new, moved, _ = apply(world, seats, kind, k, key)
            res, m = score(new)
            out.append({"kind": kind, "from": k, "order": world.orders.get(s.get("order_id")) if s.get("order_id") else None,
                        "forecast": s.get("forecast"), "here": res[key], "delta": diff(m), "moved": len(moved),
                        "frozen": any(clock.is_frozen(t[1]) for t in touched(world, kind, k, key))})
    # best first: fewer late, short and flagged trucks, then fewer trucks that have to move
    cost = lambda o: (5 * (o["delta"]["late"] + o["delta"]["red"]) + 2 * o["delta"]["rule_flags"] + o["delta"]["risk"]
                      + o["delta"]["changeovers"] + o["moved"] / 20)
    out.sort(key=cost)
    shifts = [o for o in out if o["kind"] == "insert"][:3]     # always show a few "shift the rest" choices
    rest = [o for o in out if o["kind"] != "insert"][:limit - len(shifts)]
    return base_res[key], sorted(rest + shifts, key=cost)
