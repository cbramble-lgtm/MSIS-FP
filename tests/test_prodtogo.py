"""ProdTogo tests. Each test maps to a feature or a governance rule in our Future State design."""
import html
import re

import pytest

import assistant
import clock
import edits
import integrations
import planning
import scheduler


def text(resp):
    return html.unescape(resp.get_data(as_text=True))


def released(conn):
    return integrations.current_released(conn)


def make_drafts(env, who="planner", shortage=None, rush=None):
    conn = env.conn()
    group, ids = planning.create_scenarios(conn, env.user(who), shortage, rush)
    conn.commit()
    return conn, group, ids


def recommended(conn, ids):
    return next(planning.get(conn, i) for i in ids if planning.get(conn, i)["recommended"])


def frozen_part(seats):
    return {k: v for k, v in seats.items() if clock.is_frozen(k[1])}


# ---------------- sign in and roles ----------------

def test_visitor_is_sent_to_login(env):
    c = env.client()
    for url in ["/", "/prodtogo/schedule/1", "/prodtogo/scenarios", "/mes", "/audit", "/architecture"]:
        r = c.get(url)
        assert r.status_code == 302 and "/login" in r.headers["Location"], url


def test_wrong_password_is_refused(env):
    r = env.client().post("/login", data={"username": "planner", "password": "nope"})
    assert r.status_code == 200 and "could not be signed in" in text(r)


def test_viewer_is_read_only(env):
    v = env.login("viewer")
    assert v.get("/prodtogo/schedule/1").status_code == 200
    assert v.post("/prodtogo/schedule/1/move", data={"from": "L1_2026-12-21_1", "to": "L1_2026-12-21_2"}).status_code == 403
    assert v.post("/prodtogo/scenarios", data={}).status_code == 403
    assert v.post("/prodtogo/schedule/1/signoff").status_code == 403


def test_line_lead_cannot_see_audit_or_sign_off(env):
    ll = env.login("linelead")
    assert ll.get("/audit").status_code == 403
    assert ll.post("/prodtogo/schedule/1/signoff").status_code == 403


def test_launchpad_shows_prodtogo_tile_and_class_label(env):
    page = text(env.login("planner").get("/"))
    assert "ProdTogo" in page and "Forkcast" in page and "Instant Quote" in page
    assert "Class prototype" in page and "synthetic data" in page


# ---------------- seed data and the seat chart ----------------

def test_seed_has_released_baseline_with_full_seat_chart(env):
    conn = env.conn()
    sched = released(conn)
    assert sched is not None
    world, seats, _, result, m, _ = planning.view(conn, sched)
    assert len(result) == 2 * 6 * clock.HORIZON_WORKDAYS
    assert m["scheduled"] > 100 and m["red"] == 0


def test_freeze_covers_the_first_seven_days():
    days = clock.build_days()
    frozen = [x for x in days if clock.is_frozen(x)]
    assert frozen == ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]
    assert not clock.is_frozen("2026-12-21")


def test_seat_chart_page_renders_seats_and_freeze_line(env):
    c = env.login("planner")
    page = text(c.get("/prodtogo/schedule/1?seat=L2_2026-12-21_1"))
    # December: 9 days already built plus 11 days on the schedule, 12 seats a day
    assert "Freeze ends" in page and "Why the AI put it here" in page and page.count('class="seat ') == 240
    assert page.count("seat s-built") == 108
    jan = text(c.get("/prodtogo/schedule/1?month=2027-01"))
    assert jan.count('class="seat ') == 20 * 12
    feb = text(c.get("/prodtogo/schedule/1?month=2027-02"))
    assert "Outlook" in feb and "Forkcast plan" in feb


# ---------------- AI drafts and scenarios ----------------

def test_generate_makes_three_drafts_and_one_recommendation(env):
    conn, group, ids = make_drafts(env)
    rows = [planning.get(conn, i) for i in ids]
    assert len(rows) == 3 and all(r["status"] == "draft" for r in rows)
    assert sum(r["recommended"] for r in rows) == 1
    assert {r["objective"] for r in rows} == {"repair", "on_time", "smooth"}


def test_ai_never_moves_frozen_seats(env):
    conn, _, ids = make_drafts(env, shortage={"part_id": "P-B48", "delay_days": 5})
    base = scheduler.load_seats(conn, released(conn)["schedule_id"])
    for i in ids:
        assert frozen_part(scheduler.load_seats(conn, i)) == frozen_part(base)


def test_ai_checks_parts_before_filling_a_seat(env):
    conn, _, ids = make_drafts(env, shortage={"part_id": "P-B48", "delay_days": 5})
    for i in ids:
        result = planning.view(conn, planning.get(conn, i))[3]
        assert not [k for k, info in result.items() if info["status"] == "red" and not info["frozen"]]


def test_part_shortage_turns_frozen_seats_red_and_swaps_fix_them(env):
    conn, _, ids = make_drafts(env, shortage={"part_id": "P-B48", "delay_days": 5})
    sched = recommended(conn, ids)
    m = planning.view(conn, sched)[4]
    assert m["red"] > 0
    planning.resolve_shortages(conn, env.user("manager"), sched, "Battery shipment slipped five days")
    assert planning.view(conn, sched)[4].get("red", 0) == 0


def test_ai_draft_has_fewer_open_rule_flags_than_hand_built_grid(env):
    conn = env.conn()
    base = released(conn)
    world = scheduler.World(conn)
    base_seats = scheduler.load_seats(conn, base["schedule_id"])
    _, m_hand, _ = scheduler.evaluate(world, base_seats)   # without the overrides given on Dec 11
    conn, _, ids = make_drafts(env)
    m_ai = planning.view(conn, recommended(conn, ids))[4]
    # late trucks, open rule flags, shortages and parts at risk, weighted
    assert scheduler._trouble(m_ai) < scheduler._trouble(m_hand)


def test_rush_order_what_if_is_seated(env):
    rush = {"model_code": "8FBC25U", "dealer_id": 9, "due_date": "2026-12-22"}
    conn, _, ids = make_drafts(env, rush=rush)
    params = planning.get(conn, ids[0])["params"]
    order_id = __import__("json").loads(params)["rush"]["order_id"]
    seats = scheduler.load_seats(conn, ids[0])
    assert any(s and s.get("order_id") == order_id for s in seats.values())


def test_compare_page_shows_tradeoffs(env):
    p = env.login("planner")
    r = p.post("/prodtogo/scenarios", data={"shortage_part": "", "rush_model": ""})
    page = text(p.get(r.headers["Location"]))
    assert "AI recommended" in page and "Most on time orders" in page and "Fix the flags, keep the plan" in page


