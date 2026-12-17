"""Delete and rebuild the database at PRODTOGO_DB with synthetic sample data.

Every name, number, part, supplier and dealer here is made up for a class prototype.
"""
import os
import random
import sys
from datetime import date, timedelta

from werkzeug.security import generate_password_hash

import clock
import db
import forkcast
import integrations
import scheduler

DEFAULT_PASSWORD = "prodtogo"

USERS = [
    ("planner", "planner", "Jordan Ellis", "Production Planner"),
    ("manager", "manager", "Sam Rivera", "Plant Operations Manager"),
    ("manager2", "manager", "Alex Chen", "Production Control Manager"),
    ("linelead", "line_lead", "Taylor Brooks", "Line Lead, Line 2"),
    ("demand", "demand_planner", "Riley Park", "Demand Planner"),
    ("viewer", "viewer", "Morgan Lee", "Sales Operations (read only)"),
]

LINES = [("L1", "Line 1 · IC counterbalance", 6, 80), ("L2", "Line 2 · Electric counterbalance", 6, 80)]
STATIONS = [("FRM", "Frame and weld", 1), ("MST", "Mast", 2), ("PWR", "Powertrain", 3),
            ("PNT", "Paint", 4), ("FIN", "Final and test", 5)]
# Product families shared with Forkcast (from Armeet's Forkcast prototype). Units are trucks per week.
# id, name, brand, material, base, growth, external swing, S/4 plan bias, statistical bias, where it is built
FAMILIES = [
    ("T-IC", "IC Counterbalance", "Toyota", "FG-TIC-0001", 30, .000, .030, -.04, .015, "Columbus Plant 1, Line 1"),
    ("T-EL", "Electric Counterbalance", "Toyota", "FG-TEL-0002", 22, .004, .055, -.06, -.02, "Columbus Plant 1, Line 2"),
    ("T-ST", "Electric Stand-up", "Toyota", "FG-TST-0003", 7, .012, .060, -.02, .02, "New Columbus plant (not in ProdTogo yet)"),
    ("T-WH", "Warehouse", "Toyota", "FG-TWH-0004", 19, .002, .045, .05, -.015, "Columbus warehouse line (not in ProdTogo yet)"),
    ("R-RF", "Reach-Fork Truck", "Raymond", "FG-RRF-0005", 8, .005, .050, -.08, .02, "Greene, NY (not in ProdTogo yet)"),
    ("R-SC", "Stand-Up Counterbalanced", "Raymond", "FG-RSC-0008", 6, .006, .050, -.05, .02, "Columbus, new electric plant (Aug 2026)"),
    ("R-OP", "Order Picker", "Raymond", "FG-ROP-0006", 5, .003, .050, .06, -.02, "Greene, NY (not in ProdTogo yet)"),
    ("R-PL", "Pallet and Stacker", "Raymond", "FG-RPL-0007", 13, .001, .040, .03, .01, "Greene, NY (not in ProdTogo yet)"),
]
# code, name, line, brand, family, minutes at FRM MST PWR PNT FIN
MODELS = [
    ("8FGCU25", "8FGCU25 Core IC Cushion 5,000 lb", "L1", "Toyota", "T-IC", (62, 60, 66, 55, 64)),
    ("8FGU25", "8FGU25 Core IC Pneumatic 5,000 lb", "L1", "Toyota", "T-IC", (70, 68, 74, 55, 70)),
    ("8FG35U", "8FG35U Mid IC Pneumatic 8,000 lb", "L1", "Toyota", "T-IC", (78, 95, 92, 60, 76)),
    ("8FGC45U", "8FGC45U Large IC Cushion 10,000 lb", "L1", "Toyota", "T-IC", (82, 96, 90, 62, 80)),
    ("8FBE20U", "8FBE20U 3-Wheel Electric 4,000 lb", "L2", "Toyota", "T-EL", (58, 56, 62, 50, 60)),
    ("8FBC25U", "8FBC25U Core Electric 5,000 lb", "L2", "Toyota", "T-EL", (66, 64, 78, 52, 66)),
    ("8FBC15U", "8FBC15U Core Electric 3,000 lb", "L2", "Toyota", "T-EL", (54, 52, 60, 48, 56)),
    ("4260", "4260 Raymond Stand-Up Counterbalanced 4,000 lb", "L2", "Raymond", "R-SC", (72, 100, 70, 50, 78)),
]
OPTIONS = [("BLU", "Custom blue paint", "PNT", 20, 1), ("YEL", "Safety yellow paint", "PNT", 10, 1),
           ("CS", "Cold storage package", "FIN", 15, 0)]
