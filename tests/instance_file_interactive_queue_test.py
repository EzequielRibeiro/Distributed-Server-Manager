"""Opt-in interactive queue contract; no live Controller or Agent."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "database"))
from instance_file_repository import InstanceFileRepository
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents" / "common"))
from instance_file_interactive_exchange import exchange
from instance_file_interactive_client import exchange_once


class Fixture:
    name = "sqlite"

    def __init__(self, path):
        self.path = path
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE agents (id TEXT PRIMARY KEY);
                INSERT INTO agents VALUES ('agent-a'), ('agent-b');
                CREATE TABLE instance_file_commands (
                    command_id TEXT PRIMARY KEY, agent_id TEXT, instance_id TEXT,
                    action TEXT, path TEXT, target_path TEXT, payload_json TEXT,
                    policy_json TEXT, status TEXT, result_json TEXT,
                    last_error TEXT, created_at TEXT, delivered_at TEXT,
                    completed_at TEXT, updated_at TEXT
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def add(self, name, action, age=0, agent="agent-a", status="queued"):
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat().replace("+00:00", "Z")
        with self.transaction() as db:
            db.execute(
                "INSERT INTO instance_file_commands "
                "(command_id,agent_id,instance_id,action,path,payload_json,policy_json,status,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (name, agent, agent + "-instance", action, ".", "{}", "{}", status, stamp, stamp),
            )


def report(command, agent="agent-a", action="list"):
    return {"command_id": command, "instance_id": agent + "-instance", "action": action,
            "status": "completed", "result": {"entries": []}}


class InteractiveQueueTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.fixture = Fixture(Path(self.temp.name) / "fixture.db")
        self.repo = InstanceFileRepository(self.fixture)

    def tearDown(self):
        self.temp.cleanup()

    def claim(self, agent="agent-a", reads_only=True):
        return self.repo.command_for_interactive_agent(agent, reads_only=reads_only)

    def test_scoped_claim_replay_and_ack(self):
        self.fixture.add("a", "list", 3)
        self.fixture.add("b", "read_text", 1)
        self.fixture.add("foreign", "list", 10, "agent-b")
        first = self.claim()
        self.assertEqual(first["command_id"], "a")
        self.assertEqual(self.claim(), first)  # a lost response repeats the same ID
        self.assertEqual(self.claim("agent-b")["command_id"], "foreign")
        self.assertIsNone(self.claim("unknown"))
        receipt = self.repo.apply_interactive_result("agent-a", report("a"))
        self.assertEqual(receipt["status"], "completed")
        replay = self.repo.apply_interactive_result("agent-a", report("a"))
        self.assertEqual(replay["result"], receipt["result"])
        self.assertEqual(self.claim()["command_id"], "b")

    def test_mutation_is_a_barrier_on_both_paths(self):
        self.fixture.add("write", "write_text", 10)
        self.fixture.add("read", "list", 1)
        self.assertIsNone(self.claim())
        self.assertEqual(self.claim(reads_only=False)["command_id"], "write")
        self.assertIsNone(self.claim())
        self.assertIsNone(self.claim(reads_only=False))
        self.repo.apply_result("agent-a", report("write", action="write_text"))
        self.assertEqual(self.claim()["command_id"], "read")

    def test_fairness_and_read_delivery_barrier(self):
        self.fixture.add("usage", "usage", 5)
        self.fixture.add("read", "list", 1)
        self.assertEqual(self.claim()["command_id"], "read")
        self.assertEqual(self.claim(reads_only=False)["command_id"], "read")
        self.repo.apply_interactive_result("agent-a", report("read"))
        self.assertIsNone(self.claim())
        self.assertEqual(self.claim(reads_only=False)["command_id"], "usage")

    def test_aged_usage_prevents_read_ahead(self):
        self.fixture.add("aged", "usage", 60)
        self.fixture.add("read", "list", 1)
        self.assertIsNone(self.claim())
        self.assertEqual(self.claim(reads_only=False)["command_id"], "aged")

    def test_ambiguous_history_fails_closed(self):
        self.fixture.add("one", "list", 20, status="delivered")
        self.fixture.add("two", "read_text", 10, status="delivered")
        self.fixture.add("new", "list", 1)
        self.assertIsNone(self.claim())
        self.assertIsNone(self.claim(reads_only=False))

    def test_invalid_reports_cannot_finish_queued_or_foreign_commands(self):
        self.fixture.add("queued", "list")
        with self.assertRaises(ValueError):
            self.repo.apply_interactive_result("agent-a", report("queued"))
        self.claim()
        with self.assertRaises(PermissionError):
            self.repo.apply_interactive_result("agent-b", report("queued", "agent-b"))
        with self.assertRaises(PermissionError):
            self.repo.apply_interactive_result("agent-a", report("queued", action="read_text"))
        with self.assertRaises(ValueError):
            self.repo.apply_interactive_result("agent-a", report("queued", action="delete"))
        self.assertEqual(self.repo.snapshot("queued")["status"], "delivered")

    def test_parallel_claims_do_not_advance_to_next_id(self):
        self.fixture.add("first", "list", 10)
        self.fixture.add("second", "list", 1)
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(lambda _: self.claim(), range(4)))
        self.assertEqual({command["command_id"] for command in claims}, {"first"})
        self.assertEqual(self.repo.snapshot("second")["status"], "queued")

    def test_legacy_dispatch_still_works_without_negotiation(self):
        self.fixture.add("ordinary", "delete")
        self.assertEqual(self.repo.command_for_agent("agent-a")["command_id"], "ordinary")

    def test_end_to_end_exchange_retries_lost_ack_without_reexecution(self):
        self.fixture.add("read", "list")
        pending, executed = {}, []
        lose_ack = True

        def handle(config, command):
            self.assertEqual(config, {"agent_id": "agent-a"})
            executed.append(command["command_id"])
            result = report(command["command_id"])
            pending["result"] = result
            return result

        def post(payload):
            nonlocal lose_ack
            response = exchange(self.fixture, authenticated_agent_id="agent-a", payload=payload)
            if "report" in payload and lose_ack:
                lose_ack = False
                raise ConnectionError("lost result reply")
            return response

        def clear(command_id):
            self.assertEqual(pending["result"]["command_id"], command_id)
            pending.clear()

        def cycle():
            return exchange_once(config={"agent_id": "agent-a"}, post=post,
                                 handle_command=handle,
                                 read_result=lambda: pending.get("result"),
                                 clear_result=clear)
        with self.assertRaises(ConnectionError):
            cycle()
        self.assertEqual(executed, ["read"])
        self.assertEqual(self.repo.snapshot("read")["status"], "completed")
        self.assertIn("result", pending)
        self.assertEqual(cycle(), "idle")
        self.assertEqual(executed, ["read"])
        self.assertFalse(pending)

    def test_client_rejects_mutation_and_preserves_noninteractive_outbox(self):
        def forbidden(*args):
            self.fail("must not execute or clear")
        args = dict(config={}, handle_command=forbidden, clear_result=forbidden)
        self.assertEqual(exchange_once(**args, post=forbidden,
            read_result=lambda: {"action": "delete"}), "noninteractive_result_pending")
        with self.assertRaises(ValueError):
            exchange_once(**args, post=lambda payload: {"version": 1, "command": {"action": "delete"}},
                          read_result=lambda: None)

    def test_transport_rejects_bad_protocol_and_missing_identity(self):
        for payload in ({"version": True}, {"version": 2}, {"version": 1, "agent_id": "agent-b"},
                        {"version": 1, "accept_command": "false"}, {"version": 1, "report": []}):
            with self.assertRaises(ValueError):
                exchange(self.fixture, authenticated_agent_id="agent-a", payload=payload)
        with self.assertRaises(PermissionError):
            exchange(self.fixture, authenticated_agent_id="", payload={"version": 1})

    def test_client_does_not_clear_on_wrong_ack(self):
        pending = report("read")
        with self.assertRaises(ValueError):
            exchange_once(config={}, post=lambda payload: {"version": 1, "ack": {"command_id": "other", "status": "completed"}},
                          handle_command=lambda *_: self.fail("unexpected command"),
                          read_result=lambda: pending,
                          clear_result=lambda *_: self.fail("wrong ack cleared"))

if __name__ == "__main__":
    unittest.main()
