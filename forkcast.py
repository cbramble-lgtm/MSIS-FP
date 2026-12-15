"""Forkcast: the demand forecast app (Armeet's use case), on the same master data as ProdTogo.

The story is simple:
  1. Dealers send their own forecast every month. Today that number becomes the plan.
  2. Forkcast makes a second forecast for each truck from order history, open quotes in Quote Connect
     and market signals, and shows exactly which factors make it differ from the SAP forecast.
  3. A demand planner decides per truck: use the Forkcast number or keep the SAP number.
  4. The choice becomes the plan (planned independent requirements, PIRs) and ProdTogo holds seats for it.
Toyota builds to order, so booked dealer orders always come first. The plan only covers what is not booked yet.

Forkcast works per truck model, with the same codes and names ProdTogo puts on its seats.
Week numbers: W1 starts Mon Dec 14 2026 and is frozen. W2 to W16 (Dec 21 to Mar 28) is the decision window.
"""
import math
import random
from datetime import date, timedelta

import db

W1 = date(2026, 12, 14)
FIRST, LAST = 2, 16           # weeks a demand planner can change
HISTORY = 12                  # weeks of order history on the chart
CLOSE = 0.05                  # within 5%: no decision needed
PLANT = "1010"

# Per truck: weekly orders today, order trend per week, how far dealer forecasts run above (+) or below (-)
# what dealers end up ordering, and the market signal Forkcast reads. All synthetic.
TRUCKS = {
    "8FGCU25": dict(base=13, trend=.004, bias=.06, market=-.02, market_note="Construction starts down 2% (Dodge index)"),
    "8FGU25": dict(base=9, trend=.002, bias=-.03, market=-.01, market_note="Lumber yard activity flat"),
    "8FG35U": dict(base=7, trend=-.003, bias=.04, market=-.03, market_note="Steel service center orders down 3%"),
    "8FGC45U": dict(base=4, trend=.003, bias=.05, market=.02, market_note="Port and rail yard volume up 2%"),
    "8FBE20U": dict(base=11, trend=.005, bias=-.10, market=.03, market_note="New warehouse openings up 3%"),
    "8FBC25U": dict(base=10, trend=.004, bias=-.07, market=.02, market_note="New warehouse openings up 2%"),
    "8FBC15U": dict(base=5, trend=.006, bias=-.08, market=.03, market_note="Retail back room fleets growing 3%"),
    "4260": dict(base=8, trend=.004, bias=-.03, market=.10, market_note="Cold storage space up 10% as food distribution centers open in the Midwest"),
}
FACTORS = ["Dealer track record", "Open quotes", "Order trend", "Holiday weeks", "Market signal"]


def date_of(w):
    return W1 + timedelta(days=7 * (w - 1))


def label(w):
    d = date_of(w)
    return d.strftime("%b ") + str(d.day)


def end_label():
    """Last day of the decision window."""
    d = date_of(LAST) + timedelta(days=6)
    return d.strftime("%b ") + str(d.day)


def week_of(day):
    """Forkcast week number for a date (W1 = week of Dec 14)."""
    d = date.fromisoformat(day) if isinstance(day, str) else day
    return (d - W1).days // 7 + 1


def holiday(w):
    """How much orders drop in a week compared to normal (order history of the last 3 years)."""
    return {2: -.22, 3: -.32, -2: -.15}.get(w, 0)