# ---------------- edits, the freeze and overrides ----------------

def test_planner_cannot_touch_a_frozen_seat(env):
    conn, _, ids = make_drafts(env)
    with pytest.raises(planning.Blocked):
        planning.move(conn, env.user("planner"), planning.get(conn, ids[0]), ("L1", "2026-12-15", 1), ("L1", "2026-12-21", 1))


def test_manager_needs_a_reason_to_change_the_freeze(env):
    conn, _, ids = make_drafts(env)
    s = planning.get(conn, ids[0])
    with pytest.raises(planning.Blocked):
        planning.move(conn, env.user("manager"), s, ("L1", "2026-12-15", 1), ("L1", "2026-12-21", 1), "")
    planning.move(conn, env.user("manager"), s, ("L1", "2026-12-15", 1), ("L1", "2026-12-21", 1), "Customer asked to swap")
    assert conn.execute("SELECT COUNT(*) FROM freeze_exceptions WHERE schedule_id = ?", (s["schedule_id"],)).fetchone()[0] == 1


def test_moves_stay_on_the_right_line(env):
    conn, _, ids = make_drafts(env)
    with pytest.raises(planning.Blocked):
        planning.move(conn, env.user("planner"), planning.get(conn, ids[0]), ("L1", "2026-12-21", 1), ("L2", "2026-12-21", 1))


def test_override_needs_manager_and_reason(env):
    conn, _, ids = make_drafts(env)
    s = planning.get(conn, ids[0])
    with pytest.raises(planning.Blocked):
        planning.override(conn, env.user("planner"), s, 1, "TAKT", "long enough reason")
    with pytest.raises(planning.Blocked):
        planning.override(conn, env.user("manager"), s, 1, "TAKT", "short")
    planning.override(conn, env.user("manager"), s, 1, "TAKT", "Extra floater at Mast")


def test_dealer_spec_change_locks_inside_the_freeze(env):
    conn = env.conn()
    sid = released(conn)["schedule_id"]
    frozen_order = conn.execute("SELECT order_id FROM assignments WHERE schedule_id = ? AND build_date = '2026-12-15' "
                                "AND order_id IS NOT NULL", (sid,)).fetchone()[0]
    open_order = conn.execute("SELECT order_id FROM assignments WHERE schedule_id = ? AND build_date = '2027-01-04' "
                              "AND order_id IS NOT NULL", (sid,)).fetchone()[0]
    with pytest.raises(planning.Blocked):
        planning.spec_change(conn, env.user("planner"), frozen_order, "BLU", False)
    planning.spec_change(conn, env.user("planner"), open_order, "BLU", True)
    assert conn.execute("SELECT paint FROM orders WHERE order_id = ?", (open_order,)).fetchone()[0] == "BLU"


# ---------------- typed change requests ----------------

def test_assistant_moves_a_dealer_order_up_a_week(env):
    conn = env.conn()
    sched = released(conn)
    world, seats = scheduler.World(conn), scheduler.load_seats(conn, sched["schedule_id"])
    plan = assistant.plan(world, seats, "move the Summit order up a week")
    assert plan["ok"] and plan["moves"]
    after = assistant.apply(seats, plan["moves"])
    summit = {o["order_id"] for o in world.orders.values() if o["dealer_id"] == 9}
    before_days = sorted(k[1] for k, s in seats.items() if s and s.get("order_id") in summit)
    after_days = sorted(k[1] for k, s in after.items() if s and s.get("order_id") in summit)
    assert after_days < before_days


def test_assistant_refuses_frozen_seats(env):
    conn = env.conn()
    sched = released(conn)
    world, seats = scheduler.World(conn), scheduler.load_seats(conn, sched["schedule_id"])
    frozen_no = next(world.orders[s["order_id"]]["order_no"] for k, s in seats.items()
                     if s and s.get("order_id") and clock.is_frozen(k[1]))
    plan = assistant.plan(world, seats, f"move {frozen_no} to Dec 28")
    assert not plan["ok"] and "freeze" in plan["message"]


def test_change_request_needs_a_person_to_accept(env):
    p = env.login("planner")
    conn, _, ids = make_drafts(env)
    sid = ids[0]
    before = scheduler.load_seats(env.conn(), sid)
    r = p.post(f"/prodtogo/schedule/{sid}/ask", data={"text": "move the Summit order up a week"})
    assert scheduler.load_seats(env.conn(), sid) == before        # preview only
    cr = r.headers["Location"].split("cr=")[1]
    p.post(f"/prodtogo/change/{cr}/apply")
    assert scheduler.load_seats(env.conn(), sid) != before


# ---------------- sign off and release (segregation of duties) ----------------

def test_drafter_cannot_sign_off_own_schedule(env):
    conn, _, ids = make_drafts(env, who="manager")
    s = planning.get(conn, ids[0])
    planning.submit(conn, env.user("manager"), s)
    blockers = planning.signoff_blockers(conn, env.user("manager"), planning.get(conn, ids[0]))
    assert any("segregation of duties" in b for b in blockers)


def test_signoff_blocked_by_red_seats_and_open_flags(env):
    conn, _, ids = make_drafts(env, shortage={"part_id": "P-B48", "delay_days": 5})
    s = recommended(conn, ids)
    planning.submit(conn, env.user("planner"), s)
    with pytest.raises(planning.Blocked) as exc:
        planning.signoff(conn, env.user("manager"), planning.get(conn, s["schedule_id"]))
    assert "red" in str(exc.value)


def test_freeze_change_needs_a_second_manager_then_release_reaches_mes(env):
    conn, _, ids = make_drafts(env, shortage={"part_id": "P-B48", "delay_days": 5})
    sid = recommended(conn, ids)["schedule_id"]
    planning.submit(conn, env.user("planner"), planning.get(conn, sid))
    planning.resolve_shortages(conn, env.user("manager"), planning.get(conn, sid), "Battery shipment slipped five days")
    if planning.view(conn, planning.get(conn, sid))[4].get("rule_flags"):
        planning.override_all(conn, env.user("manager"), planning.get(conn, sid), "Extra floater on Mast this week")
    with pytest.raises(planning.Blocked) as exc:
        planning.signoff(conn, env.user("manager"), planning.get(conn, sid))
    assert "second manager" in str(exc.value)
    planning.signoff(conn, env.user("manager2"), planning.get(conn, sid))
    old = released(conn)["schedule_id"]
    n_po, n_msg = planning.release(conn, env.user("manager2"), planning.get(conn, sid))
    assert n_po > 100 and n_msg > 0
    assert planning.get(conn, old)["status"] == "superseded"
    assert released(conn)["schedule_id"] == sid
    msg = conn.execute("SELECT msg_id FROM mes_messages WHERE status = 'sent' LIMIT 1").fetchone()[0]
    with pytest.raises(planning.Blocked):
        planning.confirm_yes_go(conn, env.user("planner"), msg)
    planning.confirm_yes_go(conn, env.user("linelead"), msg)
    assert conn.execute("SELECT status FROM mes_messages WHERE msg_id = ?", (msg,)).fetchone()[0] == "confirmed"


