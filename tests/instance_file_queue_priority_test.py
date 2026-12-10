"""Bounded priority for foreground file reads; no production database."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "database"))
try:
    from instance_file_repository import InstanceFileRepository, _select_file_command
finally:
    sys.path.pop(0)


def row(action, name, age=0, now=None):
    now = now or datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    return {"action": action, "command_id": name,
            "created_at": now - timedelta(seconds=age), "queue_now": now}


def test_fresh_usage_yields_to_interactive_read():
    rows = [row("usage", "a", 2), row("usage", "b", 1), row("list", "c")]
    assert _select_file_command(rows)["command_id"] == "c"


@pytest.mark.parametrize("action", ["write_text", "delete", "rename", "move", "extract", "download", "settings_surface"])
def test_no_overtaking_non_usage_barriers(action):
    rows = [row("usage", "a", 2), row(action, "b", 1), row("list", "c")]
    assert _select_file_command(rows)["command_id"] == "a"
    assert _select_file_command(rows[1:])["command_id"] == "b"


@pytest.mark.parametrize("age", [30, 31, 3600, -1])
def test_old_or_future_usage_is_not_deferred(age):
    rows = [row("usage", "a", age), row("read_text", "b")]
    assert _select_file_command(rows)["command_id"] == "a"


def test_lookahead_and_bad_clock():
    rows = [row("usage", str(i), 1) for i in range(8)] + [row("list", "outside")]
    assert _select_file_command(rows)["command_id"] == "0"
    rows = [row("usage", "a", 1), row("list", "b")]
    rows[0]["queue_now"] = "invalid"
    assert _select_file_command(rows)["command_id"] == "a"
    assert _select_file_command([]) is None


class SQLiteFixture:
    name = "sqlite"

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE instance_file_commands (
          command_id TEXT PRIMARY KEY, agent_id TEXT, instance_id TEXT,
          action TEXT, path TEXT, target_path TEXT, payload_json TEXT,
          policy_json TEXT, status TEXT, result_json TEXT, created_at TEXT,
          delivered_at TEXT, updated_at TEXT)""")

    @contextmanager
    def connect(self):
        yield self.db

    @contextmanager
    def transaction(self):
        with self.db:
            yield self.db

    def add(self, name, action, age, agent="agent-a"):
        stamp = (datetime.now(timezone.utc)-timedelta(seconds=age)).isoformat(timespec="milliseconds").replace("+00:00","Z")
        self.db.execute("INSERT INTO instance_file_commands VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (name,agent,"instance-a",action,"profiles",None,"{}","{}","queued",None,stamp,None,stamp))
        self.db.commit()


def test_repository_dispatch_preserves_agent_scope_and_aging():
    fixture = SQLiteFixture()
    try:
        fixture.add("usage", "usage", 5)
        fixture.add("list", "list", 1)
        fixture.add("other", "list", 2, "agent-b")
        repo = InstanceFileRepository(fixture)
        assert repo.command_for_agent("agent-a")["command_id"] == "list"
        assert repo.command_for_agent("agent-a")["command_id"] == "usage"
        assert repo.command_for_agent("agent-a") is None
        assert repo.command_for_agent("agent-b")["command_id"] == "other"
        fixture.add("aged", "usage", 60)
        fixture.add("fresh", "list", 1)
        assert repo.command_for_agent("agent-a")["command_id"] == "aged"
    finally:
        fixture.db.close()


def test_lost_claim_does_not_dispatch():
    fixture = SQLiteFixture()
    try:
        fixture.add("read", "list", 1)
        repo = InstanceFileRepository(fixture)
        from alert_repository import AlertSession
        original = AlertSession.execute

        class Lost:
            rowcount = 0

        def execute(session, sql, parameters=()):
            if sql.startswith("UPDATE instance_file_commands"):
                return Lost()
            return original(session, sql, parameters)

        with patch.object(AlertSession, "execute", execute):
            assert repo.command_for_agent("agent-a") is None
        assert repo.snapshot("read")["status"] == "queued"
    finally:
        fixture.db.close()