class Forecast:
    """SAP forecast, Forkcast forecast and the factors between them, per truck and week. Deterministic."""

    def __init__(self, conn):
        self.models = {r["model_code"]: dict(r) for r in conn.execute("SELECT * FROM models ORDER BY line_id, rowid")}
        self.quotes = conn.execute("SELECT q.*, d.name dealer FROM quotes q JOIN dealers d USING (dealer_id) "
                                   "ORDER BY week_start").fetchall()
        rng = random.Random(20261213)
        self.dealer, self.actual, self.past_dealer, self.past_fork = {}, {}, {}, {}
        for m, p in TRUCKS.items():
            for w in range(-HISTORY + 1, LAST + 1):
                true = p["base"] * (1 + p["trend"] * w) * (1 + holiday(w))
                if w <= 0:
                    self.actual[(m, w)] = round(true * (1 + rng.uniform(-.08, .08)))
                    self.past_dealer[(m, w)] = p["base"] * (1 + p["bias"]) * (1 + .3 * holiday(w)) * (1 + rng.uniform(-.07, .07))
                    self.past_fork[(m, w)] = self.actual[(m, w)] * (1 + rng.uniform(-.06, .06))
                else:
                    # dealers mostly send a flat number and only partly expect the holiday dip
                    self.dealer[(m, w)] = round(p["base"] * (1 + p["bias"]) * (1 + .3 * holiday(w)) * (1 + rng.uniform(-.03, .03)))
        self.plan = {}
        for r in conn.execute("SELECT * FROM pir"):
            self.plan[(r["model_code"], r["week"])] = dict(r)

    # --- the factors between the SAP number and Forkcast, per week
    def factors(self, m, w):
        p, d = TRUCKS[m], self.dealer[(m, w)]
        quotes = sum(q["qty"] * q["probability"] for q in self.quotes
                     if q["model_code"] == m and week_of(q["week_start"]) == w)
        return {"Dealer track record": -d * p["bias"] / (1 + p["bias"]),
                "Open quotes": quotes,
                "Order trend": p["base"] * p["trend"] * w,
                "Holiday weeks": p["base"] * .7 * holiday(w),
                "Market signal": p["base"] * p["market"]}

    def fork(self, m, w):
        return max(0, round(self.dealer[(m, w)] + sum(self.factors(m, w).values())))

    def window(self):
        return range(FIRST, LAST + 1)

    def truck(self, m):
        """Everything the truck page needs."""
        p, model = TRUCKS[m], self.models[m]
        dealer = sum(self.dealer[(m, w)] for w in self.window())
        fork = sum(self.fork(m, w) for w in self.window())
        totals = {k: sum(self.factors(m, w)[k] for w in self.window()) for k in FACTORS}
        # round the factor totals so they add up exactly to the gap shown on screen
        rounded = {k: round(v) for k, v in totals.items()}
        drift = (fork - dealer) - sum(rounded.values())
        if drift:
            biggest = max(rounded, key=lambda k: abs(totals[k]))
            rounded[biggest] += drift
        gap = (fork - dealer) / dealer if dealer else 0
        rows = [{"w": w, "label": label(w), "dealer": self.dealer[(m, w)], "fork": self.fork(m, w),
                 "plan": self.plan_qty(m, w)} for w in self.window()]
        decision = self.decision(m)
        return {"code": m, "model": model, "dealer": dealer, "fork": fork, "gap": gap, "close": abs(gap) < CLOSE,
                "factors": [(k, rounded[k], self.why(m, k)) for k in FACTORS if rounded[k] != 0],
                "top": max(FACTORS, key=lambda k: abs(totals[k])), "rows": rows, "decision": decision,
                "accuracy": self.accuracy(m)}

    def why(self, m, k):
        p = TRUCKS[m]
        if k == "Dealer track record":
            return (f"Dealers forecast {abs(p['bias']) * 100:.0f}% {'more' if p['bias'] > 0 else 'less'} "
                    f"than they ordered over the last {HISTORY} weeks")
        if k == "Open quotes":
            qs = [q for q in self.quotes if q["model_code"] == m and FIRST <= week_of(q["week_start"]) <= LAST]
            return "; ".join(f"{q['quote_no']} {q['dealer'].split(' (')[0]}, {q['qty']} trucks, "
                             f"{q['probability'] * 100:.0f}% likely" for q in qs) or "No open quotes"
        if k == "Order trend":
            return f"Orders {'grew' if p['trend'] >= 0 else 'fell'} {abs(p['trend']) * 100:.1f}% a week over the last {HISTORY} weeks"
        if k == "Holiday weeks":
            return "Orders drop about 25% the last two weeks of December. Dealers only expect part of that"
        return p["market_note"]

    def accuracy(self, m):
        """Error (WAPE) over the last 12 weeks: what dealers forecast vs what Forkcast would have said."""
        weeks = range(-HISTORY + 1, 1)
        a = sum(self.actual[(m, w)] for w in weeks)
        return {"dealer": sum(abs(self.past_dealer[(m, w)] - self.actual[(m, w)]) for w in weeks) / a,
                "fork": sum(abs(self.past_fork[(m, w)] - self.actual[(m, w)]) for w in weeks) / a}

    def plan_qty(self, m, w):
        row = self.plan.get((m, w))
        return row["qty"] if row else self.dealer.get((m, w), 0)

    def decision(self, m):
        rows = [self.plan.get((m, w)) or {} for w in self.window()]
        if rows and all(r.get("decided_by") for r in rows):
            return rows[0]["source"]          # 'forkcast' or 'dealer'
        return None

    def trucks(self):
        return [self.truck(m) for m in self.models if m in TRUCKS]

    def open_decisions(self):
        return [t for t in self.trucks() if not t["close"] and not t["decision"]]

    def series(self, m):
        """Weekly numbers for the chart: order history, then SAP forecast and Forkcast."""
        out = []
        for w in range(-HISTORY + 1, LAST + 1):
            row = {"w": w, "label": label(w)}
            if w <= 0:
                row["actual"] = self.actual[(m, w)]
            else:
                row["dealer"] = self.dealer[(m, w)]
                row["fork"] = self.fork(m, w)
            out.append(row)
        return out

    def total_series(self):
        """All six trucks added up, for the overview chart."""
        rows = []
        for w in range(-HISTORY + 1, LAST + 1):
            row = {"w": w, "label": label(w)}
            if w <= 0:
                row["actual"] = sum(self.actual[(m, w)] for m in TRUCKS)
            else:
                row["dealer"] = sum(self.dealer[(m, w)] for m in TRUCKS)
                row["fork"] = sum(self.fork(m, w) for m in TRUCKS)
            rows.append(row)
        return rows

    def overall_accuracy(self):
        weeks = range(-HISTORY + 1, 1)
        a = sum(self.actual[(m, w)] for m in TRUCKS for w in weeks)
        return {"dealer": sum(abs(self.past_dealer[(m, w)] - self.actual[(m, w)]) for m in TRUCKS for w in weeks) / a,
                "fork": sum(abs(self.past_fork[(m, w)] - self.actual[(m, w)]) for m in TRUCKS for w in weeks) / a}

    def payload(self, m, source):
        """The request body sent to the ERP: weekly planned independent requirements."""
        import json
        items = ",\n".join("    " + json.dumps({"Period": date_of(w).isoformat(), "Qty": str(
            self.fork(m, w) if source == "forkcast" else self.dealer[(m, w)])}) for w in self.window())
        return ('{\n  "Product": "' + self.models[m]["model_code"] + '",\n  "Plant": "' + PLANT +
                '",\n  "to_PlndIndepRqmtItem": [\n' + items + "\n  ]\n}")