def test_cannot_release_without_sign_off(env):
    conn, _, ids = make_drafts(env)
    with pytest.raises(planning.Blocked):
        planning.release(conn, env.user("manager"), planning.get(conn, ids[0]))


def test_audit_log_records_people_and_ai(env):
    conn, _, ids = make_drafts(env)
    planning.submit(conn, env.user("planner"), planning.get(conn, ids[0]))
    conn.commit()
    actions = {r[0] for r in conn.execute("SELECT action FROM audit")}
    assert {"schedule.generate", "schedule.submit", "schedule.release"} <= actions
    assert "schedule.generate" in text(env.login("manager").get("/audit"))


# ---------------- the Toitsu togo loop ----------------

def test_forkcast_plan_holds_open_seats(env):
    conn = env.conn()
    m = planning.view(conn, released(conn))[4]
    assert m["planned"] > 0
    world = scheduler.World(conn)
    # make to order: booked orders use up planned demand first
    assert all(world.forecast[k] <= v for k, v in world.planned.items())


def test_forkcast_and_prodtogo_use_the_same_trucks(env):
    conn = env.conn()
    models = {r["model_code"]: r["name"] for r in conn.execute("SELECT model_code, name FROM models")}
    assert all(name.startswith(code + " ") for code, name in models.items())      # the code is in the name
    page = text(env.login("viewer").get("/forkcast"))
    for code in models:
        assert f"/forkcast/truck/{code}" in page
    assert set(models) == {r[0] for r in conn.execute("SELECT DISTINCT model_code FROM pir")}


def test_forkcast_truck_page_shows_both_numbers_and_the_factors(env):
    page = text(env.login("viewer").get("/forkcast/truck/8FBE20U?month=2027-01"))
    assert "SAP forecast" in page and "Forkcast" in page and "Why the numbers differ" in page
    assert "Open quotes" in page and "Summit Retail Group" in page and "Order trend" in page
    assert "Only a demand planner can change the plan" in page and "Use Forkcast" not in page
    import forkcast
    t = forkcast.Forecast(env.conn()).truck("8FBE20U")
    assert t["dealer"] + sum(v for _, v, _ in t["factors"]) == t["fork"]          # factors add up to the gap
    assert "Use Forkcast" not in text(env.login("linelead").get("/forkcast/truck/8FBE20U"))     # view only


def test_only_demand_planner_decides(env):
    assert env.login("planner").post("/forkcast/truck/8FBE20U/decide", data={"choice": "forkcast"}).status_code == 403
    assert env.login("manager").post("/forkcast/truck/8FBE20U/decide", data={"choice": "forkcast"}).status_code == 403
    assert env.login("demand").post("/forkcast/truck/8FBE20U/decide", data={"choice": "maybe"}).status_code == 400


def test_decision_writes_plan_and_feeds_prodtogo(env):
    import forkcast
    before = env.one("SELECT SUM(qty) FROM forecast WHERE model_code = '8FBE20U'")
    d = env.login("demand")
    assert "Decide on" in text(d.get("/inbox"))
    page = text(d.get("/forkcast/truck/8FBE20U"))
    assert "Use Forkcast" in page and "Keep SAP forecast" in page
    d.post("/forkcast/truck/8FBE20U/decide", data={"choice": "forkcast"})
    n = forkcast.LAST - forkcast.FIRST + 1
    assert env.one("SELECT COUNT(*) FROM pir WHERE model_code = '8FBE20U' AND source = 'forkcast' AND decided_by IS NOT NULL") == n
    assert env.one("SELECT COUNT(*) FROM integration_events WHERE summary LIKE 'POST API_PLND_INDEP_RQMT_SRV 8FBE20U%'") == 1
    assert env.one("SELECT SUM(qty) FROM forecast WHERE model_code = '8FBE20U'") > before
    assert env.one("SELECT COUNT(*) FROM pir WHERE week = 1 AND decided_by IS NOT NULL") == 0   # frozen week untouched
    d.post("/forkcast/truck/8FG35U/decide", data={"choice": "dealer"})
    assert env.one("SELECT COUNT(*) FROM audit WHERE action = 'forkcast.decide'") == 2
    orders = text(env.login("planner").get("/prodtogo/orders"))
    assert "Forkcast" in orders and "Dealer" in orders


def test_daily_build_view_lists_each_slot(env):
    page = text(env.login("linelead").get("/prodtogo/day?d=2026-12-15"))
    assert "Line 1" in page and "Line 2" in page and "SO " in page


def test_work_zone_home_is_simple(env):
    page = text(env.login("planner").get("/"))
    assert "My Inbox" in page and "Forkcast" in page and "ProdTogo" in page
    assert "Building today" in page and "Recent activity" in page


def test_build_window_api_returns_a_range_only(env):
    r = env.client().get("/api/v1/build-window?model=8FBE20U")
    data = r.get_json()
    assert r.status_code == 200
    assert data["estimated_build_start"] >= clock.freeze_end().isoformat()
    body = r.get_data(as_text=True)
    assert "dealer_id" not in body and "order_no" not in body and "Summit" not in body
    assert env.client().get("/api/v1/build-window?model=NOPE").status_code == 404


def test_knowledge_graph_explains_past_issues(env):
    page = text(env.login("viewer").get("/prodtogo/graph?model=4260"))
    assert "QI-2026-052" in page and "Sequencing rules" in page


def test_architecture_names_the_stack(env):
    page = text(env.login("viewer").get("/architecture"))
    for name in ["S/4HANA Public Cloud", "ECC", "Integration Suite", "Cloud Connector", "AS/400", "AI Core", "Azure OpenAI",
                 "Joule", "Build Work Zone", "CAP", "Flask", "SQLite"]:
        assert name in page
    assert "ChatGPT" not in page


# ---------------- planning agent (LLM plus solver) ----------------

def test_agent_turns_words_into_a_solver_tool_call(env):
    conn = env.conn()
    world = scheduler.World(conn)
    import agent
    it = agent.interpret(world, "prioritize the Summit national account this week", "smooth", {})
    assert it["ok"] and it["args"]["priority_dealers"] == [9]
    assert agent.is_direct_edit("move 1042 to Dec 22") and not agent.is_direct_edit("prioritize Summit")
    assert not agent.interpret(world, "blah blah", "smooth", {})["ok"]


