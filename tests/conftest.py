"""Test harness. Builds the synthetic database once per run, then gives every test a fresh copy.
Tests never touch prodtogo.db in the project folder."""
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PASSWORD = "test-password"
os.environ["PRODTOGO_TODAY"] = "2026-12-14"


@pytest.fixture(scope="session")
def template_db(tmp_path_factory):
    import build_db
    path = tmp_path_factory.mktemp("template") / "prodtogo.db"
    build_db.build(str(path), PASSWORD)
    return path


@pytest.fixture
def env(template_db, tmp_path, monkeypatch):
    path = tmp_path / "prodtogo.db"
    shutil.copy(template_db, path)
    monkeypatch.setenv("PRODTOGO_DB", str(path))
    return Env(path)


class Env:
    def __init__(self, path):
        self.path = path

    def conn(self):
        import db
        return db.connect(str(self.path))

    def client(self):
        import app
        app.app.config["TESTING"] = True
        return app.app.test_client()

    def login(self, username):
        c = self.client()
        r = c.post("/login", data={"username": username, "password": PASSWORD})
        assert r.status_code == 302 and "/login" not in r.headers["Location"], f"login failed for {username}"
        return c

    def user(self, username):
        return self.conn().execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()

    def one(self, sql, args=()):
        con = sqlite3.connect(self.path)
        try:
            row = con.execute(sql, args).fetchone()
            return row[0] if row else None
        finally:
            con.close()