SUPPLIERS = [("S1", "Midland Mast Works", "Ohio"), ("S2", "Great Plains Powertrain", "Iowa"),
             ("S3", "Voltline Battery Systems", "Michigan"), ("S4", "Ridge Coatings", "Indiana"),
             ("S5", "Northfield Harness Co.", "Wisconsin"), ("S6", "Keystone Castings", "Pennsylvania"),
             ("S7", "Brightline Controls", "import")]
PARTS = [("P-MST3", "3-stage mast assembly", "S1", 40), ("P-MST8", "Heavy mast assembly (8k)", "S1", 10),
         ("P-RMST", "Reach mast assembly", "S1", 9), ("P-LPG", "LPG engine kit", "S2", 30),
         ("P-DSL", "Diesel engine kit (8k)", "S2", 10), ("P-B48", "48V lithium battery pack", "S3", 14),
         ("P-B36", "36V battery pack (stand-up)", "S3", 8), ("P-DMT", "AC drive motor", "S2", 60),
         ("P-CW", "Counterweight casting", "S6", 70), ("P-BLU", "Custom blue paint kit", "S4", 4),
         ("P-CSH", "Cold storage harness and heaters", "S5", 3), ("P-CTL", "Motor controller", "S7", 70)]
LEAD_DAYS = {"P-B48": 42, "P-B36": 42, "P-CW": 21, "P-MST3": 28, "P-MST8": 1.4, "P-RMST": 28, "P-DMT": 35,
             "P-CTL": 21, "P-LPG": 35, "P-DSL": 35, "P-BLU": 4.0, "P-CSH": 21}
BOM = [("8FGCU25", "P-MST3"), ("8FGCU25", "P-LPG"), ("8FGCU25", "P-CW"),
       ("8FGU25", "P-MST3"), ("8FGU25", "P-LPG"), ("8FGU25", "P-CW"),
       ("8FG35U", "P-MST8"), ("8FG35U", "P-DSL"), ("8FG35U", "P-CW"),
       ("8FBE20U", "P-MST3"), ("8FBE20U", "P-B48"), ("8FBE20U", "P-DMT"),
       ("8FBC25U", "P-MST3"), ("8FBC25U", "P-B48"), ("8FBC25U", "P-DMT"), ("8FBC25U", "P-CW"),
       ("4260", "P-MST3"), ("4260", "P-B36"), ("4260", "P-DMT"), ("4260", "P-CW"),
       ("8FGC45U", "P-MST8"), ("8FGC45U", "P-LPG"), ("8FGC45U", "P-CW"),
       ("8FBC15U", "P-MST3"), ("8FBC15U", "P-B48"), ("8FBC15U", "P-DMT"), ("8FBC15U", "P-CTL"),
       ("8FBE20U", "P-CTL"), ("8FBC25U", "P-CTL"), ("4260", "P-CTL"),
       ("BLU", "P-BLU"), ("CS", "P-CSH")]
# part, qty, arrival, advance shipping notice number
SHIPMENTS = [("P-B48", 18, "2026-12-15", "ASN-77120"), ("P-B48", 24, "2026-12-21", "ASN-77188"),
             ("P-B48", 30, "2026-12-29", "ASN-77231"), ("P-B48", 30, "2027-01-05", "ASN-77290"),
             ("P-MST3", 40, "2026-12-18", "ASN-55301"), ("P-MST3", 40, "2026-12-30", "ASN-55340"),
             ("P-MST8", 8, "2026-12-16", "ASN-55305"), ("P-MST8", 8, "2026-12-28", "ASN-55352"), ("P-MST8", 12, "2027-01-08", "ASN-55418"),
             ("P-RMST", 8, "2026-12-16", "ASN-55307"), ("P-RMST", 10, "2026-12-28", "ASN-55355"),
             ("P-LPG", 30, "2026-12-21", "ASN-61410"), ("P-LPG", 30, "2027-01-04", "ASN-61466"),
             ("P-DSL", 8, "2026-12-17", "ASN-61412"), ("P-DSL", 8, "2026-12-29", "ASN-61470"),
             ("P-B36", 10, "2026-12-16", "ASN-77125"), ("P-B36", 10, "2026-12-29", "ASN-77236"), ("P-B36", 12, "2027-01-12", "ASN-77302"),
             ("P-DMT", 40, "2026-12-21", "ASN-61420"), ("P-DMT", 30, "2027-01-04", "ASN-61480"),
             ("P-CW", 40, "2026-12-22", "ASN-90211"), ("P-CW", 30, "2027-01-05", "ASN-90260"),
             ("P-BLU", 6, "2026-12-22", "ASN-30118"), ("P-CSH", 10, "2026-12-23", "ASN-41702"),
             ("P-CTL", 30, "2026-12-28", "ASN-82014"),
             # later supplier confirmations, past the ProdTogo horizon (Forkcast uses them for JIT coverage)
             ("P-MST3", 60, "2027-01-18", "ASN-55412"), ("P-DMT", 40, "2027-01-18", "ASN-61533"),
             ("P-CTL", 60, "2027-01-11", "ASN-82077"), ("P-CTL", 60, "2027-01-25", "ASN-82130"),
             ("P-CTL", 40, "2027-02-08", "ASN-82190")]