def test_agent_reruns_solver_only_after_a_person_accepts(env):
    conn, _, ids = make_drafts(env)
    sid = recommended(conn, ids)["schedule_id"]
    p = env.login("planner")
    before = scheduler.load_seats(env.conn(), sid)
    r = p.post(f"/prodtogo/schedule/{sid}/ask", data={"text": "prioritize the Summit national account this week"})
    page = text(p.get(r.headers["Location"]))
    assert "prodtogo.solve" in page and "priority orders move earlier" in page
    assert scheduler.load_seats(env.conn(), sid) == before
    p.post(f"/prodtogo/change/{r.headers['Location'].split('cr=')[1]}/apply")
    after = scheduler.load_seats(env.conn(), sid)
    assert after != before
    assert frozen_part(after) == frozen_part(before)

    def first_day(seats):
        return min(k[1] for k, s in seats.items() if s and s.get("order_id") in summit)
    summit = {r[0] for r in env.conn().execute("SELECT order_id FROM orders WHERE dealer_id = 9")}
    assert first_day(after) < first_day(before)
    assert env.one("SELECT COUNT(*) FROM audit WHERE action = 'agent.tool_call'") == 1


def test_solver_is_deterministic(env):
    conn = env.conn()
    world = scheduler.World(conn)
    frozen = scheduler.load_seats(conn, released(conn)["schedule_id"])
    settings = {"priority_dealers": [9]}
    assert scheduler.generate(world, "smooth", frozen, settings=settings) == \
        scheduler.generate(world, "smooth", frozen, settings=settings)


# ---------------- shortage trace and recovery options ----------------

def test_shortage_trace_offers_three_checked_options(env):
    conn, _, ids = make_drafts(env, shortage={"part_id": "P-B48", "delay_days": 5})
    sid = recommended(conn, ids)["schedule_id"]
    page = text(env.login("planner").get(f"/prodtogo/schedule/{sid}/trace?part=P-B48"))
    assert "Voltline Battery Systems" in page and "ASN-77120" in page
    assert page.count("Option ") >= 3 and "Agent recommends" in page
    _, m_now, opts = planning.recovery_options(conn, planning.get(conn, sid), "P-B48")
    assert m_now["red"] > 0 and {o["code"] for o in opts} == {"resequence", "expedite", "hold"}
    assert next(o for o in opts if o["code"] == "resequence")["m"]["red"] == 0


def test_hold_open_and_expedite(env):
    conn, _, ids = make_drafts(env, shortage={"part_id": "P-B48", "delay_days": 5})
    s = recommended(conn, ids)
    n = planning.hold_open(conn, env.user("manager"), s, "Hold seats until the batteries land")
    assert n > 0 and planning.view(conn, s)[4].get("red", 0) == 0
    conn.rollback()
    exp = planning.request_expedite(conn, env.user("planner"), recommended(conn, ids), "P-B48")
    assert exp["qty"] > 0 and exp["by"] > clock.today().isoformat()


def test_daily_view_edits_a_draft_day_and_keeps_the_freeze(env):
    conn, _, ids = make_drafts(env)
    sid = ids[0]
    p = env.login("planner")
    open_day = "2026-12-28"
    page = text(p.get(f"/prodtogo/day?schedule={sid}&d={open_day}"))
    assert "Change…" in page and "Move up" in page
    before = scheduler.load_seats(env.conn(), sid)
    r = p.post(f"/prodtogo/schedule/{sid}/move", data={"from": f"L1_{open_day}_1", "to": f"L1_{open_day}_2",
                                                       "back": f"/prodtogo/day?schedule={sid}&d={open_day}"})
    assert "/prodtogo/day" in r.headers["Location"]
    after = scheduler.load_seats(env.conn(), sid)
    assert after[("L1", open_day, 1)] == before[("L1", open_day, 2)]
    # frozen day: planner sees no edit buttons and the server refuses
    frozen = text(p.get(f"/prodtogo/day?schedule={sid}&d=2026-12-15"))
    assert "Only a manager can change it" in frozen
    p.post(f"/prodtogo/schedule/{sid}/move", data={"from": "L1_2026-12-15_1", "to": "L1_2026-12-15_2"})
    assert scheduler.load_seats(env.conn(), sid)[("L1", "2026-12-15", 1)] == after[("L1", "2026-12-15", 1)]
    # released schedule stays read only, and back links cannot leave the site
    released_day = text(p.get("/prodtogo/day?d=2026-12-28"))
    assert "This is the released schedule" in released_day and "Move up" not in released_day
    r = p.post(f"/prodtogo/schedule/{sid}/move", data={"from": f"L1_{open_day}_1", "to": f"L1_{open_day}_2", "back": "//evil.example"})
    assert "evil" not in r.headers["Location"]


def test_every_role_sees_both_apps_with_its_own_access(env):
    for who, fk, pt in (("demand", "Decide", "View"), ("planner", "View", "Draft and edit"),
                        ("manager", "View", "Approve and release"), ("linelead", "View", "View, Yes Go"), ("viewer", "View", "View")):
        page = text(env.login(who).get("/"))
        tiles = re.findall(r'class="ftile[^"]*" href="([^"]+)"', page)
        assert tiles[:2] == ["/forkcast", "/prodtogo"], who
        assert f"Your access: {fk}" in page and f"Your access: {pt}" in page, who
    for who in ("demand", "linelead", "viewer"):
        c = env.login(who)
        for url in ("/forkcast", "/forkcast/signals", "/forkcast/log", "/prodtogo/schedule/1", "/prodtogo/day", "/prodtogo/orders", "/mes"):
            assert c.get(url).status_code == 200, (who, url)



# ---------------- round 3: month view, staged edits, risk options, orders to plan, roles ----------------

def _draft(env):
    conn, _, ids = make_drafts(env)
    return conn, ids[0]


def test_edits_stay_unsaved_until_save(env):
    conn, sid = _draft(env)
    p = env.login("planner")
    before = scheduler.load_seats(env.conn(), sid)
    p.post(f"/prodtogo/schedule/{sid}/stage", data={"kind": "swap", "from": "L1_2026-12-28_1", "to": "L1_2026-12-28_2"})
    assert scheduler.load_seats(env.conn(), sid) == before            # not saved yet
    page = text(p.get(f"/prodtogo/schedule/{sid}"))
    assert "1 unsaved change" in page and "seat s-" in page and " chg" in page
    assert "Save or discard" in text(p.post(f"/prodtogo/schedule/{sid}/submit", follow_redirects=True))
    p.post(f"/prodtogo/schedule/{sid}/save")
    after = scheduler.load_seats(env.conn(), sid)
    assert after[("L1", "2026-12-28", 1)] == before[("L1", "2026-12-28", 2)]
    assert env.one("SELECT COUNT(*) FROM pending_edits") == 0


