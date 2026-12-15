"""Simulated connections to the rest of the Toitsu togo loop.

In production (TMHNA written answers, Dec 13 2026):
  Forkcast plan in   -> planned independent requirements (PIRs) in SAP, written after the demand planner decides
  Release out        -> planned orders written through released SAP APIs (customized ECC today, S/4HANA Public
                        Cloud later, with THD as the template), then Integration Suite and Cloud Connector send the
                        schedule to the AS/400 MES so the line screens work as they do today
  Build window out   -> a small read-only API that Instant Quote calls (range only, no order data)
Nothing here talks to a real system. Each step writes an integration_events row so the demo can show it.
"""
from datetime import date, timedelta

import clock
import db
import scheduler

LEAD_TIME_GOAL = (60, 75)   # days; fallback build window from the site visit lead time goal


def release_messages(conn, schedule_id, seats, world, when=None):
    """Create SAP planned orders and AS/400 MES messages for a released schedule (simulated)."""
    when = when or db.now()
    n_po = n_msg = 0
    for (line_id, day, slot), seat in sorted(seats.items(), key=lambda kv: (kv[0][1], kv[0][0], kv[0][2])):
        if not seat or not seat.get("order_id"):
            continue
        n_po += 1
        conn.execute("INSERT INTO production_orders (po_no, schedule_id, order_id, line_id, build_date, slot, created_at) "
                     "VALUES (?,?,?,?,?,?,?)", (f"PO-{schedule_id:02d}{n_po:04d}", schedule_id, seat["order_id"],
                                                 line_id, day, slot, when))
        if day == clock.today().isoformat() or day in world.days[:3]:
            n_msg += 1
            conn.execute("INSERT INTO mes_messages (schedule_id, line_id, build_date, slot, order_id, status, sent_at) "
                         "VALUES (?,?,?,?,?,'sent',?)", (schedule_id, line_id, day, slot, seat["order_id"], when))
    db.integration_event(conn, "SAP ERP (released API)", "out", f"Schedule {schedule_id}: {n_po} planned orders written (simulated)")
    db.integration_event(conn, "Integration Suite + Cloud Connector to AS/400 MES", "out",
                         f"Schedule {schedule_id}: next 3 build days sent to the line screens, {n_msg} trucks waiting for Yes Go")
    return n_po, n_msg


def current_released(conn):
    return conn.execute("SELECT * FROM schedules WHERE status = 'released' ORDER BY released_at DESC, schedule_id DESC "
                        "LIMIT 1").fetchone()


def build_window(conn, model_code):
    """What Instant Quote shows a customer: a range, never an order or a dealer name."""
    model = conn.execute("SELECT * FROM models WHERE model_code = ?", (model_code,)).fetchone()
    if model is None:
        return None
    sched = current_released(conn)
    today = clock.today()
    next_open = None
    if sched is not None:
        seats = scheduler.load_seats(conn, sched["schedule_id"])
        for day in clock.build_days():
            if clock.is_frozen(day):
                continue
            for slot in range(1, 7):
                seat = seats.get((model["line_id"], day, slot))
                if seat is None or (seat.get("forecast") == model_code):
                    next_open = day
                    break
            if next_open:
                break
    if next_open:
        start = date.fromisoformat(next_open)
        basis = ("Next open or forecast-held seat on the released ProdTogo schedule, after the 7 day freeze, "
                 "plus typical order to ship time")
        end = start + timedelta(days=14)
    else:
        start = today + timedelta(days=LEAD_TIME_GOAL[0])
        end = today + timedelta(days=LEAD_TIME_GOAL[1])
        basis = "No open seat in the 3 week schedule, so this uses the 60 to 75 day lead time goal"
    return {
        "model_code": model_code, "model": model["name"],
        "estimated_build_start": start.isoformat(), "estimated_build_end": end.isoformat(),
        "label": f"Estimated build between {clock.nice(start)} and {clock.nice(end)}",
        "basis": basis, "schedule_version": sched["schedule_id"] if sched else None,
        "note": "Estimate only. The dealer confirms the real date.",
    }
