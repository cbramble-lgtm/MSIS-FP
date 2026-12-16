"""ProdTogo inside a simulated TMHNA Work Zone launchpad.

Routes only. Scheduling math is in scheduler.py, governance rules in planning.py,
simulated SAP and MES connections in integrations.py, the knowledge graph in kg.py.
"""
import json
import os
import secrets
from functools import wraps

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request, session,
                   url_for)
from werkzeug.security import check_password_hash

import agent
import assistant
import clock
import db
import edits
import forkcast as forkcast_mod
import integrations
import kg
import planning
import scheduler

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("PRODTOGO_SECRET_KEY") or secrets.token_hex(32)

AGENT_EXAMPLES = ["prioritize the Summit national account this week", "keep paint changeovers low",
                  "focus on Midwest dealers", "the battery shipment is 3 days late"]

ROLE_NAMES = {"planner": "Production planner", "manager": "Plant operations manager",
              "line_lead": "Line lead", "demand_planner": "Demand planner", "viewer": "Viewer (read only)"}


# What each role can and cannot do in each app. Shown in the role menu and on the Roles and access page,
# and enforced in the routes and in planning.py / edits.py / forkcast.py.
RIGHTS = {
    "prodtogo": {
        "planner": (["View every screen", "Make AI drafts", "Edit days after the freeze", "Submit for sign off"],
                    ["Change frozen days", "Sign off", "Release"]),
        "manager": (["View every screen", "Edit drafts and frozen days (with a reason)", "Sign off other people's work",
                     "Release to the line", "Yes Go"], ["Sign off a schedule they drafted or changed"]),
        "line_lead": (["View the schedule", "Yes Go on the line screen"], ["Edit schedules", "Sign off", "Release"]),
        "demand_planner": (["View the schedule and orders to plan"], ["Edit schedules", "Sign off", "Release"]),
        "viewer": (["View every screen"], ["Change anything"]),
    },
    "forkcast": {
        "demand_planner": (["View forecasts", "Use Forkcast or keep the SAP forecast", "Reset the plan (demo)"],
                           ["Build or release schedules"]),
        "planner": (["View forecasts and the decision log"], ["Change the plan"]),
        "manager": (["View forecasts and the decision log"], ["Change the plan"]),
        "line_lead": (["View forecasts"], ["Change the plan"]),
        "viewer": (["View forecasts and the decision log"], ["Change the plan"]),
    },
}

# ---------------------------------------------------------------- plumbing

def get_db():
    if "db" not in g:
        g.db = db.connect()
    return g.db