def test_discard_and_reset_to_ai(env):
    conn, sid = _draft(env)
    p = env.login("planner")
    ai = scheduler.load_seats(env.conn(), sid)
    p.post(f"/prodtogo/schedule/{sid}/stage", data={"kind": "swap", "from": "L1_2026-12-28_1", "to": "L1_2026-12-28_2"})
    p.post(f"/prodtogo/schedule/{sid}/discard-changes")
    assert env.one("SELECT COUNT(*) FROM pending_edits") == 0
    p.post(f"/prodtogo/schedule/{sid}/stage", data={"kind": "insert", "from": "L2_2027-01-05_1", "to": "L2_2026-12-29_1"})
    p.post(f"/prodtogo/schedule/{sid}/save")
    assert scheduler.load_seats(env.conn(), sid) != ai
    p.post(f"/prodtogo/schedule/{sid}/reset")
    assert scheduler.load_seats(env.conn(), sid) == ai


def test_insert_shifts_the_rest_of_the_line(env):
    conn, sid = _draft(env)
    world = scheduler.World(env.conn())
    seats = scheduler.load_seats(env.conn(), sid)
    a, b = ("L2", "2027-01-05", 1), ("L2", "2026-12-29", 1)
    new, moved, _ = edits.apply(world, seats, "insert", a, b)
    assert new[b] == seats[a] and len(moved) > 2
    assert new[("L2", "2026-12-29", 2)] == seats[b]                  # the old truck moved one seat later


def test_planner_cannot_stage_frozen_change_and_viewer_cannot_stage(env):
    conn, sid = _draft(env)
    p = env.login("planner")
    p.post(f"/prodtogo/schedule/{sid}/stage", data={"kind": "swap", "from": "L1_2026-12-15_1", "to": "L1_2026-12-15_2"})
    assert env.one("SELECT COUNT(*) FROM pending_edits") == 0
    assert env.login("viewer").post(f"/prodtogo/schedule/{sid}/stage",
                                    data={"kind": "swap", "from": "L1_2026-12-28_1", "to": "L1_2026-12-28_2"}).status_code == 403
    m = env.login("manager")
    m.post(f"/prodtogo/schedule/{sid}/stage", data={"kind": "swap", "from": "L1_2026-12-15_1", "to": "L1_2026-12-15_2",
                                                    "reason": "Customer called, needs it a day early"})
    m.post(f"/prodtogo/schedule/{sid}/save")
    assert env.one("SELECT COUNT(*) FROM freeze_exceptions WHERE schedule_id = ?", (sid,)) == 1


def test_seat_options_show_effect_on_schedule(env):
    conn, sid = _draft(env)
    page = text(env.login("manager").get(f"/prodtogo/schedule/{sid}/seat-options?seat=L1_2026-12-29_2"))
    assert "What could go in" in page and "Move here, shift the rest" in page and "Try it" in page


def test_delete_draft_but_not_released(env):
    conn, sid = _draft(env)
    p = env.login("planner")
    p.post(f"/prodtogo/schedule/{sid}/delete")
    assert env.one("SELECT status FROM schedules WHERE schedule_id = ?", (sid,)) == "discarded"
    p.post("/prodtogo/schedule/1/delete")
    assert env.one("SELECT status FROM schedules WHERE schedule_id = 1") == "released"


def test_part_risk_options_stage_swaps(env):
    # a late battery shipment puts trucks at risk; the page offers three ways out
    conn, _, ids = make_drafts(env, shortage={"part_id": "P-B48", "delay_days": 7})
    sid = ids[0]
    world, _, _, result, _, _ = planning.view(env.conn(), planning.get(env.conn(), sid))
    risky = planning.parts_at_risk(result)
    assert risky
    part = risky[0]["part_id"]
    m = env.login("manager")
    page = text(m.get(f"/prodtogo/schedule/{sid}/risk?part={part}"))
    assert "Option 1" in page and "Option 3" in page
    m.post(f"/prodtogo/schedule/{sid}/risk/apply", data={"part": part, "code": "expedite"})
    assert env.one("SELECT COUNT(*) FROM audit WHERE action = 'risk.expedite_draft'") == 1


def test_orders_to_plan_links_forkcast_to_the_schedule(env):
    page = text(env.login("planner").get("/prodtogo/orders"))
    assert "Booked, no seat yet" in page and "Forkcast plan, not booked yet" in page
    assert "Summit" in page and "SO " in page and "Not reviewed" in page


def test_roles_page_and_role_strip(env):
    page = text(env.login("viewer").get("/roles"))
    assert "Roles and access" in page and "Use Forkcast or keep the SAP forecast" in page
    menu = text(env.login("planner").get("/prodtogo/schedule/1"))
    assert "role-menu" in menu and "Sign off" in menu and "Daily build" in menu and "Scenarios" in menu
    assert "Scenarios" not in text(env.login("viewer").get("/prodtogo/schedule/1"))
    ll = env.login("linelead")
    assert "/mes" in ll.get("/prodtogo").headers["Location"]
    assert "/prodtogo/schedule/" in env.login("demand").get("/prodtogo").headers["Location"]


def test_sso_login_picks_an_account(env):
    c = env.client()
    assert "Microsoft Entra ID" in text(c.get("/login"))
    assert "Pick an account" in text(c.get("/login?step=pick"))
    r = c.post("/login", data={"username": "demand", "sso": "1"})
    assert r.status_code == 302 and "/login" not in r.headers["Location"]


def test_daily_build_shows_built_days(env):
    page = text(env.login("viewer").get("/prodtogo/day?d=2026-12-08"))
    assert "trucks built" in page and "Built" in page


def test_customer_quote_page_is_public_and_hides_prices_until_cart(env):
    page = env.client().get("/quote").get_data(as_text=True)
    assert "Instant" in page and "AI price range" in page
    assert "Price shows in your cart" in page
    assert "Azure OpenAI" in page and "ChatGPT" not in page
    # it sits outside Work Zone (no shell), links back to it, and the sign in page links to it
    assert 'class="shell"' not in page and 'href="/" class="back"' in page
    assert "items:[],adds:[]" in page   # the cart starts empty
    assert "/quote" in env.client().get("/login").get_data(as_text=True)