def parts_coverage(conn, fc):
    """Will Plant 1 parts cover the next 6 weeks of demand? Stock plus inbound vs need, against supplier lead time."""
    bom = {}
    for r in conn.execute("SELECT owner, part_id, qty FROM bom"):
        bom.setdefault(r["part_id"], {})[r["owner"]] = r["qty"]
    end = date_of(8).isoformat()
    rows = []
    for p in conn.execute("SELECT p.*, s.name supplier FROM parts p JOIN suppliers s USING (supplier_id) ORDER BY part_id"):
        users = {m: q for m, q in bom.get(p["part_id"], {}).items() if m in TRUCKS}
        if not users:
            continue
        inbound = conn.execute("SELECT COALESCE(SUM(qty), 0) q FROM shipments WHERE part_id = ? AND arrival_date < ?",
                               (p["part_id"], end)).fetchone()["q"]
        weeks = range(FIRST, 8)
        need_d = sum(q * fc.dealer[(m, w)] for m, q in users.items() for w in weeks) / len(weeks)
        need_f = sum(q * fc.fork(m, w) for m, q in users.items() for w in weeks) / len(weeks)
        cover = (p["on_hand"] + inbound) / need_f if need_f else 99
        lead = p["lead_days"] / 7
        status = "OK" if cover >= lead * 1.15 else "Watch" if cover >= lead else "Risk"
        rows.append({"part": p, "trucks": ", ".join(sorted(users)), "inbound": inbound, "need_dealer": need_d,
                     "need_fork": need_f, "cover": cover, "lead": lead, "status": status,
                     "bar": min(100, cover / (max(cover, lead) * 1.25) * 100), "tick": lead / (max(cover, lead) * 1.25) * 100})
    return sorted(rows, key=lambda r: r["cover"] / r["lead"])