@app.teardown_appcontext
def close_db(exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def login_required(*roles):
    """Visitors go to /login. If roles are given, other roles get 403."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = None
            if "user_id" in session:
                user = get_db().execute("SELECT * FROM users WHERE user_id = ?", (session["user_id"],)).fetchone()
            if user is None:
                session.clear()
                return redirect(url_for("login", next=request.path))
            if roles and user["role"] not in roles:
                abort(403)
            g.user = user
            return view(*args, **kwargs)
        return wrapped
    return decorator


def seat_id(key):
    return f"{key[0]}_{key[1]}_{key[2]}"


def parse_seat(text):
    try:
        line_id, day, slot = text.split("_")
        clock.date.fromisoformat(day)
        return (line_id, day, int(slot))
    except (ValueError, AttributeError):
        abort(400)


@app.template_filter("month_label")
def _month_label(m):
    return month_label(m)


@app.context_processor
def helpers():
    task_count = len(tasks_for(g.user)) if g.get("user") else 0
    switch = picker_users() if g.get("user") else []
    return {"task_count": task_count, "SWITCH_USERS": switch, "RIGHTS": RIGHTS, "nice": clock.nice, "seat_id": seat_id, "ROLE_NAMES": ROLE_NAMES, "today": clock.today(),
            "PAINT_NAMES": scheduler.PAINT_NAMES, "RULES": scheduler.RULES, "OBJECTIVES": scheduler.OBJECTIVES,
            "freeze_end": clock.freeze_end()}


@app.errorhandler(403)
def forbidden(e):
    return render_template("error.html", code=403, message="Your role does not have access to this page."), 403


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, message="That page does not exist."), 404


@app.errorhandler(400)
def bad_request(e):
    return render_template("error.html", code=400, message="That request was not valid."), 400


def blocked(exc, to):
    flash(str(exc), "error")
    return redirect(to)


def load_schedule(schedule_id):
    sched = planning.get(get_db(), schedule_id)
    if sched is None:
        abort(404)
    return sched


def user_names():
    return {r["user_id"]: r["full_name"] for r in get_db().execute("SELECT user_id, full_name FROM users")}


# ---------------------------------------------------------------- sign in and launchpad

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        user = get_db().execute("SELECT * FROM users WHERE username = ?",
                                (request.form.get("username", "").strip().lower(),)).fetchone()
        sso = request.form.get("sso") == "1"   # simulated Entra ID: picking an account signs you in
        if user is None or (not sso and not check_password_hash(user["pw_hash"], request.form.get("password", ""))):
            error = "That account could not be signed in."
        else:
            session.clear()
            session["user_id"] = user["user_id"]
            db.audit(get_db(), user, "login", "", "Simulated Microsoft Entra ID single sign on")
            get_db().commit()
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("launchpad"))
    return render_template("login.html", error=error, users=picker_users(), pick=request.args.get("step") == "pick")


DEMO_ACCOUNTS = ["demand", "planner", "manager", "linelead"]   # the four the demo uses, in demo order


def picker_users():
    rows = {r["username"]: r for r in get_db().execute("SELECT username, full_name, role, title FROM users")}
    return [rows[u] for u in DEMO_ACCOUNTS if u in rows]


@app.route("/logout", methods=["POST"])
@login_required()
def logout():
    session.clear()
    flash("You are signed out.")
    return redirect(url_for("login"))


# Work Zone home. Everyone sees both planning apps; what they can do inside differs by role.
# (title, subtitle, endpoint, logo, size, kpi key, kpi unit)
APP_TILES = [("Forkcast", "Demand forecasts", "forkcast", "logo_forkcast", "wide", "decide", "to decide"),
             ("ProdTogo", "Production scheduling", "prodtogo_home", "logo_prodtogo", "wide", "short", "trucks short")]
TOOL_TILES = [("My Inbox", "Tasks for you", "inbox", "inbox", "", "tasks", ""),
              ("Line Screen", "Yes Go confirmations", "mes", "screen", "", "yes_go", "to confirm"),
              ("Instant Quote", "Build window for customers", "instant_quote", "logo_quote", "", None, ""),
              ("Roles and Access", "Who can do what", "roles", "shield", "", None, ""),
              ("How it is built", "Tech stack", "architecture", "layers", "", None, "")]
ACCESS_LABEL = {
    "demand_planner": {"forkcast": "Decide", "prodtogo_home": "View"},
    "planner": {"forkcast": "View", "prodtogo_home": "Draft and edit"},
    "manager": {"forkcast": "View", "prodtogo_home": "Approve and release"},
    "line_lead": {"forkcast": "View", "prodtogo_home": "View, Yes Go"},
    "viewer": {"forkcast": "View", "prodtogo_home": "View"},
}


def tasks_for(user):
    """My Inbox: the few things waiting on this person, like the SAP My Inbox app."""
    conn = get_db()
    out = []
    if user["role"] == "manager":
        for s in conn.execute("SELECT * FROM schedules WHERE status = 'submitted' ORDER BY schedule_id DESC"):
            out.append({"title": f"Sign off schedule v{s['schedule_id']}", "sub": s["name"],
                        "url": url_for("schedule", schedule_id=s["schedule_id"])})
        for s in conn.execute("SELECT * FROM schedules WHERE status = 'approved' ORDER BY schedule_id DESC"):
            out.append({"title": f"Release schedule v{s['schedule_id']}", "sub": "Signed off, not released yet",
                        "url": url_for("schedule", schedule_id=s["schedule_id"])})
    if user["role"] in ("planner", "manager"):
        for s in conn.execute("SELECT * FROM schedules WHERE status = 'draft' AND note IS NOT NULL ORDER BY schedule_id DESC"):
            out.append({"title": f"Rework schedule v{s['schedule_id']}", "sub": "Sent back: " + s["note"],
                        "url": url_for("schedule", schedule_id=s["schedule_id"])})
    if user["role"] == "demand_planner":
        n = len(forkcast_mod.Forecast(conn).open_decisions())
        if n:
            out.append({"title": f"Decide on {n} monthly truck forecasts", "sub": "Forkcast and the SAP forecast differ by 5% or more",
                        "url": url_for("forkcast")})
    if user["role"] in ("line_lead", "manager"):
        n = conn.execute("SELECT COUNT(*) FROM mes_messages WHERE status = 'sent' AND build_date = ?",
                         (clock.today().isoformat(),)).fetchone()[0]
        if n:
            out.append({"title": f"Confirm {n} trucks for today", "sub": "Yes Go on the line screen", "url": url_for("mes")})
    return out


@app.route("/")
@login_required()
def launchpad():
    conn = get_db()
    tasks = tasks_for(g.user)
    role = g.user["role"]
    today = clock.today().isoformat()
    released = integrations.current_released(conn)
    world, seats, _, result, metrics, unscheduled = planning.view(conn, released)
    fc = forkcast_mod.Forecast(conn)
    trucks = fc.trucks()
    counts = {"tasks": len(tasks),
              "yes_go": conn.execute("SELECT COUNT(*) FROM mes_messages WHERE status = 'sent' AND build_date = ?",
                                     (today,)).fetchone()[0],
              "decide": len(fc.open_decisions()), "short": metrics.get("red", 0), "unseated": len(unscheduled)}
    snapshot = {
        "today": sum(1 for k, i in result.items() if k[1] == today and i["order"]),
        "week": sum(1 for k, i in result.items() if clock.is_frozen(k[1]) and i["order"]),
        "on_time": metrics.get("on_time_pct", 0), "risk": len(planning.parts_at_risk(result)),
        "dealer": sum(t["dealer"] for t in trucks), "fork": sum(t["fork"] for t in trucks),
        "decided": sum(1 for t in trucks if t["decision"]), "trucks": len(trucks),
        "months_decided": sum(len(t["decided_months"]) for t in trucks), "months_total": sum(len(t["months"]) for t in trucks),
        "released": released, "drafts": conn.execute("SELECT COUNT(*) FROM schedules WHERE status = 'draft'").fetchone()[0],
        "waiting": conn.execute("SELECT COUNT(*) FROM schedules WHERE status IN ('submitted','approved')").fetchone()[0],
    }
    activity = conn.execute("SELECT * FROM audit WHERE action NOT IN ('login') ORDER BY audit_id DESC LIMIT 5").fetchall()
    return render_template("launchpad.html", apps=APP_TILES, tools=TOOL_TILES, tasks=tasks, counts=counts,
                           access=ACCESS_LABEL.get(role, {}), snap=snapshot, activity=activity, names=user_names())


ACCESS = [
    # (app, action, roles that can, control)
    ("Forkcast", "View forecasts", {"demand_planner", "planner", "manager", "line_lead", "viewer"}, ""),
    ("Forkcast", "Use Forkcast or keep the SAP forecast", {"demand_planner"}, "Whoever sets demand cannot build the schedule"),
    ("ProdTogo", "View the schedule, daily build and orders to plan", {"demand_planner", "planner", "manager", "line_lead", "viewer"}, ""),
    ("ProdTogo", "Make AI drafts and edit days after the freeze", {"planner", "manager"}, "The AI only drafts"),
    ("ProdTogo", "Change a frozen day", {"manager"}, "Needs a reason and a second manager's sign off"),
    ("ProdTogo", "Sign off", {"manager"}, "Never the person who drafted or changed it"),
    ("ProdTogo", "Release to the ERP and the line", {"manager"}, "Only after sign off"),
    ("ProdTogo", "Yes Go on the line screen", {"line_lead", "manager"}, ""),
]


@app.route("/roles")
@login_required()
def roles():
    users = get_db().execute("SELECT username, full_name, role, title FROM users ORDER BY user_id").fetchall()
    order = ["demand_planner", "planner", "manager", "line_lead", "viewer"]
    return render_template("roles.html", access=ACCESS, order=order, users=users)


@app.route("/architecture")
@login_required()
def architecture():
    events = get_db().execute("SELECT * FROM integration_events ORDER BY event_id DESC LIMIT 12").fetchall()
    return render_template("architecture.html", events=events)


@app.route("/inbox")
@login_required()
def inbox():
    conn = get_db()
    tasks = tasks_for(g.user)
    if g.user["role"] == "manager":
        items = conn.execute("SELECT * FROM schedules WHERE status IN ('submitted','approved') ORDER BY schedule_id DESC").fetchall()
    elif g.user["role"] == "planner":
        items = conn.execute("SELECT * FROM schedules WHERE status = 'draft' AND note IS NOT NULL ORDER BY schedule_id DESC").fetchall()
    else:
        items = []
    return render_template("inbox.html", items=items, names=user_names(), tasks=tasks)


@app.route("/audit")
@login_required("manager", "viewer")
def audit_log():
    rows = get_db().execute("SELECT * FROM audit ORDER BY audit_id DESC LIMIT 300").fetchall()
    return render_template("audit.html", rows=rows)


# ---------------------------------------------------------------- ProdTogo

MONTHS = ["2026-12", "2027-01", "2027-02", "2027-03"]


def month_label(m):
    return clock.date.fromisoformat(m + "-01").strftime("%B %Y")


def workdays(month):
    d = clock.date.fromisoformat(month + "-01")
    out = []
    while d.strftime("%Y-%m") == month:
        if d.weekday() < 5 and d.isoformat() not in clock.PLANT_HOLIDAYS:
            out.append(d.isoformat())
        d += clock.timedelta(days=1)
    return out


def month_view(conn, world, month):
    """Rows for the month: days already built, days on the schedule, and an outlook for weeks past the plan."""
    today = clock.today().isoformat()
    rows, later = [], []
    for day in workdays(month):
        if day < today:
            rows.append(("built", day))
        elif day in world.days:
            rows.append(("seat", day))
        else:
            later.append(day)
    outlook = []
    weeks = sorted({scheduler.week_start(x) for x in later})
    for wk in weeks:
        days = [x for x in later if scheduler.week_start(x) == wk]
        plan = forkcast_mod.planned_by_model(conn, wk)
        end = (clock.date.fromisoformat(wk) + clock.timedelta(days=6)).isoformat()
        booked = {r["model_code"]: r["n"] for r in conn.execute(
            "SELECT model_code, COUNT(*) n FROM orders WHERE status = 'open' AND due_date BETWEEN ? AND ? GROUP BY 1",
            (wk, end))}
        quotes = conn.execute("SELECT q.*, d.name dealer FROM quotes q JOIN dealers d USING (dealer_id) "
                              "WHERE week_start = ? ORDER BY quote_no", (wk,)).fetchall()
        lines = []
        for line_id, line in world.lines.items():
            models = [m for m, r in world.models.items() if r["line_id"] == line_id]
            cap = line["slots_per_day"] * len(days)
            p = sum(plan.get(m, 0) for m in models)
            b = sum(booked.get(m, 0) for m in models)
            lines.append({"line": line, "cap": cap, "plan": p, "booked": b, "expected": max(0, p - b),
                          "load": round(100 * p / cap) if cap else 0,
                          "mix": [(m, plan.get(m, 0)) for m in models]})
        outlook.append({"week": wk, "w": forkcast_mod.week_of(wk), "days": len(days), "lines": lines, "quotes": quotes})
    return rows, outlook


def version_list(conn):
    return conn.execute("SELECT schedule_id, name, status FROM schedules WHERE status IN "
                        "('released','draft','submitted','approved') ORDER BY schedule_id DESC").fetchall()


@app.route("/prodtogo")
@login_required()
def prodtogo_home():
    if g.user["role"] == "line_lead":
        return redirect(url_for("mes"))
    released = integrations.current_released(get_db())
    if released is None:
        return redirect(url_for("schedules"))
    return redirect(url_for("schedule", schedule_id=released["schedule_id"], month=request.args.get("month") or None))


@app.route("/prodtogo/day")
@login_required()
def day_view():
    """Exactly what each line builds on one day, in build order. Past days show what was built."""
    conn = get_db()
    sid = request.args.get("schedule", type=int)
    sched = planning.get(conn, sid) if sid else integrations.current_released(conn)
    if sched is None:
        abort(404)
    world, seats, _, result, _, _, changed = planning.view(conn, sched, with_changed=True)
    day = request.args.get("d") or world.days[0]
    month = day[:7]
    if month not in MONTHS:
        abort(404)
    month_days = [x for x in workdays(month) if x < clock.today().isoformat() or x in world.days]
    if day not in month_days:
        abort(404)
    first_days = []
    for m in MONTHS:
        ds = [x for x in workdays(m) if x in world.days]
        if ds:
            first_days.append((m, clock.today().isoformat() if m == clock.today().strftime("%Y-%m") else ds[0]))
    built = day < clock.today().isoformat()
    lines = []
    for line_id, line in world.lines.items():
        if built:
            rows = conn.execute("SELECT b.*, d.name dealer FROM builds b LEFT JOIN dealers d USING (dealer_id) "
                                "WHERE build_date = ? AND line_id = ? ORDER BY slot", (day, line_id)).fetchall()
        else:
            rows = [result[(line_id, day, s)] for s in range(1, line["slots_per_day"] + 1)]
        lines.append((line_id, line, rows))
    if built:
        summary = {"trucks": sum(len(r) for _, _, r in lines)}
    else:
        all_rows = [r for _, _, rows in lines for r in rows]
        summary = {"trucks": sum(1 for r in all_rows if r["order"]),
                   "held": sum(1 for r in all_rows if r["forecast"]),
                   "open": sum(1 for r in all_rows if r["status"] == "open"),
                   "check": sum(1 for r in all_rows if r["status"] in ("yellow", "red"))}
    can_edit = not built and edits.can_edit(g.user, sched)
    targets = {}
    if can_edit:
        for line_id in world.lines:
            opts = []
            for dd in world.days:
                if dd == day or (clock.is_frozen(dd) and g.user["role"] != "manager"):
                    continue
                for s in range(1, world.lines[line_id]["slots_per_day"] + 1):
                    info = result[(line_id, dd, s)]
                    what = (f"SO {info['order']['order_no']} {info['order']['model_code']}" if info["order"]
                            else f"held {info['forecast']}" if info["forecast"] else "open")
                    opts.append((seat_id((line_id, dd, s)), f"{clock.nice(dd)} · {'ABCDEF'[s - 1]} · {what}"
                                 + (" · frozen" if clock.is_frozen(dd) else "")))
            targets[line_id] = opts
    return render_template("day.html", sched=sched, world=world, day=day, lines=lines, summary=summary,
                           frozen=clock.is_frozen(day), built=built, can_edit=can_edit, targets=targets,
                           others=version_list(conn), month=month, month_days=month_days, months=MONTHS,
                           changed=changed, pending=edits.pending(conn, sched["schedule_id"]),
                           first_days=first_days)


@app.route("/prodtogo/schedules")
@login_required()
def schedules():
    conn = get_db()
    rows = conn.execute("SELECT * FROM schedules WHERE status != 'discarded' ORDER BY schedule_id DESC").fetchall()
    return render_template("schedules.html", rows=rows, names=user_names(), describe=planning.describe_params)


@app.route("/prodtogo/schedule/<int:schedule_id>")
@login_required()
def schedule(schedule_id):
    conn = get_db()
    sched = load_schedule(schedule_id)
    world, seats, overrides, result, metrics, unscheduled, changed = planning.view(conn, sched, with_changed=True)
    selected = None
    explain, suggestions, move_targets, graph_link, ai_fix = [], [], [], None, None
    month = request.args.get("month") or clock.today().strftime("%Y-%m")
    if month not in MONTHS:
        month = MONTHS[0]
    month_rows, outlook = month_view(conn, world, month)
    if request.args.get("seat"):
        key = parse_seat(request.args["seat"])
        selected = result.get(key)
        if selected is None:
            abort(404)
        explain = scheduler.explain(world, selected, seats)
        if selected["status"] == "red":
            suggestions = scheduler.swap_suggestions(world, seats, key, overrides)
        elif g.user["role"] in ("planner", "manager") and sched["status"] in ("released", "draft"):
            ai_fix = scheduler.fix_suggestion(world, seats, key, overrides)
        mgr = g.user["role"] == "manager"
        move_targets = []
        for k in scheduler.seat_keys(world):
            if k[0] != key[0] or k == key or (clock.is_frozen(k[1]) and not mgr):
                continue
            info = result[k]
            what = (f"SO {info['order']['order_no']} {info['order']['model_code']}" if info["order"]
                    else f"hold {info['forecast']}" if info["forecast"] else "open")
            move_targets.append((seat_id(k), k[1], f"{clock.nice(k[1])} · seat {'ABCDEF'[k[2] - 1]} · {what}"
                                 + (" · frozen" if clock.is_frozen(k[1]) else "")))
    cr, cr_plan, tool_call = None, {}, ""
    if request.args.get("cr"):
        cr = conn.execute("SELECT * FROM change_requests WHERE cr_id = ? AND schedule_id = ?",
                          (request.args.get("cr", type=int), schedule_id)).fetchone()
        if cr:
            cr_plan = json.loads(cr["plan"])
            if isinstance(cr_plan, list):
                cr_plan = {"kind": "edit", "moves": cr_plan}
            if cr_plan.get("kind") == "solve":
                a = cr_plan["args"]
                call = {"objective": a["objective"], **agent.solver_settings(a)}
                if a.get("shortage"):
                    call["shortage"] = a["shortage"]
                call["respect_freeze"] = True
                tool_call = agent.TOOL_NAME + "(" + json.dumps(call, indent=2) + ")"
    base_metrics = None
    if sched["base_id"]:
        base = planning.get(conn, sched["base_id"])
        if base:
            base_metrics = planning.view(conn, base)[4]
    fx = conn.execute("SELECT f.*, u.full_name FROM freeze_exceptions f JOIN users u USING (user_id) "
                      "WHERE schedule_id = ?", (schedule_id,)).fetchall()
    ov_rows = conn.execute("SELECT o.*, u.full_name, r.order_no FROM overrides o JOIN users u USING (user_id) "
                           "JOIN orders r USING (order_id) WHERE schedule_id = ? ORDER BY override_id DESC",
                           (schedule_id,)).fetchall()
    blockers = planning.signoff_blockers(conn, g.user, sched) if sched["status"] == "submitted" else []
    built = {(r["line_id"], r["build_date"], r["slot"]): r for r in conn.execute("SELECT * FROM builds")}
    activity = conn.execute("SELECT * FROM audit WHERE target = ? OR (action LIKE 'edit.%' AND target LIKE ?) "
                            "ORDER BY audit_id DESC LIMIT 4", (f"schedule {schedule_id}", f"%{schedule_id}%")).fetchall()
    fc_changes = conn.execute("SELECT c.*, u.full_name FROM forecast_changes c LEFT JOIN users u USING (user_id) "
                              "ORDER BY change_id DESC LIMIT 10").fetchall()
    fc_open = [c for c in fc_changes if c["applied_schedule_id"] is None]
    line_load = []
    for line_id, line in world.lines.items():
        infos = [i for k, i in result.items() if k[0] == line_id]
        line_load.append({"line": line, "orders": sum(1 for i in infos if i["order"]),
                          "holds": sum(1 for i in infos if i["forecast"]),
                          "open": sum(1 for i in infos if i["status"] == "open"), "seats": len(infos)})
    return render_template("schedule.html", activity=activity, line_load=line_load, month=month, months=MONTHS, month_rows=month_rows, outlook=outlook,
                           built=built, changed=changed, pending=edits.pending(conn, schedule_id),
                           risk_parts=planning.parts_at_risk(result), versions=version_list(conn),
                           has_ai=conn.execute("SELECT COUNT(*) FROM ai_assignments WHERE schedule_id = ?",
                                               (schedule_id,)).fetchone()[0] > 0,
                           sched=sched, world=world, result=result, metrics=metrics,
                           unscheduled=unscheduled, selected=selected, explain=explain, suggestions=suggestions,
                           move_targets=move_targets, ai_fix=ai_fix, fc_changes=fc_changes, fc_open=fc_open, cr=cr, cr_plan=cr_plan, tool_call=tool_call,
                           agent_examples=AGENT_EXAMPLES, base_metrics=base_metrics, fx=fx, ov_rows=ov_rows,
                           blockers=blockers, names=user_names(), examples=assistant.EXAMPLES,
                           can_edit=sched["status"] in planning.EDITABLE.get(g.user["role"], ()),
                           describe=planning.describe_params(db.params(sched)))


def _action(schedule_id, fn, ok_message, *args):
    conn = get_db()
    sched = load_schedule(schedule_id)
    try:
        fn(conn, g.user, sched, *args)
        conn.commit()
        flash(ok_message)
    except planning.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    back = request.form.get("back") or ""
    if not back.startswith("/") or back.startswith("//"):
        back = url_for("schedule", schedule_id=schedule_id)
    return redirect(back)


@app.route("/prodtogo/schedule/<int:schedule_id>/move", methods=["POST"])
@login_required("planner", "manager")
def move_seat(schedule_id):
    a, b = parse_seat(request.form.get("from", "")), parse_seat(request.form.get("to", ""))
    resp = _action(schedule_id, planning.move, "Seats swapped. Rules and parts were checked again.", a, b,
                   request.form.get("reason", ""))
    return resp


def _back(default):
    back = request.form.get("back") or ""
    return back if back.startswith("/") and not back.startswith("//") else default


@app.route("/prodtogo/schedule/<int:schedule_id>/edit", methods=["POST"])
@login_required("planner", "manager")
def manual_edit(schedule_id):
    """Edit schedule: open a draft copy of the released plan for hand changes."""
    conn = get_db()
    try:
        sid = planning.manual_draft(conn, g.user, load_schedule(schedule_id))
        conn.commit()
    except planning.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
        return redirect(url_for("schedule", schedule_id=schedule_id))
    flash("Editing a copy of the released schedule. Click a truck, then Move or swap. Nothing changes on the line until it is signed off and released.")
    if request.form.get("day"):
        return redirect(url_for("day_view", schedule=sid, d=request.form["day"]))
    return redirect(url_for("schedule", schedule_id=sid, month=request.form.get("month") or None,
                            seat=request.form.get("seat") or None) + ("#panel" if request.form.get("seat") else ""))


@app.route("/prodtogo/schedule/<int:schedule_id>/holds-to-end", methods=["POST"])
@login_required("planner", "manager")
def holds_to_end(schedule_id):
    """Move one hold (seat=...) or every plain hold to the end of the schedule; booked trucks move up.
    From the released plan this opens a manual edit copy first."""
    conn = get_db()
    sched = load_schedule(schedule_id)
    try:
        if sched["status"] == "released":
            schedule_id = planning.manual_draft(conn, g.user, sched)
            sched = load_schedule(schedule_id)
        world = scheduler.World(conn, db.params(sched), sched["scenario_group"])
        base_seats = scheduler.load_seats(conn, schedule_id)
        before, _ = edits.with_pending(conn, world, schedule_id, base_seats)
        if request.form.get("seat") and request.form.get("mode") == "remove":
            was_order = bool((before.get(parse_seat(request.form["seat"])) or {}).get("order_id"))
            edits.remove_hold(conn, g.user, sched, world, base_seats, parse_seat(request.form["seat"]),
                              request.form.get("reason", ""))
            what = ("Truck removed (the order is cancelled when you save)" if was_order else "Hold removed") + \
                   ", every booked truck behind it moved up one seat. Click Re-solve from here to let the AI tidy up"
        elif request.form.get("seat"):
            edits.hold_to_end(conn, g.user, sched, world, base_seats, parse_seat(request.form["seat"]))
            what = "Hold moved to the end, the trucks behind it moved up one seat"
        else:
            n = edits.holds_to_end(conn, g.user, sched, world, base_seats)
            if not n:
                raise edits.Blocked("Every hold is already behind the booked orders.")
            what = f"{n} hold{'s' if n != 1 else ''} moved to the end, booked trucks moved up"
        after, _ = edits.with_pending(conn, world, schedule_id, base_seats)
        notes = edits.impact(world, scheduler.load_overrides(conn, schedule_id), before, after)
        conn.commit()
        flash(f"Not saved yet: {what}. AI check: " + ("; ".join(notes[:3]) if notes else "no new flags") + ". Save or Discard.",
              "warn" if notes else "message")
    except (edits.Blocked, planning.Blocked, ValueError) as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(url_for("schedule", schedule_id=schedule_id, month=request.form.get("month") or None))


@app.route("/prodtogo/schedule/<int:schedule_id>/resolve-here", methods=["POST"])
@login_required("planner", "manager")
def resolve_here(schedule_id):
    """Re-solve from here: the AI reseats only the trucks after the hand change."""
    conn = get_db()
    sched = load_schedule(schedule_id)
    world = scheduler.World(conn, db.params(sched), sched["scenario_group"])
    try:
        out = edits.resolve_from_here(conn, g.user, sched, world, scheduler.load_seats(conn, schedule_id))
        ov = scheduler.load_overrides(conn, schedule_id)
        rb, mb, _ = scheduler.evaluate(world, out["before"], ov)
        ra, ma, _ = scheduler.evaluate(world, out["after"], ov)
        conn.commit()
        yb = sum(1 for i in rb.values() if i["status"] in ("yellow", "red"))
        ya = sum(1 for i in ra.values() if i["status"] in ("yellow", "red"))
        if not out["swaps"]:
            flash("AI re-solve: no swap outside the freeze makes the plan better. Nothing moved.")
        else:
            bits = []
            for key, word in (("risk", "parts at risk"), ("late", "late"), ("rule_flags", "rule flags"), ("red", "short")):
                dv = ma.get(key, 0) - mb.get(key, 0)
                if dv:
                    bits.append(f"{word} {mb.get(key, 0)} → {ma.get(key, 0)}")
            flash(f"AI re-solve: yellow seats {yb} → {ya} with {out['swaps']} swap{'s' if out['swaps'] != 1 else ''}"
                  + (" (" + ", ".join(bits) + ")" if bits else "") + ". Your own changes stayed locked. Save, or Undo re-solve.")
    except edits.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(_back(url_for("schedule", schedule_id=schedule_id)))


@app.route("/prodtogo/schedule/<int:schedule_id>/resolve-undo", methods=["POST"])
@login_required("planner", "manager")
def resolve_undo(schedule_id):
    conn = get_db()
    n = edits.undo_resolve(conn, load_schedule(schedule_id))
    conn.commit()
    flash(f"Undid the AI re-solve ({n} swaps). Your own changes are still there." if n else "Nothing to undo.")
    return redirect(_back(url_for("schedule", schedule_id=schedule_id)))


@app.route("/prodtogo/schedule/<int:schedule_id>/forecast-holds", methods=["POST"])
@login_required("planner", "manager")
def forecast_holds(schedule_id):
    """Update holds: redo only the forecast holds from the new Forkcast plan. Booked trucks do not move."""
    conn = get_db()
    sched = load_schedule(schedule_id)
    try:
        if sched["status"] == "released":
            schedule_id = planning.manual_draft(conn, g.user, sched)
            sched = load_schedule(schedule_id)
        world = scheduler.World(conn, db.params(sched), sched["scenario_group"])
        n = edits.refresh_holds(conn, g.user, sched, world, scheduler.load_seats(conn, schedule_id))
        conn.execute("UPDATE forecast_changes SET applied_schedule_id = ?, applied_at = ? WHERE applied_schedule_id IS NULL",
                     (schedule_id, db.now()))
        db.audit(conn, g.user, "forecast.holds", f"schedule {schedule_id}", f"Holds updated from the new Forkcast plan: {n} seats")
        conn.commit()
        flash(f"Holds updated from the new forecast: {n} seat{'s' if n != 1 else ''} changed. Booked trucks did not move. Save or Discard."
              if n else "The new forecast does not change any open or held seat in this window. Booked trucks stay as they are.")
    except edits.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(url_for("schedule", schedule_id=schedule_id, month=request.form.get("month") or None))


@app.route("/prodtogo/schedule/<int:schedule_id>/stage", methods=["POST"])
@login_required("planner", "manager")
def stage_edit(schedule_id):
    """Try a change. Nothing is saved until the person clicks Save."""
    conn = get_db()
    sched = load_schedule(schedule_id)
    kind = request.form.get("kind", "swap")
    if kind not in ("swap", "insert", "place"):
        abort(400)
    switched = False
    if sched["status"] == "released":     # a change on the released plan opens the edit copy first
        try:
            schedule_id = planning.manual_draft(conn, g.user, sched)
        except planning.Blocked as exc:
            flash(str(exc), "error")
            return redirect(url_for("schedule", schedule_id=schedule_id))
        sched, switched = load_schedule(schedule_id), True
    a = parse_seat(request.form["from"]) if request.form.get("from") else None
    b = parse_seat(request.form.get("to", ""))
    world = scheduler.World(conn, db.params(sched), sched["scenario_group"])
    try:
        base_seats = scheduler.load_seats(conn, schedule_id)
        before, _ = edits.with_pending(conn, world, schedule_id, base_seats)
        text = edits.stage(conn, g.user, sched, world, base_seats, kind, a, b,
                           request.form.get("reason", ""), request.form.get("order_id", type=int))
        after, _ = edits.with_pending(conn, world, schedule_id, base_seats)
        notes = edits.impact(world, scheduler.load_overrides(conn, schedule_id), before, after)
        conn.commit()
        if notes:
            flash(f"Not saved yet: {text}. AI check: " + "; ".join(notes[:3]) + ". Save or Discard.", "warn")
        else:
            flash(f"Not saved yet: {text}. AI check: no new flags. Save or Discard.")
    except (edits.Blocked, ValueError) as exc:
        conn.rollback()
        flash(str(exc), "error")
    if switched:
        return redirect(url_for("schedule", schedule_id=schedule_id, month=request.form.get("month") or None,
                                seat=request.form.get("to") or None) + "#panel")
    return redirect(_back(url_for("schedule", schedule_id=schedule_id)))


@app.route("/prodtogo/schedule/<int:schedule_id>/save", methods=["POST"])
@login_required("planner", "manager")
def save_edits(schedule_id):
    conn = get_db()
    sched = load_schedule(schedule_id)
    world = scheduler.World(conn, db.params(sched), sched["scenario_group"])
    try:
        n = edits.save(conn, g.user, sched, world)
        conn.commit()
        flash(f"Saved {n} change{'s' if n != 1 else ''}. Each one is in the audit log.")
    except edits.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(_back(url_for("schedule", schedule_id=schedule_id)))


@app.route("/prodtogo/schedule/<int:schedule_id>/discard-changes", methods=["POST"])
@login_required("planner", "manager")
def discard_edits(schedule_id):
    conn = get_db()
    n = edits.discard(conn, g.user, load_schedule(schedule_id))
    conn.commit()
    flash(f"Threw away {n} unsaved change{'s' if n != 1 else ''}.")
    return redirect(_back(url_for("schedule", schedule_id=schedule_id)))


@app.route("/prodtogo/schedule/<int:schedule_id>/reset", methods=["POST"])
@login_required("planner", "manager")
def reset_schedule(schedule_id):
    conn = get_db()
    try:
        edits.reset_to_ai(conn, g.user, load_schedule(schedule_id))
        conn.commit()
        flash("Back to the AI's version. Your manual changes were removed.")
    except edits.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(_back(url_for("schedule", schedule_id=schedule_id)))


@app.route("/prodtogo/schedule/<int:schedule_id>/delete", methods=["POST"])
@login_required("planner", "manager")
def delete_schedule(schedule_id):
    conn = get_db()
    try:
        edits.delete_draft(conn, g.user, load_schedule(schedule_id))
        conn.commit()
        flash("Draft deleted. The released schedule is unchanged.")
        return redirect(url_for("prodtogo_home"))
    except edits.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
        return redirect(url_for("schedule", schedule_id=schedule_id))


@app.route("/prodtogo/schedule/<int:schedule_id>/seat-options")
@login_required()
def seat_options(schedule_id):
    """What could go in one seat, and what each choice does to the rest of the schedule."""
    conn = get_db()
    sched = load_schedule(schedule_id)
    key = parse_seat(request.args.get("seat", ""))
    world, seats, overrides, result, metrics, _, changed = planning.view(conn, sched, with_changed=True)
    if key not in result:
        abort(404)
    here, opts = edits.options_for_seat(world, seats, overrides, g.user, sched, key)
    return render_template("seat_options.html", sched=sched, world=world, key=key, here=here, opts=opts,
                           metrics=metrics, can_edit=edits.can_edit(g.user, sched), result=result,
                           pending=edits.pending(conn, schedule_id))


@app.route("/prodtogo/schedule/<int:schedule_id>/risk")
@login_required()
def risk(schedule_id):
    conn = get_db()
    sched = load_schedule(schedule_id)
    part_id = request.args.get("part", "")
    world0 = scheduler.World(conn)
    if part_id not in world0.parts:
        abort(404)
    world, m_now, hit, opts = planning.risk_options(conn, sched, part_id, g.user)
    ships = planning.upcoming_shipments(conn, part_id)
    asn, late_days, late = request.args.get("asn", ""), request.args.get("late", type=int), None
    if asn and late_days and late_days > 0 and any(sh["asn"] == asn for sh in ships):
        late = planning.late_shipment_plan(conn, sched, part_id, asn, late_days, g.user)
    return render_template("risk.html", sched=sched, world=world, part=world.parts[part_id], hit=hit, opts=opts,
                           m_now=m_now, can_edit=edits.can_edit(g.user, sched), ships=ships, asn=asn,
                           late_days=late_days, late=late)


@app.route("/prodtogo/schedule/<int:schedule_id>/risk/apply", methods=["POST"])
@login_required("planner", "manager")
def risk_apply(schedule_id):
    conn = get_db()
    sched = load_schedule(schedule_id)
    part_id = request.form.get("part", "")
    code = request.form.get("code")
    try:
        if code == "keep":
            if sched["status"] == "released":
                schedule_id = planning.manual_draft(conn, g.user, sched)
                sched = load_schedule(schedule_id)
            n = planning.keep_risk(conn, g.user, sched, part_id, request.form.get("reason", ""))
            flash(f"Kept {n} truck{'s' if n != 1 else ''} in place. They show a note instead of yellow, and the call is in the audit log.")
            conn.commit()
            return redirect(url_for("schedule", schedule_id=schedule_id, month=request.form.get("month") or None))
        if code == "late":
            asn, days = request.form.get("asn", ""), request.form.get("late", type=int) or 0
            if sched["status"] == "released":
                schedule_id = planning.manual_draft(conn, g.user, sched)
                sched = load_schedule(schedule_id)
            plan = planning.late_shipment_plan(conn, sched, part_id, asn, days, g.user)
            if not plan["moves"]:
                raise edits.Blocked("No truck needs to move for that delay.")
            n = planning.stage_moves(conn, g.user, sched, plan["moves"], request.form.get("reason", ""))
            ship = conn.execute("SELECT * FROM shipments WHERE asn = ?", (asn,)).fetchone()
            new_day = clock.nice((scheduler.d(ship["arrival_date"]) + scheduler.timedelta(days=days)).isoformat())
            msg = (f"Not saved yet: {n} truck{'s' if n != 1 else ''} pushed back past the late shipment "
                   f"({asn}, now {new_day}). Trucks that don't need the part moved up into their seats.")
            if plan["stuck"]:
                msg += f" {len(plan['stuck'])} could not move (frozen or no safe seat), see the list."
            flash(msg + " Save or Discard.", "warn" if plan["stuck"] else "message")
        elif code == "buffer":
            if sched["status"] == "released":
                schedule_id = planning.manual_draft(conn, g.user, sched)
                sched = load_schedule(schedule_id)
            _, _, _, opts = planning.risk_options(conn, sched, part_id, g.user)
            moves = next(o["moves"] for o in opts if o["code"] == "buffer")
            if not moves:
                raise edits.Blocked("No safe swap was found for these trucks.")
            n = planning.stage_moves(conn, g.user, sched, moves, request.form.get("reason", ""))
            flash(f"{n} swaps are ready to review. Nothing is saved until you click Save.")
        elif code == "expedite":
            world, _, hit, opts = planning.risk_options(conn, sched, part_id, g.user)
            o = next(o for o in opts if o["code"] == "expedite")
            sup = world.suppliers[world.parts[part_id]["supplier_id"]]["name"]
            db.integration_event(conn, "SAP MM (released API)", "out",
                                 f"Draft expedite request: {o['qty']} x {part_id} from {sup} by {o['by']} (waiting for a buyer)")
            db.audit(conn, g.user, "risk.expedite_draft", part_id, f"{o['qty']} units by {o['by']} for safety margin")
            flash(f"Expedite request drafted for a buyer: {o['qty']} units by {clock.nice(o['by'])}.")
        elif code == "test":
            group, ids = planning.create_scenarios(conn, g.user, {"part_id": part_id, "delay_days": 3})
            conn.commit()
            return redirect(url_for("compare", group=group))
        else:
            abort(400)
        conn.commit()
    except edits.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(url_for("schedule", schedule_id=schedule_id))


@app.route("/prodtogo/orders")
@login_required()
def orders_to_plan():
    """Orders that still need a seat, plus what Forkcast expects that dealers have not ordered yet."""
    conn = get_db()
    sid = request.args.get("schedule", type=int)
    sched = planning.get(conn, sid) if sid else integrations.current_released(conn)
    world, seats, overrides, result, metrics, unscheduled = planning.view(conn, sched)
    seated = {s["order_id"] for s in seats.values() if s and s.get("order_id")}
    last = world.days[-1]
    later = [o for o in world.orders.values() if o["order_id"] not in seated and o["due_date"] > last]
    later.sort(key=lambda o: o["due_date"])
    unscheduled = sorted(unscheduled, key=lambda o: o["due_date"])
    weeks = []
    start = clock.date.fromisoformat(scheduler.week_start(world.days[0]))
    for i in range(forkcast_mod.LAST):
        wk = (start + clock.timedelta(days=7 * i)).isoformat()
        end = (start + clock.timedelta(days=7 * i + 6)).isoformat()
        plan = forkcast_mod.planned_by_model(conn, wk)
        booked = {r["model_code"]: r["n"] for r in conn.execute(
            "SELECT model_code, COUNT(*) n FROM orders WHERE status = 'open' AND due_date BETWEEN ? AND ? GROUP BY 1",
            (wk, end))}
        quotes = conn.execute("SELECT q.*, d.name dealer FROM quotes q JOIN dealers d USING (dealer_id) "
                              "WHERE week_start = ? ORDER BY quote_no", (wk,)).fetchall()
        rows = [{"model": m, "plan": plan.get(m, 0), "booked": booked.get(m, 0),
                 "expected": max(0, plan.get(m, 0) - booked.get(m, 0))} for m in world.models]
        weeks.append({"week": wk, "w": forkcast_mod.week_of(wk), "rows": rows, "quotes": quotes,
                      "expected": sum(r["expected"] for r in rows), "booked": sum(r["booked"] for r in rows),
                      "in_plan": wk <= scheduler.week_start(last)})
    sources = {r["model_code"]: r["source"] for r in conn.execute(
        "SELECT model_code, source FROM pir WHERE week = ? AND decided_by IS NOT NULL", (forkcast_mod.FIRST,))}
    return render_template("orders.html", sched=sched, world=world, unscheduled=unscheduled, later=later,
                           weeks=weeks, last=last, versions=version_list(conn), sources=sources,
                           can_edit=edits.can_edit(g.user, sched))


@app.route("/prodtogo/schedule/<int:schedule_id>/place/<int:order_id>")
@login_required("planner", "manager")
def place_order(schedule_id, order_id):
    """Best seats for an order that has no seat yet."""
    conn = get_db()
    sched = load_schedule(schedule_id)
    world, seats, overrides, result, metrics, _ = planning.view(conn, sched)
    order = world.orders.get(order_id)
    if order is None:
        abort(404)
    line_id = world.models[order["model_code"]]["line_id"]
    cands = []
    for k in scheduler.seat_keys(world):
        if k[0] != line_id or (clock.is_frozen(k[1]) and g.user["role"] != "manager"):
            continue
        s = seats.get(k)
        if s and s.get("order_id"):
            continue
        cands.append(k)
    cands.sort(key=lambda k: abs((scheduler.d(k[1]) - scheduler.d(order["due_date"])).days))
    out = []
    for k in cands[:10]:
        new, _, _ = edits.apply(world, seats, "place", None, k, order_id)
        res, m, _ = scheduler.evaluate(world, new, overrides)
        out.append({"key": k, "info": res[k], "was": result[k], "late": m.get("late", 0) - metrics.get("late", 0),
                    "flags": m.get("rule_flags", 0) - metrics.get("rule_flags", 0)})
    out.sort(key=lambda r: (r["info"]["status"] == "red", r["late"], r["flags"], r["key"][1]))
    return render_template("place.html", sched=sched, world=world, order=order, options=out,
                           can_edit=edits.can_edit(g.user, sched))


@app.route("/prodtogo/schedule/<int:schedule_id>/resolve", methods=["POST"])
@login_required("planner", "manager")
def resolve(schedule_id):
    conn = get_db()
    sched = load_schedule(schedule_id)
    try:
        n = planning.resolve_shortages(conn, g.user, sched, request.form.get("reason", ""))
        conn.commit()
        flash(f"Applied {n} AI swap suggestions. Each swap is in the audit log.")
    except planning.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(url_for("schedule", schedule_id=schedule_id))


@app.route("/prodtogo/schedule/<int:schedule_id>/trace")
@login_required()
def trace(schedule_id):
    conn = get_db()
    sched = load_schedule(schedule_id)
    world, seats, overrides, result, metrics, _ = planning.view(conn, sched)
    part_id = request.args.get("part")
    if not part_id:
        short = [p["part_id"] for i in result.values() for p in i["parts"] if p["status"] == "short"]
        part_id = short[0] if short else (db.params(sched).get("shortage") or {}).get("part_id", "P-B48")
    if part_id not in world.parts:
        abort(404)
    graph, hit, red = kg.shortage_trace(world, result, part_id)
    _, m_now, options = planning.recovery_options(conn, sched, part_id) if red else (None, metrics, [])
    return render_template("trace.html", sched=sched, world=world, part=world.parts[part_id], graph=graph, hit=hit,
                           red=red, options=options, m_now=m_now,
                           can_edit=sched["status"] in planning.EDITABLE.get(g.user["role"], ()))


@app.route("/prodtogo/schedule/<int:schedule_id>/hold-open", methods=["POST"])
@login_required("planner", "manager")
def hold_open(schedule_id):
    return _action(schedule_id, planning.hold_open, "Short trucks moved to open seats after the parts land.",
                   request.form.get("reason", ""))


@app.route("/prodtogo/schedule/<int:schedule_id>/expedite", methods=["POST"])
@login_required("planner", "manager")
def expedite(schedule_id):
    return _action(schedule_id, planning.request_expedite, "Expedite request drafted for a buyer to confirm in SAP.",
                   request.form.get("part", ""))


@app.route("/prodtogo/schedule/<int:schedule_id>/override", methods=["POST"])
@login_required("manager")
def override_rule(schedule_id):
    return _action(schedule_id, planning.override, "Override saved with your reason.",
                   request.form.get("order_id", type=int), request.form.get("rule_code", ""),
                   request.form.get("reason", ""))


@app.route("/prodtogo/schedule/<int:schedule_id>/override-all", methods=["POST"])
@login_required("manager")
def override_all(schedule_id):
    return _action(schedule_id, planning.override_all, "Every open rule flag now has your reason on record.",
                   request.form.get("reason", ""))


@app.route("/prodtogo/schedule/<int:schedule_id>/submit", methods=["POST"])
@login_required("planner", "manager")
def submit(schedule_id):
    return _action(schedule_id, planning.submit, "Submitted for sign off. A plant operations manager will review it.")


@app.route("/prodtogo/schedule/<int:schedule_id>/send-back", methods=["POST"])
@login_required("manager")
def send_back(schedule_id):
    return _action(schedule_id, planning.send_back, "Sent back to the planner.", request.form.get("note", "").strip()
                   or "Sent back for changes.")


@app.route("/prodtogo/schedule/<int:schedule_id>/signoff", methods=["POST"])
@login_required("manager")
def signoff(schedule_id):
    return _action(schedule_id, planning.signoff, "Signed off. You can release it to the line.")


@app.route("/prodtogo/schedule/<int:schedule_id>/release", methods=["POST"])
@login_required("manager")
def release(schedule_id):
    conn = get_db()
    sched = load_schedule(schedule_id)
    try:
        n_po, n_msg = planning.release(conn, g.user, sched)
        conn.commit()
        flash(f"Released. {n_po} planned orders sent to SAP and {n_msg} trucks sent to the line screens (simulated).")
    except planning.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(url_for("schedule", schedule_id=schedule_id))


@app.route("/prodtogo/schedule/<int:schedule_id>/ask", methods=["POST"])
@login_required("planner", "manager")
def ask(schedule_id):
    conn = get_db()
    sched = load_schedule(schedule_id)
    text = request.form.get("text", "").strip()
    if not text:
        flash("Type a change request first.", "error")
        return redirect(url_for("schedule", schedule_id=schedule_id))
    try:
        cr_id, _, _, _ = planning.preview_change(conn, g.user, sched, text)
        conn.commit()
    except planning.Blocked as exc:
        conn.rollback()
        return blocked(exc, url_for("schedule", schedule_id=schedule_id))
    return redirect(url_for("schedule", schedule_id=schedule_id, cr=cr_id))


@app.route("/prodtogo/change/<int:cr_id>/apply", methods=["POST"])
@login_required("planner", "manager")
def apply_change(cr_id):
    conn = get_db()
    try:
        sched = planning.apply_change(conn, g.user, cr_id)
        conn.commit()
        flash("Change accepted. Rules and parts were checked again.")
        return redirect(url_for("schedule", schedule_id=sched["schedule_id"]))
    except planning.Blocked as exc:
        conn.rollback()
        return blocked(exc, url_for("schedules"))


@app.route("/prodtogo/scenarios", methods=["GET", "POST"])
@login_required()
def scenarios():
    conn = get_db()
    if request.method == "POST":
        if g.user["role"] not in ("planner", "manager"):
            abort(403)
        shortage = None
        if request.form.get("shortage_part"):
            shortage = {"part_id": request.form["shortage_part"], "delay_days": request.form.get("delay_days", type=int) or 0}
        rush = None
        if request.form.get("rush_model"):
            rush = {"model_code": request.form["rush_model"], "dealer_id": request.form.get("rush_dealer", type=int) or 1,
                    "due_date": request.form.get("rush_due") or clock.freeze_end().isoformat(),
                    "paint": request.form.get("rush_paint") or "STD", "cold_storage": bool(request.form.get("rush_cs"))}
        try:
            group, _ = planning.create_scenarios(conn, g.user, shortage, rush)
            conn.commit()
        except planning.Blocked as exc:
            conn.rollback()
            return blocked(exc, url_for("scenarios"))
        return redirect(url_for("compare", group=group))
    world = scheduler.World(conn)
    groups = conn.execute("SELECT scenario_group, MIN(created_at) t, COUNT(*) n FROM schedules WHERE scenario_group "
                          "IS NOT NULL GROUP BY 1 ORDER BY t DESC LIMIT 8").fetchall()
    return render_template("scenarios.html", world=world, groups=groups)


@app.route("/prodtogo/compare/<group>")
@login_required()
def compare(group):
    conn = get_db()
    rows = conn.execute("SELECT * FROM schedules WHERE scenario_group = ? ORDER BY schedule_id", (group,)).fetchall()
    if not rows:
        abort(404)
    cards = []
    for s in rows:
        m = planning.view(conn, s)[4]
        cards.append({"sched": s, "m": m})
    base = integrations.current_released(conn)
    base_m = None
    if base:   # judge today's plan under the same what-ifs, so the comparison is fair
        world = scheduler.World(conn, db.params(rows[0]))
        base_m = scheduler.evaluate(world, scheduler.load_seats(conn, base["schedule_id"]),
                                    scheduler.load_overrides(conn, base["schedule_id"]))[1]
    rec = next((c for c in cards if c["sched"]["recommended"]), cards[0])
    return render_template("compare.html", cards=cards, base_m=base_m, rec=rec, group=group,
                           describe=planning.describe_params(db.params(rows[0])))


@app.route("/prodtogo/orders/<int:order_id>")
@login_required()
def order(order_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        abort(404)
    sched_id = request.args.get("schedule", type=int)
    sched = planning.get(conn, sched_id) if sched_id else integrations.current_released(conn)
    world, seats, overrides, result, _, _ = planning.view(conn, sched)
    o = world.orders.get(order_id) or dict(row)
    info = next((i for i in result.values() if i["order"] and i["order"]["order_id"] == order_id), None)
    graph = kg.order_graph(world, o, info)
    explain = scheduler.explain(world, info, seats) if info else []
    locked = info is not None and info["frozen"]
    return render_template("order.html", o=o, world=world, info=info, graph=graph, explain=explain, sched=sched,
                           locked=locked, dealer=world.dealers[o["dealer_id"]])


@app.route("/prodtogo/orders/<int:order_id>/spec", methods=["POST"])
@login_required("planner", "manager")
def spec_change(order_id):
    conn = get_db()
    try:
        planning.spec_change(conn, g.user, order_id, request.form.get("paint", "STD"), bool(request.form.get("cold_storage")))
        conn.commit()
        flash("Dealer change saved. The next draft schedule re-checks parts and rules for this truck.")
    except planning.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(url_for("order", order_id=order_id))


@app.route("/prodtogo/graph")
@login_required()
def graph():
    conn = get_db()
    world = scheduler.World(conn)
    model_code = request.args.get("model", "4260")
    if model_code not in world.models:
        abort(404)
    count = sum(1 for o in world.orders.values() if o["model_code"] == model_code)
    return render_template("graph.html", world=world, model_code=model_code,
                           graph=kg.model_graph(world, model_code, count))


# ---------------------------------------------------------------- MES line screen (simulated AS-400)

@app.route("/mes")
@login_required()
def mes():
    conn = get_db()
    line_id = request.args.get("line", "L2")
    day = request.args.get("day") or clock.today().isoformat()
    rows = conn.execute("SELECT m.*, o.order_no, o.model_code, o.paint, o.cold_storage FROM mes_messages m "
                        "JOIN orders o USING (order_id) WHERE m.line_id = ? AND m.build_date = ? ORDER BY slot",
                        (line_id, day)).fetchall()
    days = [r[0] for r in conn.execute("SELECT DISTINCT build_date FROM mes_messages ORDER BY 1")]
    world = scheduler.World(conn)
    warnings = {}
    for r in rows:
        o = world.orders.get(r["order_id"])
        if o:
            warnings[r["msg_id"]] = [i for i in world.matching_issues(o, None) if not i["prev_model"]]
    return render_template("mes.html", rows=rows, line_id=line_id, day=day, days=days, world=world, warnings=warnings)


@app.route("/mes/<int:msg_id>/yes-go", methods=["POST"])
@login_required("line_lead", "manager")
def yes_go(msg_id):
    conn = get_db()
    try:
        planning.confirm_yes_go(conn, g.user, msg_id)
        conn.commit()
        flash("Yes Go confirmed. The truck is cleared to start.")
    except planning.Blocked as exc:
        conn.rollback()
        flash(str(exc), "error")
    return redirect(request.form.get("back") or url_for("mes"))


# ---------------------------------------------------------------- Forkcast (Armeet's use case, same trucks)

FORKCAST_ROLES = ("demand_planner", "planner", "manager", "line_lead", "viewer")


@app.route("/forkcast")
@login_required(*FORKCAST_ROLES)
def forkcast():
    fc = forkcast_mod.Forecast(get_db())
    trucks = fc.trucks()
    lines = [(lid, name, [t for t in trucks if t["model"]["line_id"] == lid])
             for lid, name in get_db().execute("SELECT line_id, name FROM lines ORDER BY line_id")]
    plan_total = sum(fc.plan_qty(m, w) for m in forkcast_mod.TRUCKS for w in fc.window())
    return render_template("forkcast/home.html", lines=lines, open=fc.open_decisions(), trucks=trucks,
                           acc=fc.overall_accuracy(), plan_total=plan_total,
                           chart=forkcast_mod.chart_svg(fc.total_series(), width=920, height=280),
                           first=forkcast_mod.label(forkcast_mod.FIRST), last=forkcast_mod.end_label())


@app.route("/forkcast/truck/<code>")
@login_required(*FORKCAST_ROLES)
def forkcast_truck(code):
    fc = forkcast_mod.Forecast(get_db())
    if code not in fc.models or code not in forkcast_mod.TRUCKS:
        abort(404)
    whole = fc.truck(code)
    month_key = request.args.get("month")
    if not forkcast_mod.month(month_key or ""):
        # open the first month that still needs a decision, else the first month
        month_key = (whole["open_months"] or whole["months"])[0]["key"]
    t = fc.truck(code, month_key)
    biggest = max([abs(v) for _, v, _ in t["factors"]] + [1])
    trucks = [m for m in fc.models if m in forkcast_mod.TRUCKS]
    log = get_db().execute("SELECT * FROM audit WHERE action = 'forkcast.decide' AND target = ? ORDER BY audit_id DESC LIMIT 5",
                           (code,)).fetchall()
    payload = fc.payload(code, "forkcast", t["month"]["weeks"])
    return render_template("forkcast/truck.html", t=t, log=log, payload=payload, biggest=biggest,
                           chart=forkcast_mod.chart_svg(fc.series(code), highlight=t["month"]["weeks"]),
                           trucks=trucks, first=forkcast_mod.label(forkcast_mod.FIRST),
                           last=forkcast_mod.end_label())


@app.route("/forkcast/signals")
@login_required(*FORKCAST_ROLES)
def forkcast_signals():
    conn = get_db()
    fc = forkcast_mod.Forecast(conn)
    quotes = conn.execute("SELECT q.*, d.name dealer, d.region FROM quotes q JOIN dealers d USING (dealer_id) "
                          "ORDER BY week_start, quote_no").fetchall()
    return render_template("forkcast/signals.html", quotes=quotes, parts=forkcast_mod.parts_coverage(conn, fc),
                           week_of=forkcast_mod.week_of)


@app.route("/forkcast/log")
@login_required(*FORKCAST_ROLES)
def forkcast_log():
    rows = get_db().execute("SELECT * FROM audit WHERE action LIKE 'forkcast.%' OR action = 'prodtogo.demand_refresh' "
                            "ORDER BY audit_id DESC LIMIT 50").fetchall()
    events = get_db().execute("SELECT * FROM integration_events WHERE summary LIKE 'POST API_PLND%' "
                              "ORDER BY event_id DESC LIMIT 20").fetchall()
    return render_template("forkcast/log.html", rows=rows, events=events)


@app.route("/forkcast/truck/<code>/decide", methods=["POST"])
@login_required("demand_planner")
def forkcast_decide(code):
    conn = get_db()
    choice = request.form.get("choice", "")
    month_key = request.form.get("month") or None
    try:
        before, after = forkcast_mod.decide(conn, g.user, code, choice, month_key)
    except ValueError:
        abort(400)
    conn.commit()
    what = "Forkcast" if choice == "forkcast" else "the SAP forecast"
    mo = forkcast_mod.month(month_key) if month_key else None
    period = f"in {mo['label']}" if mo else f"from {forkcast_mod.label(forkcast_mod.FIRST)} to {forkcast_mod.end_label()}"
    flash(f"{code} now plans {after} trucks {period}, using {what}. ProdTogo has the new numbers.")
    return redirect(url_for("forkcast_truck", code=code, month=month_key) if month_key else url_for("forkcast_truck", code=code))


@app.route("/forkcast/reset", methods=["POST"])
@login_required("demand_planner")
def forkcast_reset():
    conn = get_db()
    forkcast_mod.reset(conn, g.user)
    conn.commit()
    flash("Plan reset to the SAP forecast (demo only).")
    return redirect(url_for("forkcast"))


@app.route("/instant-quote")
@login_required()
def instant_quote():
    conn = get_db()
    models = conn.execute("SELECT * FROM models ORDER BY line_id, model_code").fetchall()
    model_code = request.args.get("model")
    window = integrations.build_window(conn, model_code) if model_code else None
    return render_template("quote.html", models=models, window=window, model_code=model_code)


@app.route("/quote")
def customer_quote():
    """Instant Quote, customer side. Public page on a dealer website: no sign in, outside Work Zone."""
    return app.send_static_file("quote/index.html")


@app.route("/api/v1/build-window")
def api_build_window():
    """Public, read only. Returns a range and nothing about orders or dealers."""
    window = integrations.build_window(get_db(), request.args.get("model", ""))
    if window is None:
        return jsonify({"error": "unknown model"}), 404
    return jsonify(window)


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "today": clock.today().isoformat()})


if __name__ == "__main__":
    if not os.path.exists(db.path()):
        import build_db
        build_db.build()
        print("Built a fresh database with synthetic data.")
    app.run(debug=False, port=int(os.environ.get("PORT", 5000)))