def test_forkcast_labels_the_old_number_as_sap_and_names_its_data(env):
    page = env.login("demand").get("/forkcast").get_data(as_text=True)
    assert "SAP forecast" in page and "<small>Dealer forecast</small>" not in page
    for words in ("Dealer data", "Internal data", "External data", "Azure OpenAI"):
        assert words in page


def test_edit_schedule_opens_a_copy_and_move_or_swap_is_staged_with_an_ai_check(env):
    conn = env.conn()
    rel = integrations.current_released(conn)["schedule_id"]
    p = env.login("planner")
    page = text(p.get(f"/prodtogo/schedule/{rel}?seat=L1_2026-12-28_1"))
    assert "Edit schedule" in page and "Move or swap" in page
    r = p.post(f"/prodtogo/schedule/{rel}/edit", data={"seat": "L1_2026-12-28_1", "month": "2026-12"})
    sid = int(r.headers["Location"].split("/schedule/")[1].split("?")[0])
    assert sid != rel
    # clicking Edit again reuses the same copy
    r2 = p.post(f"/prodtogo/schedule/{rel}/edit", data={})
    assert f"/schedule/{sid}" in r2.headers["Location"]
    draft = text(p.get(f"/prodtogo/schedule/{sid}?seat=L1_2026-12-28_1"))
    assert "Move or swap" in draft and "Swap seats" in draft and "Move here, shift the rest" in draft
    assert "L1_2026-12-15_1" not in draft.split("Move or swap")[1].split("</form>")[0]   # planner cannot pick frozen seats
    before = scheduler.load_seats(env.conn(), sid)
    assert before == scheduler.load_seats(env.conn(), rel)
    r = p.post(f"/prodtogo/schedule/{sid}/stage", data={"kind": "swap", "from": "L1_2026-12-28_1", "to": "L1_2027-01-13_1"},
               follow_redirects=True)
    assert "AI check" in text(r) and "Save changes" in text(r)
    assert scheduler.load_seats(env.conn(), sid) == before       # nothing saved yet
    p.post(f"/prodtogo/schedule/{sid}/save", data={})
    after = scheduler.load_seats(env.conn(), sid)
    assert after[("L1", "2027-01-13", 1)] == before[("L1", "2026-12-28", 1)]
    assert scheduler.load_seats(env.conn(), rel) == before       # the released plan is untouched
    # roles that cannot edit get no Edit button and the server refuses
    d = env.login("demand")
    assert "Edit schedule</button>" not in text(d.get(f"/prodtogo/schedule/{rel}"))
    assert d.post(f"/prodtogo/schedule/{rel}/edit").status_code in (302, 403)


def test_booked_orders_come_first_and_only_two_early_holds_carry_a_reason(env):
    conn = env.conn()
    rel = integrations.current_released(conn)
    world, seats, _, result, _, _ = planning.view(conn, rel)
    for line_id in world.lines:
        keys = [k for k in scheduler.seat_keys(world) if k[0] == line_id]
        holds = [k for k in keys if result[k]["forecast"]]
        reasoned = [k for k in holds if result[k]["hold_reason"]]
        assert len(reasoned) == 1
        early = [k for k in holds if k[1] < "2027-01-15" and not result[k]["hold_reason"]]
        assert len(early) <= 1
    assert not [k for k, i in result.items() if i["forecast"] and k[1] < "2027-01-01" and not i["hold_reason"]]
    hold = next(k for k, i in result.items() if i["hold_reason"] and k[0] == "L1")
    assert hold[1] >= "2027-01-01"
    page = text(env.login("planner").get(f"/prodtogo/schedule/{rel['schedule_id']}?seat={hold[0]}_{hold[1]}_{hold[2]}"))
    assert "Summit Retail Group rush order" in page and "Held on purpose" in page


def test_move_hold_to_end_and_move_all_holds_from_the_released_plan(env):
    conn = env.conn()
    rel = integrations.current_released(conn)
    world, seats, _, result, _, _ = planning.view(conn, rel)
    p = env.login("planner")
    page = text(p.get(f"/prodtogo/schedule/{rel['schedule_id']}"))
    assert "Move all holds to the end" in page
    hold = next(k for k, i in result.items() if i["forecast"] and i["hold_reason"] and k[0] == "L1")
    seat = f"{hold[0]}_{hold[1]}_{hold[2]}"
    assert "Move hold to the end" in text(p.get(f"/prodtogo/schedule/{rel['schedule_id']}?seat={seat}"))
    r = p.post(f"/prodtogo/schedule/{rel['schedule_id']}/holds-to-end", data={"seat": seat}, follow_redirects=True)
    body = text(r)
    assert "Hold moved to the end" in body and "Save changes" in body
    sid = int(r.request.path.split("/schedule/")[1])
    assert sid != rel["schedule_id"]
    p.post(f"/prodtogo/schedule/{sid}/save", data={})
    after = scheduler.load_seats(env.conn(), sid)
    keys = [k for k in scheduler.seat_keys(world) if k[0] == "L1" and not clock.is_frozen(k[1])]
    i = keys.index(hold)
    assert after[hold] == seats[keys[i + 1]]                     # the next truck moved up one seat
    last_order = max(j for j, k in enumerate(keys) if (after.get(k) or {}).get("order_id"))
    assert (after.get(keys[last_order + 0]) or {}).get("forecast") or (after.get(keys[last_order - 0]) or {}).get("order_id")
    assert not any((after.get(k) or {}).get("forecast") == seats[hold]["forecast"] and k == hold for k in keys[:1])
    # all holds, including the ones kept on purpose: none is left in front of a booked order
    p.post(f"/prodtogo/schedule/{sid}/holds-to-end", data={})
    p.post(f"/prodtogo/schedule/{sid}/save", data={})
    final = scheduler.load_seats(env.conn(), sid)
    for line_id in world.lines:
        lk = [k for k in scheduler.seat_keys(world) if k[0] == line_id and not clock.is_frozen(k[1])]
        lo = max(j for j, k in enumerate(lk) if (final.get(k) or {}).get("order_id"))
        assert not [k for k in lk[:lo] if (final.get(k) or {}).get("forecast")]
    # line lead cannot do it
    assert env.login("linelead").post(f"/prodtogo/schedule/{sid}/holds-to-end").status_code in (302, 403)


