"""SQLite transaction regressions for Controller interval startup binding."""
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "database"))
from dayz_interval_dispatch import authorize_interval_start, bind_interval_start_result, interval_policy
import dayz_interval_start_binding_test as binding_tests


class DayZIntervalDispatchTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.repo = SimpleNamespace(dialect=SimpleNamespace(placeholder="?"), backend=SimpleNamespace(name="sqlite"))
        self.db.executescript("""
            CREATE TABLE instances(id TEXT, agent_id TEXT, game_id TEXT);
            CREATE TABLE instance_maintenance_policy(instance_id TEXT, enabled INTEGER, schedule_mode TEXT, interval_seconds INTEGER, revision INTEGER);
            CREATE TABLE instance_maintenance_state(instance_id TEXT, active_run_id TEXT, next_due_at TEXT, last_error TEXT, updated_at TEXT);
            CREATE TABLE instance_maintenance_runs(run_id TEXT, instance_id TEXT, agent_id TEXT, status TEXT, start_command_id TEXT, event_json TEXT, created_at TEXT);
            CREATE TABLE agent_instance_commands(command_id TEXT, action TEXT, status TEXT, parameters_json TEXT, last_error TEXT, completed_at TEXT, updated_at TEXT, instance_id TEXT);
            CREATE TABLE native_restart_commands(command_id TEXT, instance_id TEXT, agent_id TEXT, strategy TEXT, status TEXT, due_at TEXT, requested_by TEXT, payload_json TEXT, result_json TEXT, updated_at TEXT);
        """)
        fixture = binding_tests.DayZIntervalStartBindingTest()
        self.policy, prep, self.start = fixture.fixture()
        self.now = (fixture.now + timedelta(minutes=2)).isoformat()
        self.old_due = prep["due_at"]
        self.start["created_at"] = (fixture.now - timedelta(seconds=1)).isoformat()
        self.start["parameters"] = {"native_interval_authorization": {
            "command_id": prep["command_id"], "due_at": prep["due_at"], "interval_policy": prep["payload"]}}
        self.db.execute("INSERT INTO instances VALUES ('i','a','dayz')")
        self.db.execute("INSERT INTO instance_maintenance_policy VALUES ('i',1,'interval',28800,7)")
        self.db.execute("INSERT INTO instance_maintenance_state VALUES ('i',NULL,?,NULL,NULL)", (self.old_due,))
        self.db.execute("INSERT INTO native_restart_commands VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                        (prep["command_id"], prep["instance_id"], prep["agent_id"], prep["strategy"], prep["status"],
                         prep["due_at"], "interval-bootstrap:s", json.dumps(prep["payload"]), json.dumps(prep["result"])))
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def bind(self, result=None):
        return bind_interval_start_result(self.repo, self.db, self.start, result or self.start["result"] | {"status": "completed"}, self.now)

    def due(self):
        return self.db.execute("SELECT next_due_at FROM instance_maintenance_state").fetchone()[0]

    def test_verified_start_reanchors_both_rows_and_keeps_original_receipt(self):
        with self.db:
            binding = self.bind()
        self.assertEqual(binding["effective_due_at"], "2026-12-31T00:01:00Z")
        self.assertEqual(self.due(), binding["effective_due_at"])
        row = self.db.execute("SELECT due_at,result_json FROM native_restart_commands").fetchone()
        receipt = json.loads(row["result_json"])
        self.assertEqual(row["due_at"], self.due())
        self.assertEqual(receipt["result"]["due_at"], self.old_due)
        self.assertEqual(receipt["controller_interval_binding"], binding)
        with self.db:
            self.assertIsNone(self.bind())
        self.assertEqual(self.due(), binding["effective_due_at"])

    def test_wrong_revision_or_missing_evidence_do_not_change_schedule(self):
        self.db.execute("UPDATE instance_maintenance_policy SET revision=8")
        self.assertIsNone(self.bind())
        self.assertEqual(self.due(), self.old_due)
        self.db.execute("UPDATE instance_maintenance_policy SET revision=7")
        result = deepcopy(self.start["result"])
        result["status"] = "completed"
        result["result"].pop("native_interval_start_proof")
        self.assertIsNone(self.bind(result))
        self.assertEqual(self.due(), self.old_due)

    def test_wrong_owner_or_active_run_rejected(self):
        self.db.execute("UPDATE instance_maintenance_state SET active_run_id='r'")
        self.assertIsNone(self.bind())
        self.db.execute("UPDATE instance_maintenance_state SET active_run_id=NULL")
        self.db.execute("UPDATE native_restart_commands SET requested_by='other'")
        self.assertIsNone(self.bind())
        self.assertEqual(self.due(), self.old_due)

    def test_transaction_rollback_preserves_original_due(self):
        with self.assertRaises(RuntimeError):
            with self.db:
                self.assertIsNotNone(self.bind())
                raise RuntimeError("simulated receipt write failure")
        self.assertEqual(self.due(), self.old_due)
        row = self.db.execute("SELECT due_at,result_json FROM native_restart_commands").fetchone()
        self.assertEqual(row["due_at"], self.old_due)
        self.assertNotIn("controller_interval_binding", json.loads(row["result_json"]))

    def test_manual_dispatch_uses_stable_customer_interval_and_unique_owner(self):
        created = datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc)
        policy = {**self.policy, "active_run_id": None}
        command = {"instance_id": "i", "agent_id": "a", "command_id": "s",
                   "created_at": created.isoformat(), "status": "queued", "parameters": None}
        calls = []
        class Native:
            def __init__(self, backend): pass
            def for_instance_due(self, iid, due):
                calls.append((iid, due))
                return None
            def enqueue(self, **kwargs):
                calls.append(kwargs)
        mod = SimpleNamespace(DayZNativeRestartRepository=Native,
                              DayZNativeRestartCommandConflict=RuntimeError)
        with patch.dict(sys.modules, {"dayz_native_restart_repository": mod}):
            for elapsed in (30, 60):
                self.assertFalse(authorize_interval_start(self.repo, command, policy, created+timedelta(seconds=elapsed)))
        self.assertEqual(calls[0][1], created + timedelta(minutes=480))
        self.assertEqual(calls[1]["interval_seconds"], 28800)
        self.assertEqual(calls[1]["policy_revision"], 7)
        self.assertEqual(calls[1]["requested_by"], "interval-bootstrap:s")
        self.assertEqual(calls[0], calls[2])

    def scheduled(self, *, marked=True):
        self.db.execute("UPDATE instance_maintenance_state SET active_run_id='r'")
        self.db.execute("UPDATE native_restart_commands SET requested_by='interval-maintenance:r'")
        event = {"native_restart": {"command_id": "p", "status": "completed", "due_at": self.old_due}}
        self.db.execute("INSERT INTO instance_maintenance_runs VALUES ('r','i','a','running',?,?,?)",
                        ("s" if marked else None, json.dumps(event), self.start["created_at"]))
        self.start["parameters"]["native_interval_run_id"] = "r"
        self.start["requested_by"] = "maintenance-worker"
        self.db.commit()

    def test_scheduled_binding_uses_exact_run_and_effective_due(self):
        self.scheduled()
        with self.db:
            binding = self.bind()
        self.assertEqual(binding["maintenance_run_id"], "r")
        self.assertEqual(binding["effective_due_at"], "2026-12-31T00:01:00Z")
        self.assertEqual(self.due(), binding["effective_due_at"])
        self.assertEqual(self.db.execute("SELECT active_run_id FROM instance_maintenance_state").fetchone()[0], "r")
        self.assertIsNone(self.bind())

    def test_scheduled_binding_rejects_unmarked_or_different_run(self):
        self.scheduled(marked=False)
        self.assertIsNone(self.bind())
        self.db.execute("UPDATE instance_maintenance_runs SET start_command_id='s'")
        self.start["parameters"]["native_interval_run_id"] = "other"
        self.assertIsNone(self.bind())
        self.assertEqual(self.due(), self.old_due)

    def test_scheduled_dispatch_waits_for_mark_and_persists_exact_preparation(self):
        self.scheduled(marked=False)
        self.db.execute("INSERT INTO agent_instance_commands VALUES ('s','start','queued',NULL,NULL,NULL,NULL,'i')")
        self.db.commit()

        @contextmanager
        def session(transaction=False):
            if transaction:
                with self.db:
                    yield self.db
            else:
                yield self.db

        def snapshot(sid):
            row=self.db.execute("SELECT * FROM agent_instance_commands WHERE command_id=?", (sid,)).fetchone()
            return {**dict(row), "parameters": json.loads(row["parameters_json"]) if row["parameters_json"] else None}
        self.repo.session = session
        self.repo.snapshot = snapshot
        db=self.db
        class Native:
            def __init__(self, backend): pass
            def snapshot(self, cid):
                row=dict(db.execute("SELECT * FROM native_restart_commands WHERE command_id=?", (cid,)).fetchone())
                return {**row, "payload": json.loads(row["payload_json"]), "result": json.loads(row["result_json"])}
            def enqueue(self, **kwargs):
                raise AssertionError("scheduled authorization must not issue another preparation")
        mod=SimpleNamespace(DayZNativeRestartRepository=Native, DayZNativeRestartCommandConflict=RuntimeError)
        command={**self.start, "status":"queued", "parameters":None}
        policy={**self.policy, "active_run_id":"r"}
        now=datetime.fromisoformat(self.now)
        with patch.dict(sys.modules, {"dayz_native_restart_repository":mod}):
            self.assertFalse(authorize_interval_start(self.repo,command,policy,now))
            self.db.execute("UPDATE instance_maintenance_runs SET start_command_id='s'")
            self.db.commit()
            self.assertTrue(authorize_interval_start(self.repo,command,policy,now))
            params=snapshot("s")["parameters"]
            self.assertEqual(params["native_interval_run_id"], "r")
            self.assertEqual(params["native_interval_authorization"], command["native_bootstrap"])
            redelivered={**command,"status":"delivered","parameters":params}
            self.assertTrue(authorize_interval_start(self.repo,redelivered,policy,now+timedelta(seconds=1)))
            self.assertEqual(redelivered["native_bootstrap"],command["native_bootstrap"])

    def test_invalid_interval_not_rounded(self):
        with self.assertRaises(ValueError):
            interval_policy({**self.policy, "interval_seconds": 28801})


if __name__ == "__main__":
    unittest.main()