# December is fully booked and January mostly, so stock and shipments are sized for that volume.
STOCK_SCALE = {"P-MST3": 2.6, "P-B48": 1.18, "P-DMT": 2.0, "P-CW": 2.0, "P-CTL": 1.08, "P-LPG": 1.35, "P-MST8": 1.4,
               "P-DSL": 1.5, "P-BLU": 4.0, "P-CSH": 3.5, "P-B36": 2.0}
# Supplier updates that came in after the Dec 11 release: ASN, new arrival date, units moved (None = all).
LATE_ASNS = [("ASN-77231", "2027-01-04", None),     # 48V batteries, Line 2 Jan 5
             ("ASN-55352", "2027-01-06", 10),       # heavy masts, Line 1 Jan 7
             ("ASN-55418", "2027-01-12", None),     # heavy masts, Line 1 Jan 13
             ("ASN-77290", "2027-01-17", 32),       # 48V batteries, Line 2 Jan 18
             ("ASN-61466", "2027-01-17", 18)]       # LPG engine kits, Line 1 Jan 18
# name, region, brand, national account, owned by TMHNA (TMHNA staff told us about 40% of dealers are company owned)
DEALERS = [("Hoosier Lift Trucks", "Midwest", "Toyota", 0, 1), ("Great Lakes Handling", "Midwest", "Toyota", 0, 1),
           ("Prairie Forklift Co.", "Plains", "Toyota", 0, 0), ("Ohio Valley Equipment", "Midwest", "Raymond", 0, 0),
           ("Bluegrass Lift Systems", "Southeast", "Toyota", 0, 1), ("Gulf Coast Material Handling", "South", "Raymond", 0, 0),
           ("Pacific Crest Lift", "West", "Toyota", 0, 0), ("Northeast Storage Solutions", "Northeast", "Raymond", 0, 1),
           ("Summit Retail Group (national account)", "National", "Toyota", 1, 0),
           ("Keystone Home Centers (national account)", "National", "Raymond", 1, 0)]
ISSUES = [
    ("QI-2026-062", "Counterweight bolts under torque on an 8FGC45U",
     "Final audit caught two bolts below spec on the 10,000 lb counterweight. Re-torqued before ship.",
     "8FGC45U", None, None, "FIN", "2026-11-24"),
    ("QI-2026-064", "Wrong mast chain kit staged for an 8FBC15U",
     "The 3,000 lb truck got the 5,000 lb chain kit. Caught at Mast, 15 minute delay.",
     "8FBC15U", None, "8FBC25U", "MST", "2026-12-02"),
    ("QI-2026-031", "Custom paint on 8FG35U ran past takt at Paint",
     "Large panels on the 8k frame needed a second cure cycle. Line waited 25 minutes.",
     "8FG35U", "BLU", None, "PNT", "2026-09-18"),
    ("QI-2026-044", "Heater wiring missed on 8FBC25U cold storage build",
     "Cold storage heater harness was not connected at Powertrain and was caught at final test. 2 hours rework.",
     "8FBC25U", "CS", None, "PWR", "2026-10-07"),
    ("QI-2026-052", "Mast fixture not reset between back to back heavy builds",
     "Two 4260 builds in a row overloaded the mast fixture crew. 40 minute line stop.",
     "4260", None, "4260", "MST", "2026-11-03"),
    ("QI-2026-058", "Wrong harness kit pulled after an 8FBC25U",
     "8FBC25U kit was staged next to the 4260 cold storage kit and the wrong one went to the line.",
     "4260", "CS", "8FBC25U", "FIN", "2026-11-20"),
]