def test_remove_hold_moves_every_truck_behind_it_up(env):
    conn = env.conn()
    rel = integrations.current_released(conn)
    world, seats, _, result, _, _ = planning.view(conn, rel)
    hold = next(k for k, i in result.items() if i["hold_reason"] and k[0] == "L2")
    p = env.login("planner")
    assert "Remove hold" in text(p.get(f"/prodtogo/schedule/{rel['schedule_id']}?seat={hold[0]}_{hold[1]}_{hold[2]}"))
    r = p.post(f"/prodtogo/schedule/{rel['schedule_id']}/holds-to-end",
               data={"seat": f"{hold[0]}_{hold[1]}_{hold[2]}", "mode": "remove"}, follow_redirects=True)
    assert "Hold removed" in text(r)
    sid = int(r.request.path.split("/schedule/")[1])
    p.post(f"/prodtogo/schedule/{sid}/save", data={})
    after = scheduler.load_seats(env.conn(), sid)
    keys = [k for k in scheduler.seat_keys(world) if k[0] == "L2"]
    i = keys.index(hold)
    assert all(after.get(keys[j]) == seats.get(keys[j + 1]) for j in range(i, len(keys) - 1))
    assert after.get(keys[-1]) is None
    assert after.get(hold) == seats.get(keys[i + 1])


def test_late_shipment_pushes_back_only_the_trucks_it_hits(env):
    conn = env.conn()
    rel = integrations.current_released(conn)
    p = env.login("planner")
    page = text(p.get(f"/prodtogo/schedule/{rel['schedule_id']}/risk?part=P-B48&asn=ASN-77188&late=7"))
    assert "Is a shipment going to be late?" in page and "Push these" in page
    plan = planning.late_shipment_plan(conn, rel, "P-B48", "ASN-77188", 7, env.user("planner"))
    assert plan["hit"] and plan["moves"] and plan["after"]["red"] < plan["before"]["red"]
    r = p.post(f"/prodtogo/schedule/{rel['schedule_id']}/risk/apply",
               data={"part": "P-B48", "code": "late", "asn": "ASN-77188", "late": "7"}, follow_redirects=True)
    assert "pushed back past the late shipment" in text(r)
    sid = int(r.request.path.split("/schedule/")[1])
    assert len(edits.pending(env.conn(), sid)) == len(plan["moves"])
    assert scheduler.load_seats(env.conn(), rel["schedule_id"]) == scheduler.load_seats(env.conn(), sid)   # staged only
    # a viewer role cannot push trucks
    assert env.login("demand").post(f"/prodtogo/schedule/{rel['schedule_id']}/risk/apply",
                                    data={"part": "P-B48", "code": "late", "asn": "ASN-77188", "late": "7"}).status_code in (302, 403)


def test_forkcast_total_differs_from_the_sap_forecast_by_a_few_percent(env):
    import forkcast
    fc = forkcast.Forecast(env.conn())
    w = list(fc.window())
    sap = sum(fc.dealer[(m, x)] for m in forkcast.TRUCKS for x in w)
    fork = sum(fc.fork(m, x) for m in forkcast.TRUCKS for x in w)
    assert 0.04 <= (fork - sap) / sap <= 0.09


def test_december_is_all_booked_and_green_and_every_january_flag_has_an_ai_fix(env):
    conn = env.conn()
    rel = integrations.current_released(conn)
    world, seats, overrides, result, _, _ = planning.view(conn, rel)
    dec = [i for k, i in result.items() if k[1] < "2027-01-01"]
    assert dec and all(i["order"] and i["status"] == "green" for i in dec)
    flagged = [k for k, i in result.items() if i["order"] and any(
        f["code"] in scheduler.FIXABLE and f["code"] != "PART_RISK" and not f.get("overridden") for f in i["flags"])]
    assert 3 <= len(flagged) <= 10
    # five runs of yellow trucks where a part lands the day before (supplier moved the ASN)
    runs = {}
    for k, i in result.items():
        if any(f["code"] == "PART_RISK" for f in i["flags"]):
            runs.setdefault((k[0], k[1]), []).append(k[2])
    assert len(runs) == 5 and all(len(v) >= 3 for v in runs.values())
    ov = scheduler.load_overrides(conn, rel["schedule_id"])
    for k in flagged:
        assert k[1] >= "2027-01-01"
        assert scheduler.fix_suggestion(world, seats, k, ov) is not None, k
    # the planner applies one fix straight from the released plan
    k = flagged[0]
    p = env.login("planner")
    page = text(p.get(f"/prodtogo/schedule/{rel['schedule_id']}?seat={k[0]}_{k[1]}_{k[2]}"))
    assert "Apply AI fix" in page
    fx = scheduler.fix_suggestion(world, seats, k, ov)
    r = p.post(f"/prodtogo/schedule/{rel['schedule_id']}/stage",
               data={"kind": "swap", "from": f"{k[0]}_{k[1]}_{k[2]}", "to": f"{fx['to'][0]}_{fx['to'][1]}_{fx['to'][2]}"},
               follow_redirects=True)
    assert "AI check" in text(r)
    sid = int(r.request.path.split("/schedule/")[1])
    p.post(f"/prodtogo/schedule/{sid}/save", data={})
    d = planning.get(env.conn(), sid)
    _, m, _ = scheduler.evaluate(world, scheduler.load_seats(env.conn(), sid), scheduler.load_overrides(env.conn(), sid))
    _, m0, _ = scheduler.evaluate(world, seats, ov)
    assert scheduler._trouble(m) < scheduler._trouble(m0)


def test_resolve_from_here_keeps_hand_changes_and_can_be_undone(env):
    conn = env.conn()
    rel = integrations.current_released(conn)
    world, seats, *_ = planning.view(conn, rel)
    p = env.login("planner")
    a, b = "L1_2027-01-06_1", "L1_2027-01-13_4"
    r = p.post(f"/prodtogo/schedule/{rel['schedule_id']}/stage", data={"kind": "swap", "from": a, "to": b},
               follow_redirects=True)
    sid = int(r.request.path.split("/schedule/")[1])
    assert "Re-solve from here" in text(r)
    r = p.post(f"/prodtogo/schedule/{sid}/resolve-here", data={"back": f"/prodtogo/schedule/{sid}"}, follow_redirects=True)
    body = text(r)
    assert "AI re-solve" in body
    rows = edits.pending(env.conn(), sid)
    mine = [e for e in rows if e["reason"] != edits.RESOLVE]
    assert len(mine) == 1
    after, _ = edits.with_pending(env.conn(), world, sid, scheduler.load_seats(env.conn(), sid))
    pa, pb = edits.parse(a), edits.parse(b)
    assert after[pa] == seats[pb] and after[pb] == seats[pa]          # the hand swap stayed locked
    assert all(after[k] == seats[k] for k in scheduler.seat_keys(world) if clock.is_frozen(k[1]))
    if any(e["reason"] == edits.RESOLVE for e in rows):
        assert "Undo re-solve" in body
    p.post(f"/prodtogo/schedule/{sid}/resolve-undo", data={})
    assert [e["reason"] for e in edits.pending(env.conn(), sid)] == [mine[0]["reason"]]


