"""SQLite connection and schema. In production these tables would be SAP ERP data (ECC now, S/4HANA Public Cloud later) and BTP services on HANA Cloud."""
import json
import os
import sqlite3
from datetime import datetime

SCHEMA = """
CREATE TABLE users (
  user_id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, full_name TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('planner','manager','line_lead','viewer','demand_planner')),
  title TEXT NOT NULL, pw_hash TEXT NOT NULL);
CREATE TABLE lines (
  line_id TEXT PRIMARY KEY, name TEXT NOT NULL, slots_per_day INTEGER NOT NULL, takt_min INTEGER NOT NULL);
CREATE TABLE stations (station_id TEXT PRIMARY KEY, name TEXT NOT NULL, seq INTEGER NOT NULL);
CREATE TABLE families (
  family_id TEXT PRIMARY KEY, name TEXT NOT NULL, brand TEXT NOT NULL, material TEXT NOT NULL,
  base REAL NOT NULL, growth REAL NOT NULL, ext REAL NOT NULL, plan_bias REAL NOT NULL, stat_bias REAL NOT NULL,
  built_at TEXT NOT NULL);
CREATE TABLE models (
  model_code TEXT PRIMARY KEY, name TEXT NOT NULL, line_id TEXT NOT NULL REFERENCES lines,
  brand TEXT NOT NULL, family TEXT NOT NULL);
CREATE TABLE model_station (
  model_code TEXT REFERENCES models, station_id TEXT REFERENCES stations, minutes INTEGER NOT NULL,
  PRIMARY KEY (model_code, station_id));
CREATE TABLE options (
  option_code TEXT PRIMARY KEY, name TEXT NOT NULL, station_id TEXT REFERENCES stations,
  extra_minutes INTEGER NOT NULL, changeover INTEGER NOT NULL);
CREATE TABLE suppliers (supplier_id TEXT PRIMARY KEY, name TEXT NOT NULL, location TEXT NOT NULL);
CREATE TABLE parts (
  part_id TEXT PRIMARY KEY, name TEXT NOT NULL, supplier_id TEXT REFERENCES suppliers,
  on_hand INTEGER NOT NULL, lead_days INTEGER NOT NULL DEFAULT 28);
CREATE TABLE bom (
  owner TEXT NOT NULL, part_id TEXT REFERENCES parts, qty INTEGER NOT NULL,
  PRIMARY KEY (owner, part_id));   -- owner is a model_code or an option_code
CREATE TABLE shipments (
  shipment_id INTEGER PRIMARY KEY, part_id TEXT REFERENCES parts, qty INTEGER NOT NULL,
  arrival_date TEXT NOT NULL, asn TEXT NOT NULL);
CREATE TABLE dealers (
  dealer_id INTEGER PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL,
  brand TEXT NOT NULL, national INTEGER NOT NULL DEFAULT 0, owned INTEGER NOT NULL DEFAULT 0);
CREATE TABLE pir (
  model_code TEXT REFERENCES models, week INTEGER NOT NULL, qty INTEGER NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('dealer','forkcast')),
  decided_by INTEGER, decided_at TEXT, PRIMARY KEY (model_code, week));
CREATE TABLE orders (
  order_id INTEGER PRIMARY KEY, order_no TEXT UNIQUE NOT NULL, dealer_id INTEGER REFERENCES dealers,
  model_code TEXT REFERENCES models, paint TEXT NOT NULL, cold_storage INTEGER NOT NULL,
  due_date TEXT NOT NULL, priority TEXT NOT NULL DEFAULT 'normal',
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','what_if','cancelled')),
  scenario_group TEXT, created_at TEXT NOT NULL);
CREATE TABLE forecast (
  forecast_id INTEGER PRIMARY KEY, week_start TEXT NOT NULL, model_code TEXT REFERENCES models,
  qty INTEGER NOT NULL, feed_version TEXT NOT NULL, received_at TEXT NOT NULL);
CREATE TABLE issues (
  issue_id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL,
  model_code TEXT, option_code TEXT, prev_model TEXT, station_id TEXT, occurred TEXT NOT NULL);
CREATE TABLE schedules (
  schedule_id INTEGER PRIMARY KEY, name TEXT NOT NULL, objective TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('draft','submitted','approved','released','superseded','discarded')),
  scenario_group TEXT, params TEXT NOT NULL DEFAULT '{}', recommended INTEGER NOT NULL DEFAULT 0,
  base_id INTEGER, created_by INTEGER REFERENCES users, created_at TEXT NOT NULL,
  submitted_by INTEGER, submitted_at TEXT, approved_by INTEGER, approved_at TEXT,
  released_by INTEGER, released_at TEXT, note TEXT);
CREATE TABLE assignments (
  schedule_id INTEGER REFERENCES schedules, line_id TEXT, build_date TEXT, slot INTEGER,
  order_id INTEGER REFERENCES orders, forecast_model TEXT,
  PRIMARY KEY (schedule_id, line_id, build_date, slot));
CREATE TABLE overrides (
  override_id INTEGER PRIMARY KEY, schedule_id INTEGER, order_id INTEGER, rule_code TEXT NOT NULL,
  reason TEXT NOT NULL, user_id INTEGER, created_at TEXT NOT NULL);
CREATE TABLE freeze_exceptions (
  exception_id INTEGER PRIMARY KEY, schedule_id INTEGER, user_id INTEGER, reason TEXT NOT NULL,
  detail TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE change_requests (
  cr_id INTEGER PRIMARY KEY, schedule_id INTEGER, text TEXT NOT NULL, plan TEXT NOT NULL,
  message TEXT NOT NULL, status TEXT NOT NULL, user_id INTEGER, created_at TEXT NOT NULL);
CREATE TABLE production_orders (
  po_id INTEGER PRIMARY KEY, po_no TEXT NOT NULL, schedule_id INTEGER, order_id INTEGER,
  line_id TEXT, build_date TEXT, slot INTEGER, created_at TEXT NOT NULL);
CREATE TABLE mes_messages (
  msg_id INTEGER PRIMARY KEY, schedule_id INTEGER, line_id TEXT, build_date TEXT, slot INTEGER,
  order_id INTEGER, status TEXT NOT NULL CHECK (status IN ('sent','confirmed')),
  sent_at TEXT NOT NULL, confirmed_by INTEGER, confirmed_at TEXT);
CREATE TABLE integration_events (
  event_id INTEGER PRIMARY KEY, ts TEXT NOT NULL, channel TEXT NOT NULL, direction TEXT NOT NULL,
  summary TEXT NOT NULL);
CREATE TABLE builds (
  build_id INTEGER PRIMARY KEY, build_date TEXT NOT NULL, line_id TEXT NOT NULL, slot INTEGER NOT NULL,
  order_no TEXT NOT NULL, model_code TEXT NOT NULL, dealer_id INTEGER, paint TEXT NOT NULL DEFAULT 'STD');
CREATE TABLE quotes (
  quote_id INTEGER PRIMARY KEY, quote_no TEXT UNIQUE NOT NULL, dealer_id INTEGER REFERENCES dealers,
  model_code TEXT REFERENCES models, qty INTEGER NOT NULL, paint TEXT NOT NULL DEFAULT 'STD',
  cold_storage INTEGER NOT NULL DEFAULT 0, week_start TEXT NOT NULL, probability REAL NOT NULL, note TEXT);
CREATE TABLE ai_assignments (
  schedule_id INTEGER, line_id TEXT, build_date TEXT, slot INTEGER, order_id INTEGER, forecast_model TEXT);
CREATE TABLE pending_edits (
  edit_id INTEGER PRIMARY KEY, schedule_id INTEGER NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('swap','insert','place','remove','hold')),
  a TEXT, b TEXT NOT NULL, order_id INTEGER, reason TEXT NOT NULL DEFAULT '', label TEXT NOT NULL,
  user_id INTEGER, created_at TEXT NOT NULL, model_code TEXT);
CREATE TABLE forecast_changes (
  change_id INTEGER PRIMARY KEY, model_code TEXT NOT NULL, source TEXT NOT NULL,
  plan_before INTEGER NOT NULL, plan_after INTEGER NOT NULL, window_before INTEGER NOT NULL, window_after INTEGER NOT NULL,
  user_id INTEGER, created_at TEXT NOT NULL, applied_schedule_id INTEGER, applied_at TEXT);
CREATE TABLE audit (
  audit_id INTEGER PRIMARY KEY, ts TEXT NOT NULL, user_id INTEGER, username TEXT, role TEXT,
  action TEXT NOT NULL, target TEXT, detail TEXT);
"""


def path():
    return os.environ.get("PRODTOGO_DB", "prodtogo.db")


def connect(db_path=None):
    conn = sqlite3.connect(db_path or path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def audit(conn, user, action, target="", detail=""):
    conn.execute(
        "INSERT INTO audit (ts, user_id, username, role, action, target, detail) VALUES (?,?,?,?,?,?,?)",
        (now(), user["user_id"] if user else None, user["username"] if user else "system",
         user["role"] if user else "system", action, target, detail))


def integration_event(conn, channel, direction, summary):
    conn.execute("INSERT INTO integration_events (ts, channel, direction, summary) VALUES (?,?,?,?)",
                 (now(), channel, direction, summary))


def params(schedule):
    return json.loads(schedule["params"] or "{}")