def seed_plan(conn):
    """Today's plan: the SAP forecast, keyed in as PIRs, nobody has reviewed it yet."""
    fc = Forecast(conn)
    for m in fc.models:
        if m not in TRUCKS:
            continue
        for w in range(1, LAST + 1):
            conn.execute("INSERT INTO pir (model_code, week, qty, source) VALUES (?,?,?, 'dealer')",
                         (m, w, fc.dealer[(m, w)]))


def decide(conn, user, model_code, source):
    """The demand planner's call for one truck: 'forkcast' or 'dealer'. Writes the plan and refreshes ProdTogo."""
    if source not in ("forkcast", "dealer"):
        raise ValueError("unknown choice")
    fc = Forecast(conn)
    if model_code not in TRUCKS:
        raise ValueError("unknown truck")
    before = sum(fc.plan_qty(model_code, w) for w in fc.window())
    win_before = conn.execute("SELECT COALESCE(SUM(qty), 0) FROM forecast WHERE model_code = ?", (model_code,)).fetchone()[0]
    for w in fc.window():
        qty = fc.fork(model_code, w) if source == "forkcast" else fc.dealer[(model_code, w)]
        conn.execute("INSERT INTO pir (model_code, week, qty, source, decided_by, decided_at) VALUES (?,?,?,?,?,?) "
                     "ON CONFLICT (model_code, week) DO UPDATE SET qty = excluded.qty, source = excluded.source, "
                     "decided_by = excluded.decided_by, decided_at = excluded.decided_at",
                     (model_code, w, qty, source, user["user_id"], db.now()))
    after = sum((fc.fork(model_code, w) if source == "forkcast" else fc.dealer[(model_code, w)]) for w in fc.window())
    name = fc.models[model_code]["name"]
    db.integration_event(conn, "Integration Suite", "out",
                         f"POST API_PLND_INDEP_RQMT_SRV {model_code}, {LAST - FIRST + 1} weekly items, "
                         f"plant {PLANT}: 201 Created (simulated)")
    db.audit(conn, user, "forkcast.decide", model_code,
             f"{name}: {'used Forkcast' if source == 'forkcast' else 'kept the SAP forecast'} "
             f"for {label(FIRST)} to {end_label()} ({before} to {after} trucks)")
    publish_to_prodtogo(conn, user)
    win_after = conn.execute("SELECT COALESCE(SUM(qty), 0) FROM forecast WHERE model_code = ?", (model_code,)).fetchone()[0]
    if after != before:
        conn.execute("INSERT INTO forecast_changes (model_code, source, plan_before, plan_after, window_before, "
                     "window_after, user_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (model_code, source, before, after, win_before, win_after, user["user_id"], db.now()))
    return before, after


def reset(conn, user):
    """Demo helper: back to the SAP forecast with no decisions."""
    conn.execute("DELETE FROM pir")
    seed_plan(conn)
    publish_to_prodtogo(conn, user)
    db.audit(conn, user, "forkcast.reset", "PIR", "Plan reset to the SAP forecast (demo)")


def planned_by_model(conn, week_start):
    """The plan (PIRs) for one week, per truck."""
    w = week_of(week_start)
    return {r["model_code"]: r["qty"] for r in conn.execute("SELECT model_code, qty FROM pir WHERE week = ?", (w,))}


def publish_to_prodtogo(conn, user):
    """ProdTogo's planned demand = the plan (PIRs) per truck for each week on its chart."""
    if conn.execute("SELECT COUNT(*) c FROM pir").fetchone()["c"] == 0:
        seed_plan(conn)
    import clock   # local import keeps forkcast free of the ProdTogo clock at module load
    weeks = sorted({(date.fromisoformat(d) - timedelta(days=date.fromisoformat(d).weekday())).isoformat()
                    for d in clock.build_days()})
    conn.execute("DELETE FROM forecast")
    totals = {}
    for wk in weeks:
        for m, q in planned_by_model(conn, wk).items():
            conn.execute("INSERT INTO forecast (week_start, model_code, qty, feed_version, received_at) "
                         "VALUES (?,?,?,?,?)", (wk, m, q, "Forkcast plan", db.now()))
            totals[wk] = totals.get(wk, 0) + q
    if user is not None:
        db.audit(conn, user, "prodtogo.demand_refresh", "Forkcast plan",
                 f"{sum(totals.values())} planned trucks over {len(totals)} weeks")
    return totals


def chart_svg(rows, width=620, height=330):
    """Weekly line chart: order history, then SAP forecast and Forkcast.
    Lines differ by style as well as color (solid, dashed), so it reads in gray too."""
    from markupsafe import Markup, escape
    L, R, T, B = 40, 16, 16, 30
    pw, ph = width - L - R, height - T - B
    n = len(rows)
    vals = [v for r in rows for k in ("actual", "dealer", "fork") if (v := r.get(k)) is not None]
    top = max(5, math.ceil(max(vals) * 1.15 / 5) * 5)
    x = lambda i: L + pw * i / (n - 1)
    y = lambda v: T + ph * (1 - v / top)
    idx = {r["w"]: i for i, r in enumerate(rows)}
    s = [f'<svg class="fc-chart" viewBox="0 0 {width} {height}" width="100%" role="img" '
         f'aria-label="Weekly orders, SAP forecast and Forkcast">']
    x0 = (x(idx[0]) + x(idx[1])) / 2
    x1 = (x(idx[1]) + x(idx[2])) / 2
    s.append(f'<rect class="z-firm" x="{x0:.1f}" y="{T}" width="{x1 - x0:.1f}" height="{ph}"/>')
    for k in range(5):
        v = top * k / 4
        s.append(f'<line class="grid" x1="{L}" x2="{width - R}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
                 f'<text class="ax" x="{L - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{v:g}</text>')
    for i, r in enumerate(rows):
        if r["w"] % 4 == 1:
            s.append(f'<text class="ax" x="{x(i):.1f}" y="{height - 10}" text-anchor="middle">{r["label"]}</text>')
    s.append(f'<text class="ax z-lbl" x="{x0 + 4:.1f}" y="{T + 12}">Today</text>')

    def path(key, cls):
        pts = [(i, r[key]) for i, r in enumerate(rows) if r.get(key) is not None]
        s.append(f'<polyline class="{cls}" points="' + " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in pts) + '"/>')
    path("actual", "s-actual")
    path("dealer", "s-dealer")
    path("fork", "s-fork")
    colw = pw / (n - 1)
    for i, r in enumerate(rows):
        tip = (f"Week of {r['label']}|Orders {r['actual']}" if r["w"] <= 0 else
               f"Week of {r['label']}|SAP forecast {r['dealer']}|Forkcast {r['fork']}")
        s.append(f'<rect class="hit" x="{x(i) - colw / 2:.1f}" y="{T}" width="{colw:.1f}" height="{ph}" '
                 f'data-tip="{escape(tip)}" data-x="{x(i):.1f}"/>')
    s.append(f'<line class="cross" x1="0" x2="0" y1="{T}" y2="{T + ph}" style="display:none"/>')
    s.append("</svg>")
    return Markup("".join(s))