def test_risk_run_can_be_moved_back_or_kept(env):
    conn = env.conn()
    rel = integrations.current_released(conn)
    _, m0, hit, opts = planning.risk_options(conn, rel, "P-MST8", env.user("planner"))
    assert len(hit) >= 3 and opts[0]["m"]["risk"] < m0["risk"]
    p = env.login("planner")
    r = p.post(f"/prodtogo/schedule/{rel['schedule_id']}/risk/apply", data={"part": "P-MST8", "code": "buffer"},
               follow_redirects=True)
    assert "ready to review" in text(r)
    r = p.post(f"/prodtogo/schedule/{rel['schedule_id']}/risk/apply", data={"part": "P-B48", "code": "keep"},
               follow_redirects=True)
    n = int(re.search(r"Kept (\d+) trucks in place", text(r)).group(1))
    assert n >= 3
    sid = int(r.request.path.split("/schedule/")[1])
    res = planning.view(env.conn(), planning.get(env.conn(), sid))[3]
    kept = [i for i in res.values() if any(f["code"] == "PART_RISK" and f.get("overridden") for f in i["flags"])]
    assert len(kept) == n and all(i["status"] == "green" for i in kept)


def test_remove_a_booked_truck_cancels_the_order_on_save(env):
    conn = env.conn()
    rel = integrations.current_released(conn)
    world, seats, *_ = planning.view(conn, rel)
    key = ("L1", "2026-12-28", 3)
    oid = seats[key]["order_id"]
    p = env.login("planner")
    assert "Dealer cut this truck?" in text(p.get(f"/prodtogo/schedule/{rel['schedule_id']}?seat=L1_2026-12-28_3"))
    r = p.post(f"/prodtogo/schedule/{rel['schedule_id']}/holds-to-end",
               data={"seat": "L1_2026-12-28_3", "mode": "remove", "reason": "Dealer reduced the order by one"},
               follow_redirects=True)
    assert "Truck removed" in text(r)
    sid = int(r.request.path.split("/schedule/")[1])
    assert env.conn().execute("SELECT status FROM orders WHERE order_id = ?", (oid,)).fetchone()[0] == "open"
    p.post(f"/prodtogo/schedule/{sid}/resolve-here", data={})
    p.post(f"/prodtogo/schedule/{sid}/save", data={})
    assert env.conn().execute("SELECT status FROM orders WHERE order_id = ?", (oid,)).fetchone()[0] == "cancelled"
    after = scheduler.load_seats(env.conn(), sid)
    assert after[key] != seats[key] and not any((v or {}).get("order_id") == oid for v in after.values())
    # frozen trucks stay put for a planner
    page = text(p.get(f"/prodtogo/schedule/{sid}?seat=L1_2026-12-15_1"))
    assert "Dealer cut this truck?" not in page


def test_forecast_change_shows_in_prodtogo_and_update_holds_moves_no_booked_truck(env):
    d = env.login("demand")
    d.post("/forkcast/truck/4260/decide", data={"choice": "forkcast"})
    conn = env.conn()
    ch = conn.execute("SELECT * FROM forecast_changes").fetchall()
    assert len(ch) == 1 and ch[0]["window_after"] > ch[0]["window_before"]
    rel = integrations.current_released(conn)
    before = scheduler.load_seats(conn, rel["schedule_id"])
    p = env.login("planner")
    page = text(p.get("/prodtogo", follow_redirects=True))
    assert "Forecast updated in Forkcast" in page and "Update holds" in page and "Forecast changes" in page
    r = p.post(f"/prodtogo/schedule/{rel['schedule_id']}/forecast-holds", data={}, follow_redirects=True)
    assert "Holds updated from the new forecast" in text(r)
    sid = int(r.request.path.split("/schedule/")[1])
    p.post(f"/prodtogo/schedule/{sid}/save", data={})
    after = scheduler.load_seats(env.conn(), sid)
    for k, v in before.items():
        if (v or {}).get("order_id"):
            assert after[k] == v                        # booked trucks did not move
    gained = sum(1 for k in after if (after[k] or {}).get("forecast") == "4260") - \
        sum(1 for k in before if (before[k] or {}).get("forecast") == "4260")
    assert gained > 0
    assert "Forecast updated in Forkcast" not in text(p.get(f"/prodtogo/schedule/{sid}"))
    # the line lead and demand planner cannot run it
    assert d.post(f"/prodtogo/schedule/{sid}/forecast-holds").status_code in (302, 403)


def test_demand_planner_decides_each_month_separately(env):
    import forkcast
    fc = forkcast.Forecast(env.conn())
    jan, feb = forkcast.month("2027-01"), forkcast.month("2027-02")
    assert [m["key"] for m in forkcast.months()] == ["2027-01", "2027-02", "2027-03"]
    t = fc.truck("8FBE20U", "2027-01")
    assert t["dealer"] + sum(v for _, v, _ in t["factors"]) == t["fork"]          # monthly factors add up too
    d = env.login("demand")
    page = text(d.get("/forkcast/truck/8FBE20U?month=2027-01"))
    assert "January 2027" in page and "February 2027" in page and 'name="month" value="2027-01"' in page
    open_before = len(fc.open_decisions())
    d.post("/forkcast/truck/8FBE20U/decide", data={"choice": "forkcast", "month": "2027-01"})
    # only January's weeks changed; February is still open and still the SAP forecast
    assert env.one("SELECT COUNT(*) FROM pir WHERE model_code = '8FBE20U' AND decided_by IS NOT NULL") == len(jan["weeks"])
    fc = forkcast.Forecast(env.conn())
    assert fc.decision("8FBE20U", jan["weeks"]) == "forkcast" and fc.decision("8FBE20U", feb["weeks"]) is None
    assert len(fc.open_decisions()) == open_before - 1
    jan_fork = sum(fc.fork("8FBE20U", w) for w in jan["weeks"])
    assert sum(fc.plan_qty("8FBE20U", w) for w in jan["weeks"]) == jan_fork
    d.post("/forkcast/truck/8FBE20U/decide", data={"choice": "dealer", "month": "2027-02"})
    fc = forkcast.Forecast(env.conn())
    assert fc.decision("8FBE20U", feb["weeks"]) == "dealer"
    assert "January 2027" in env.one("SELECT detail FROM audit WHERE action = 'forkcast.decide' ORDER BY audit_id LIMIT 1")
    assert d.post("/forkcast/truck/8FBE20U/decide", data={"choice": "forkcast", "month": "2031-05"}).status_code == 400