MODEL_MIX = {"L1": [("8FGCU25", 40), ("8FGU25", 27), ("8FG35U", 20), ("8FGC45U", 13)],
             "L2": [("8FBE20U", 33), ("8FBC25U", 30), ("4260", 22), ("8FBC15U", 15)]}


# Open quotes in Quote Connect that are not orders yet. Forkcast's dealer layer reads these (synthetic).
# quote, dealer, model, qty, paint, cold storage, week the dealer expects to order, probability, note
QUOTES = [
    ("Q-5512", 9, "8FBE20U", 8, "STD", 1, "2027-01-04", .75, "Summit fleet refresh, cold storage DCs"),
    ("Q-5513", 9, "8FBC25U", 6, "STD", 0, "2027-01-11", .70, "Summit fleet refresh, second wave"),
    ("Q-5540", 10, "4260", 6, "YEL", 0, "2027-01-11", .65, "Keystone new DC in Ohio"),
    ("Q-5541", 10, "4260", 4, "YEL", 1, "2027-01-25", .55, "Keystone freezer aisle"),
    ("Q-5560", 1, "8FGCU25", 3, "STD", 0, "2027-01-18", .60, "Hoosier rental fleet"),
    ("Q-5561", 2, "8FGU25", 2, "YEL", 0, "2027-02-01", .50, "Great Lakes lumber yard"),
    ("Q-5562", 5, "8FG35U", 2, "BLU", 0, "2027-02-08", .45, "Bluegrass steel service center"),
    ("Q-5563", 7, "8FBE20U", 3, "STD", 0, "2027-02-15", .55, "Pacific Crest beverage DC"),
    ("Q-5564", 4, "4260", 2, "STD", 0, "2027-02-22", .40, "Ohio Valley 3PL"),
    ("Q-5565", 3, "8FGCU25", 4, "STD", 0, "2027-03-01", .50, "Prairie co-op season start"),
    ("Q-5566", 8, "4260", 3, "STD", 1, "2027-03-08", .45, "Northeast cold storage expansion"),
    ("Q-5567", 6, "8FBC25U", 2, "STD", 0, "2027-03-15", .35, "Gulf Coast port terminal"),
]


def make_builds(rng):
    """Trucks already built this month (Dec 1 to Dec 11), so the month view shows the full month."""
    rows, n = [], 801
    d = date(2026, 12, 1)
    while d < clock.today():
        if d.weekday() < 5 and d.isoformat() not in clock.PLANT_HOLIDAYS:
            for line in ("L1", "L2"):
                for slot in range(1, 7):
                    models, weights = zip(*MODEL_MIX[line])
                    rows.append((d.isoformat(), line, slot, str(n), rng.choices(models, weights)[0], rng.randint(1, 8),
                                 rng.choices(["STD", "YEL", "BLU"], [70, 20, 10])[0]))
                    n += 1
        d += timedelta(days=1)
    return rows


def make_orders(rng, days):
    """Synthetic dealer orders: about 5 per line per day for the first two weeks, fewer after."""
    orders = []
    n = 1001
    for i, day in enumerate(days):
        for line in ("L1", "L2"):
            # make to order: near weeks are mostly booked, later weeks fill up as dealers order
            # mid December: the rest of December is fully booked, January mostly, February on is mostly forecast
            count = 6 if day < "2027-01-01" else 5 if day < "2027-01-16" else 4 if day < "2027-01-23" else 2
            for _ in range(count):
                models, weights = zip(*MODEL_MIX[line])
                model = rng.choices(models, weights)[0]
                paint = rng.choices(["STD", "YEL", "BLU"], [70, 20, 10])[0]
                cs = 1 if line == "L2" and rng.random() < 0.15 else 0
                due = date.fromisoformat(day) + timedelta(days=rng.randint(2, 8))
                dealer = rng.randint(1, 8)
                orders.append([str(n), dealer, model, paint, cs, due.isoformat(), "normal"])
                n += 1
    # National account orders: a fleet of electric trucks due after the holidays.
    for k in range(6):
        orders.append([str(n), 9, "8FBE20U", "STD", 0, "2027-01-08", "normal"])
        n += 1
    for k in range(3):
        orders.append([str(n), 10, "4260", "YEL", 0, "2027-01-11", "normal"])
        n += 1
    # Booked early for February, past the planning window.
    for model, dealer, paint, cs, due in (("8FGCU25", 1, "STD", 0, "2027-02-22"), ("8FG35U", 3, "STD", 0, "2027-02-23"),
                                          ("8FBC25U", 2, "YEL", 0, "2027-02-24"), ("8FBE20U", 5, "STD", 1, "2027-02-25"),
                                          ("4260", 8, "STD", 0, "2027-02-26"), ("8FGU25", 7, "BLU", 0, "2027-03-01"),
                                          ("8FBE20U", 9, "STD", 0, "2027-03-03"), ("4260", 6, "YEL", 1, "2027-03-05")):
        orders.append([str(n), dealer, model, paint, cs, due, "normal"])
        n += 1
    return orders


def old_grid_slips(world, seats):
    """The baseline was typed into the old Excel grid, so it has a couple of slips in January:
    one truck per line sits a few days after its due date. Each one has a simple swap that fixes it,
    which is what the AI fix button finds in the demo. December stays clean."""
    _, base, _ = scheduler.evaluate(world, seats)
    for line_id in world.lines:
        keys = [k for k in scheduler.seat_keys(world) if k[0] == line_id and "2027-01-06" <= k[1] <= "2027-01-15"
                and (seats.get(k) or {}).get("order_id")]
        done = False
        for a in keys:
            for b in keys:
                gap = (scheduler.d(b[1]) - scheduler.d(a[1])).days
                if done or not 3 <= gap <= 6:
                    continue
                trial = scheduler.swap(seats, a, b)
                res, m, _ = scheduler.evaluate(world, trial)
                o = world.orders[trial[b]["order_id"]]
                if (m["red"] == base["red"] and m["risk"] == base["risk"] and m["rule_flags"] == base["rule_flags"]
                        and m["late"] == base["late"] + 1 and scheduler.d(b[1]) > scheduler.d(o["due_date"])):
                    seats, base, done = trial, m, True
    return seats


def build(db_path=None, password=None):
    db_path = db_path or db.path()
    password = password or os.environ.get("PRODTOGO_DEMO_PASSWORD") or DEFAULT_PASSWORD
    if os.path.exists(db_path):
        os.remove(db_path)
    conn = db.connect(db_path)
    conn.executescript(db.SCHEMA)
    for u in USERS:
        conn.execute("INSERT INTO users (username, role, full_name, title, pw_hash) VALUES (?,?,?,?,?)",
                     (*u, generate_password_hash(password)))
    conn.executemany("INSERT INTO lines VALUES (?,?,?,?)", LINES)
    conn.executemany("INSERT INTO families VALUES (?,?,?,?,?,?,?,?,?,?)", FAMILIES)
    conn.executemany("INSERT INTO stations VALUES (?,?,?)", STATIONS)
    stations = [s[0] for s in STATIONS]
    for code, name, line, brand, family, mins in MODELS:
        conn.execute("INSERT INTO models VALUES (?,?,?,?,?)", (code, name, line, brand, family))
        conn.executemany("INSERT INTO model_station VALUES (?,?,?)",
                         [(code, st, m) for st, m in zip(stations, mins)])
    conn.executemany("INSERT INTO options VALUES (?,?,?,?,?)", OPTIONS)
    conn.executemany("INSERT INTO suppliers VALUES (?,?,?)", SUPPLIERS)
    conn.executemany("INSERT INTO parts VALUES (?,?,?,?,?)",
                     [(p[0], p[1], p[2], round(p[3] * STOCK_SCALE.get(p[0], 1)), LEAD_DAYS.get(p[0], 28)) for p in PARTS])
    conn.executemany("INSERT INTO bom VALUES (?,?,1)", BOM)
    conn.executemany("INSERT INTO shipments (part_id, qty, arrival_date, asn) VALUES (?,?,?,?)",
                     [(pid, round(q * STOCK_SCALE.get(pid, 1)), when, asn) for pid, q, when, asn in SHIPMENTS])
    conn.executemany("INSERT INTO dealers (name, region, brand, national, owned) VALUES (?,?,?,?,?)", DEALERS)
    conn.executemany("INSERT INTO issues (code, title, detail, model_code, option_code, prev_model, station_id, "
                     "occurred) VALUES (?,?,?,?,?,?,?,?)", ISSUES)

    rng = random.Random(9)
    days = clock.build_days()
    for o in make_orders(rng, days):
        conn.execute("INSERT INTO orders (order_no, dealer_id, model_code, paint, cold_storage, due_date, priority, "
                     "created_at) VALUES (?,?,?,?,?,?,?,?)", (*o, "2026-11-30 08:00:00"))

    conn.executemany("INSERT INTO builds (build_date, line_id, slot, order_no, model_code, dealer_id, paint) "
                     "VALUES (?,?,?,?,?,?,?)", make_builds(random.Random(4)))
    conn.executemany("INSERT INTO quotes (quote_no, dealer_id, model_code, qty, paint, cold_storage, week_start, "
                     "probability, note) VALUES (?,?,?,?,?,?,?,?,?)", QUOTES)
    forkcast.publish_to_prodtogo(conn, None)   # today's plan (the dealer forecast as PIRs) becomes ProdTogo's planned demand

    # Baseline: the schedule released at the Dec 11 meeting. Its first week is now frozen.
    users = {r["username"]: dict(r) for r in conn.execute("SELECT * FROM users")}
    world = scheduler.World(conn)
    seats = scheduler.generate(world, "balanced", sequence=False)  # built by hand in the old grid
    seats = old_grid_slips(world, seats)
    cur = conn.execute(
        "INSERT INTO schedules (name, objective, status, created_by, created_at, submitted_by, submitted_at, "
        "approved_by, approved_at, released_by, released_at, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("Week 51 baseline", "balanced", "released", users["planner"]["user_id"], "2026-12-10 15:00:00",
         users["planner"]["user_id"], "2026-12-10 16:30:00", users["manager"]["user_id"], "2026-12-11 09:10:00",
         users["manager"]["user_id"], "2026-12-11 09:15:00", "Released after the Dec 11 schedule meeting."))
    sid = cur.lastrowid
    scheduler.save_seats(conn, sid, seats)
    result, _, _ = scheduler.evaluate(world, seats)
    for info in result.values():
        if not info["frozen"]:
            continue   # January rule flags stay open, so the demo can fix them with a swap or an override
        for code in info["needs_override"]:
            conn.execute("INSERT INTO overrides (schedule_id, order_id, rule_code, reason, user_id, created_at) "
                         "VALUES (?,?,?,?,?,?)", (sid, info["order"]["order_id"], code,
                                                  "Accepted at the Dec 11 schedule meeting. Extra floater at the station.",
                                                  users["manager"]["user_id"], "2026-12-11 09:05:00"))
    integrations.release_messages(conn, sid, seats, world, when="2026-12-11 09:15:00")
    # After the release, suppliers pushed ship dates back (ASN updates). The parts still land, but only the
    # day before the build, so runs of trucks turn yellow in January. Each run can be cleared by building
    # those trucks after the part lands and pulling up trucks that do not need it.
    for asn, new_date, qty in LATE_ASNS:
        old_date, total, part_id = conn.execute("SELECT arrival_date, qty, part_id FROM shipments WHERE asn = ?",
                                                (asn,)).fetchone()
        if qty is None or qty >= total:
            conn.execute("UPDATE shipments SET arrival_date = ? WHERE asn = ?", (new_date, asn))
            text = f"Supplier updated {asn}: arrival moved from {old_date} to {new_date}"
        else:   # the supplier split the shipment and the second part comes later
            conn.execute("UPDATE shipments SET qty = ? WHERE asn = ?", (total - qty, asn))
            conn.execute("INSERT INTO shipments (part_id, qty, arrival_date, asn) VALUES (?,?,?,?)",
                         (part_id, qty, new_date, asn + "-2"))
            text = f"Supplier split {asn}: {qty} of {total} units now arrive {new_date} (was {old_date})"
        db.integration_event(conn, "SAP MM (released API)", "in", text)
    db.audit(conn, users["manager"], "schedule.release", f"schedule {sid}", "Week 51 baseline released (seed data)")
    conn.commit()
    conn.close()
    return db_path


if __name__ == "__main__":
    path = build()
    pw = "from PRODTOGO_DEMO_PASSWORD" if os.environ.get("PRODTOGO_DEMO_PASSWORD") else f"'{DEFAULT_PASSWORD}'"
    print(f"Built {path} with synthetic data. Demo password: {pw}.")
    sys.exit(0)
