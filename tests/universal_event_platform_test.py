#!/usr/bin/env python3

from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "core", ROOT / "database", ROOT / "dashboard", ROOT / "agents" / "linux" / "runtime"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from agent_heartbeat_api import record_agent_heartbeat
from backend import DatabaseConfig
from backend_factory import create_backend
from event_platform import EventValidationError, normalize_event, runtime_event_to_universal
from runtime_events import acknowledge_runtime_events, emit_runtime_event, read_runtime_events
from universal_event_repository import ROUTINE_RECONCILE_EVENT_TYPES, UniversalEventRepository


class UniversalEventContractTest(unittest.TestCase):
    def test_normalizes_canonical_envelope(self):
        event = normalize_event({
            "event_type": "instance_started",
            "source": "controller.test",
            "severity": "INFO",
            "data": {"value": 1},
        })
        self.assertEqual(event["kind"], "CapivaraUniversalEvent")
        self.assertEqual(event["event_type"], "INSTANCE_STARTED")
        self.assertEqual(event["severity"], "info")
        self.assertEqual(event["data"], {"value": 1})
        self.assertTrue(event["event_id"])

    def test_rejects_invalid_event_type_and_severity(self):
        with self.assertRaises(EventValidationError):
            normalize_event({"event_type": "bad type", "source": "test"})
        with self.assertRaises(EventValidationError):
            normalize_event({"event_type": "VALID_TYPE", "source": "test", "severity": "fatal"})

    def test_binds_canonical_runtime_event_to_authenticated_agent(self):
        raw = {
            "schema_version": 1,
            "kind": "CapivaraRuntimeEvent",
            "event_id": "runtime-event-1",
            "event_type": "INSTANCE_DRIFT_DETECTED",
            "occurred_at": "2026-08-21T12:00:00Z",
            "agent_id": "agent-c1",
            "instance_id": "instance-c1",
            "data": {"reason": "stopped"},
        }
        event = runtime_event_to_universal(raw, authenticated_agent_id="agent-c1")
        self.assertEqual(event["event_id"], "runtime-event-1")
        self.assertEqual(event["source"], "agent.runtime")
        self.assertEqual(event["event_type"], "INSTANCE_DRIFT_DETECTED")

    def test_runtime_event_rejects_noncanonical_record(self):
        with self.assertRaises(EventValidationError):
            runtime_event_to_universal({
                "kind": "CapivaraEvent",
                "type": "INSTANCE_DRIFT_DETECTED",
                "agent_id": "agent-c1",
            }, authenticated_agent_id="agent-c1")


class UniversalEventRepositoryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend = create_backend(DatabaseConfig(
            driver="sqlite",
            database=str(Path(self.temp.name) / "capivara.db"),
        ))
        self.backend.initialize()
        self.customer_id = 1
        with self.backend.transaction() as connection:
            connection.execute(
                "INSERT INTO nodes(id,name,role,status) VALUES (?,?,?,?)",
                ("controller-node-c1", "Controller Node", "controller", "active"),
            )
            connection.execute(
                "INSERT INTO nodes(id,name,role,status) VALUES (?,?,?,?)",
                ("agent-node-c1", "Agent Node", "agent", "active"),
            )
            connection.execute(
                "INSERT INTO nodes(id,name,role,status) VALUES (?,?,?,?)",
                ("agent-node-other", "Other Agent Node", "agent", "active"),
            )
            connection.execute(
                "INSERT INTO controllers(id,node_id,name,status) VALUES (?,?,?,?)",
                ("controller-c1", "controller-node-c1", "C1", "active"),
            )
            connection.execute(
                "INSERT INTO agents(id,controller_id,node_id,name,status) VALUES (?,?,?,?,?)",
                ("agent-c1", "controller-c1", "agent-node-c1", "Agent", "active"),
            )
            connection.execute(
                "INSERT INTO agents(id,controller_id,node_id,name,status) VALUES (?,?,?,?,?)",
                ("agent-other", "controller-c1", "agent-node-other", "Other", "active"),
            )
            connection.execute(
                "INSERT INTO customers(id,controller_id,name,status) VALUES (?,?,?,?)",
                (self.customer_id, "controller-c1", "Customer", "active"),
            )
            connection.execute(
                "INSERT INTO instances(id,node_id,game_id,runtime_id,name,status,controller_id,agent_id,customer_id) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("instance-c1", "agent-node-c1", "minecraft", "minecraft.bedrock.vanilla", "C1", "online", "controller-c1", "agent-c1", self.customer_id),
            )
        self.repo = UniversalEventRepository(self.backend)
        self.repo.initialize()

    def tearDown(self):
        self.backend.close()
        self.temp.cleanup()

    def runtime_event(self, event_id="event-c1", **extra):
        value = {
            "schema_version": 1,
            "kind": "CapivaraRuntimeEvent",
            "event_id": event_id,
            "event_type": "INSTANCE_RECOVERED",
            "occurred_at": "2026-08-21T12:01:00Z",
            "agent_id": "agent-c1",
            "instance_id": "instance-c1",
            "data": {"attempt": 1},
        }
        value.update(extra)
        return value

    def test_permission_reports_are_deduplicated_and_admin_scoped(self):
        from datetime import datetime, timedelta, timezone
        from permission_reporting import permission_overview, record_permission_report
        from monitor.alert_engine import DatabaseAlertEngine

        report = {
            "policy_version": 1,
            "scope": "standalone-linux:legacy-backup-create-locks",
            "status": "divergent",
            "complete": True,
            "observed_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
            "findings": [{
                "code": "backup_lock_identity_mismatch",
                "resource": "backup-create-locks/instance-c1.lock",
                "observed": {"uid": 0, "mode": "0600", "secret": "must-not-leave"},
                "expected": {"uid": 995, "mode": "0600"},
            }],
        }
        engine = DatabaseAlertEngine(self.backend)
        engine._initialize_cursor()
        self.assertTrue(record_permission_report(self.backend, "agent-c1", report))
        self.assertFalse(record_permission_report(self.backend, "agent-c1", report))
        events = engine._events(10)
        self.assertEqual(len(events), 1)
        self.assertEqual(engine.evaluate(events[0])["action"], "OPEN")
        self.assertEqual(engine.evaluate(events[0])["action"], "UNCHANGED")
        untrusted = dict(events[0], source="agent.runtime")
        self.assertIsNone(engine.evaluate(untrusted))
        with self.assertRaises(PermissionError):
            permission_overview(self.backend, {"role": "customer"})
        overview = permission_overview(self.backend, {"role": "admin"})
        agent = next(item for item in overview["agents"] if item["id"] == "agent-c1")
        self.assertEqual(agent["status"], "unknown")
        self.assertNotIn("secret", agent["report"]["findings"][0]["observed"])
        self.assertEqual(agent["report"]["findings"][0]["occurrences"], 1)

        recovered = dict(report, status="consistent", findings=[],
                         observed_at=datetime.now(timezone.utc).isoformat(),
                         validated_repairs=["backup-create-locks/instance-c1.lock"])
        self.assertTrue(record_permission_report(self.backend, "agent-c1", recovered))
        recovery = next(item for item in engine._events(10)
                        if item["event_type"] == "PERMISSION_POLICY_RECOVERY")
        self.assertEqual(engine.evaluate(recovery)["state"], "RESOLVED")

    def test_permission_alert_payload_with_disposable_notification_channels(self):
        import os
        from pathlib import Path
        import subprocess
        import tempfile
        from datetime import datetime, timezone
        from permission_reporting import _permission_events, normalize_permission_report

        report = normalize_permission_report({
            "policy_version": 1, "scope": "standalone-linux:protected-backup-lock",
            "observed_at": datetime.now(timezone.utc).isoformat(), "status": "divergent",
            "findings": [{"code": "protected_backup_lock_unavailable", "resource": "standalone-backup.lock"}],
        })
        event, = _permission_events("agent-c1", report)
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp)
            curl = fixture / "curl"
            curl.write_text(
                '#!/bin/bash\nprintf "%s\\n" "$@" >> "$CAP_TEST_TRANSPORT"\nprintf 204\n',
                encoding="utf-8",
            )
            curl.chmod(0o700)
            log = fixture / "transport.log"
            root = Path(__file__).resolve().parents[1]
            import json
            payload = json.dumps(event["data"])
            environment = dict(os.environ, DSM_ROOT=str(root), PATH=f"{fixture}:{os.environ['PATH']}",
                               CAP_TEST_TRANSPORT=str(log), DISCORD_WEBHOOK="https://example.invalid/discord",
                               TELEGRAM_BOT_TOKEN="test-fixture", TELEGRAM_CHAT_ID="123")
            subprocess.run(
                ["bash", "-c", 'source "$DSM_ROOT/notification/notify.sh"; notify_dispatch "$1" "$2"',
                 "fixture", event["event_type"], payload],
                env=environment, check=True, timeout=10,
            )
            delivery = log.read_text(encoding="utf-8")
            self.assertIn("https://example.invalid/discord", delivery)
            self.assertIn("https://api.telegram.org/bottest-fixture/sendMessage", delivery)
            self.assertEqual(delivery.count("standalone-backup.lock"), 2)

    def test_permission_projection_and_events_rollback_together(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from permission_reporting import permission_overview, record_permission_report

        report = {
            "policy_version": 1, "scope": "hybrid-linux:protected-backup-lock",
            "status": "divergent", "complete": False,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "findings": [{"code": "protected_backup_lock_unavailable", "resource": "hybrid-backup.lock"}],
        }
        original = UniversalEventRepository.publish_batch
        def interrupted(repo, events, *, session):
            original(repo, events, session=session)
            raise RuntimeError("fault after event insert")

        with patch.object(UniversalEventRepository, "publish_batch", interrupted):
            with self.assertRaisesRegex(RuntimeError, "fault after event insert"):
                record_permission_report(self.backend, "agent-c1", report)
        agents = permission_overview(self.backend, {"role": "admin"})["agents"]
        self.assertIsNone(next(row for row in agents if row["id"] == "agent-c1")["report"])
        with self.backend.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM universal_events").fetchone()[0], 0)
        self.assertTrue(record_permission_report(self.backend, "agent-c1", report))

    def test_permission_audit_authorization_correlation_and_idempotency(self):
        from datetime import datetime, timedelta, timezone
        from uuid import uuid4
        from permission_reporting import (
            pending_permission_audit, permission_overview, record_permission_report, request_permission_audit,
        )

        report = {
            "policy_version": 1, "scope": "standalone-linux:legacy-backup-create-locks",
            "status": "consistent", "complete": True, "findings": [],
            "observed_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        }
        self.assertTrue(record_permission_report(self.backend, "agent-c1", report))
        request_id = str(uuid4())
        with self.assertRaises(PermissionError):
            request_permission_audit(self.backend, {"role": "controller"}, "agent-c1", request_id)
        actor = {"role": "admin", "username": "operator-fixture"}
        request = request_permission_audit(self.backend, actor, "agent-c1", request_id)
        self.assertEqual(request_permission_audit(self.backend, actor, "agent-c1", request_id), request)
        self.assertIsNone(pending_permission_audit(self.backend, "agent-other"))
        self.assertEqual(pending_permission_audit(self.backend, "agent-c1")["id"], request_id)
        updated = dict(report, observed_at=datetime.now(timezone.utc).isoformat())
        self.assertFalse(record_permission_report(self.backend, "agent-c1", updated, command_id=str(uuid4())))
        self.assertTrue(record_permission_report(self.backend, "agent-c1", updated, command_id=request_id))
        self.assertIsNone(pending_permission_audit(self.backend, "agent-c1"))
        agents = permission_overview(self.backend, actor)["agents"]
        history = next(row for row in agents if row["id"] == "agent-c1")["audit_history"]
        self.assertEqual([(item["status"], item["actor"]) for item in history],
                         [("completed", "operator-fixture")])

    def test_permission_batch_requires_correlated_preview_and_records_outcomes(self):
        from datetime import datetime, timedelta, timezone
        from uuid import uuid4
        from permission_reporting import (
            pending_permission_audit, permission_overview, record_permission_report, request_permission_audit,
        )

        admin = {"role": "admin", "id": "operator-fixture"}
        names = ["backup-create-locks/dayz.lock", "backup-create-locks/java.lock"]
        now = datetime.now(timezone.utc)
        report = {
            "policy_version": 1, "scope": "standalone-linux:legacy-backup-create-locks",
            "status": "divergent", "complete": True, "command_version": 1,
            "findings": [{"code": "backup_lock_identity_mismatch", "resource": name} for name in names],
            "observed_at": (now - timedelta(seconds=10)).isoformat(),
        }
        self.assertTrue(record_permission_report(self.backend, "agent-c1", report))
        preview, repair = str(uuid4()), str(uuid4())
        with self.assertRaises(ValueError):
            request_permission_audit(self.backend, admin, "agent-c1", repair,
                                     action="apply", resources=names, preview_id=preview)
        request_permission_audit(self.backend, admin, "agent-c1", preview, action="preview", resources=names)
        self.assertEqual(pending_permission_audit(self.backend, "agent-c1")["action"], "preview")
        simulated = dict(report, observed_at=now.isoformat(), command_results=[
            {"resource": names[0], "status": "eligible", "token": "1:2:3"},
            {"resource": names[1], "status": "blocked"},
        ])
        self.assertTrue(record_permission_report(self.backend, "agent-c1", simulated, command_id=preview))
        with self.assertRaises(ValueError):
            request_permission_audit(self.backend, admin, "agent-c1", repair,
                                     action="apply", resources=names, preview_id=preview)
        with self.assertRaises(ValueError):
            request_permission_audit(self.backend, {"role": "admin", "id": "other"}, "agent-c1", repair,
                                     action="apply", resources=names[:1], preview_id=preview)
        options = {"action": "apply", "resources": names[:1], "preview_id": preview}
        queued = request_permission_audit(self.backend, admin, "agent-c1", repair, **options)
        self.assertEqual(request_permission_audit(self.backend, admin, "agent-c1", repair, **options), queued)
        self.assertEqual(pending_permission_audit(self.backend, "agent-c1")["targets"],
                         [{"resource": names[0], "token": "1:2:3"}])
        applied = dict(report, observed_at=(now + timedelta(seconds=1)).isoformat(),
                       findings=report["findings"][1:], validated_repairs=names[:1],
                       command_results=[{"resource": names[0], "status": "validated"}])
        self.assertTrue(record_permission_report(self.backend, "agent-c1", applied, command_id=repair))
        history = next(row for row in permission_overview(self.backend, admin)["agents"]
                       if row["id"] == "agent-c1")["audit_history"]
        self.assertEqual(history[0]["results"], applied["command_results"])
        self.assertNotIn("token", history[1]["results"][0])
        events = UniversalEventRepository(self.backend).list_events()
        self.assertTrue(any(event["event_type"] == "PERMISSION_POLICY_RECOVERY" for event in events))

    def test_publish_is_idempotent_and_filterable(self):
        event = normalize_event({
            "event_id": "controller-event",
            "event_type": "PLACEMENT_SELECTED",
            "source": "controller.placement",
            "severity": "info",
            "instance_id": "instance-c1",
            "data": {"agent_id": "agent-c1"},
        })
        first = self.repo.publish(event)
        second = self.repo.publish(event)
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        rows = self.repo.list_events(event_type="PLACEMENT_SELECTED", instance_id="instance-c1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_id"], "controller-event")

    def test_agent_ingestion_is_idempotent_and_acks_duplicates(self):
        result1 = self.repo.ingest_agent_events("agent-c1", [self.runtime_event()])
        result2 = self.repo.ingest_agent_events("agent-c1", [self.runtime_event()])
        self.assertEqual(result1["created"], 1)
        self.assertEqual(result2["created"], 0)
        self.assertEqual(result2["accepted_event_ids"], ["event-c1"])
        self.assertEqual(len(self.repo.list_events(agent_id="agent-c1")), 1)

    def test_agent_ingestion_uses_one_transaction_for_large_batch(self):
        transaction_calls = []
        original_transaction = self.backend.transaction

        @contextmanager
        def counted_transaction():
            transaction_calls.append(True)
            with original_transaction() as connection:
                yield connection

        self.backend.transaction = counted_transaction
        events = [self.runtime_event(f"bulk-{index}") for index in range(1000)]
        result = self.repo.ingest_agent_events("agent-c1", events, max_events=1000)
        self.assertEqual(result["accepted"], 1000)
        self.assertEqual(result["created"], 1000)
        self.assertEqual(result["rejected"], 0)
        self.assertEqual(len(transaction_calls), 1)

        duplicate = self.repo.ingest_agent_events("agent-c1", events, max_events=1000)
        self.assertEqual(duplicate["accepted"], 1000)
        self.assertEqual(duplicate["created"], 0)
        self.assertEqual(len(transaction_calls), 2)

    def test_agent_ingestion_checks_instance_ownership_once_per_batch_instance(self):
        calls = []
        original = self.repo._instance_owned_by
        def counted(agent_id, instance_id):
            calls.append((agent_id, instance_id))
            return original(agent_id, instance_id)
        self.repo._instance_owned_by = counted
        events = [self.runtime_event(f"batch-{index}") for index in range(100)]
        result = self.repo.ingest_agent_events("agent-c1", events, max_events=100)
        self.assertEqual(result["accepted"], 100)
        self.assertEqual(result["created"], 100)
        self.assertEqual(calls, [("agent-c1", "instance-c1")])

    def test_agent_ingestion_rejects_identity_and_ownership_spoofing(self):
        wrong_agent = self.runtime_event("spoof-agent", agent_id="agent-other")
        wrong_instance = self.runtime_event("spoof-instance", instance_id="missing-instance")
        result = self.repo.ingest_agent_events("agent-c1", [wrong_agent, wrong_instance])
        self.assertEqual(result["accepted"], 0)
        self.assertEqual(result["rejected"], 2)

    def test_authenticated_heartbeat_ingests_and_returns_ack(self):
        event = self.runtime_event("heartbeat-event")
        result = record_agent_heartbeat("agent-c1", {
            "agent_id": "agent-c1",
            "hostname": "agent-host",
            "runtime_events": [event],
        }, backend=self.backend)
        self.assertEqual(result["events_accepted"], 1)
        self.assertEqual(result["events_created"], 1)
        self.assertEqual(result["accepted_event_ids"], ["heartbeat-event"])
        stored = self.repo.get("heartbeat-event")
        self.assertEqual(stored["source"], "agent.runtime")

    def test_routine_event_retention_is_dry_run_by_default_and_selective(self):
        for event_id, event_type, occurred_at in (
            ("routine-old-start", "INSTANCE_RECONCILE_STARTED", "2026-09-01T00:00:00Z"),
            ("routine-old-sync", "INSTANCE_RUNTIME_IN_SYNC", "2026-09-01T00:00:01Z"),
            ("routine-new", "INSTANCE_RECONCILE_COMPLETED", "2026-09-18T00:00:00Z"),
            ("security-old", "YARAX_SCAN_COMPLETED", "2026-09-01T00:00:02Z"),
        ):
            self.repo.publish({
                "event_id": event_id,
                "event_type": event_type,
                "occurred_at": occurred_at,
                "source": "test.retention",
                "instance_id": "instance-c1",
                "data": {},
            })

        preview = self.repo.prune_event_types_before(
            ROUTINE_RECONCILE_EVENT_TYPES,
            before="2026-09-10T00:00:00Z",
        )
        self.assertEqual(preview["matched"], 2)
        self.assertEqual(preview["deleted"], 0)
        self.assertFalse(preview["applied"])
        self.assertIsNotNone(self.repo.get("routine-old-start"))

        applied = self.repo.prune_event_types_before(
            ROUTINE_RECONCILE_EVENT_TYPES,
            before="2026-09-10T00:00:00Z",
            apply=True,
        )
        self.assertEqual(applied["matched"], 2)
        self.assertEqual(applied["deleted"], 2)
        self.assertIsNone(self.repo.get("routine-old-start"))
        self.assertIsNone(self.repo.get("routine-old-sync"))
        self.assertIsNotNone(self.repo.get("routine-new"))
        self.assertIsNotNone(self.repo.get("security-old"))

    def test_event_subject_survives_instance_deletion(self):
        self.repo.publish({
            "event_id": "deleted-subject-event",
            "event_type": "INSTANCE_REMOVED",
            "source": "controller.instance",
            "instance_id": "instance-c1",
            "data": {},
        })
        with self.backend.transaction() as connection:
            connection.execute("DELETE FROM instances WHERE id=?", ("instance-c1",))
        stored = self.repo.get("deleted-subject-event")
        self.assertEqual(stored["instance_id"], "instance-c1")


class AgentRuntimeEventQueueTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_read_runtime_events_supports_5000_event_backlog_window(self):
        for index in range(1200):
            emit_runtime_event(
                self.state,
                "INSTANCE_RECOVERED",
                instance_id="instance-one",
                agent_id="agent-one",
                data={"index": index},
            )
        queued = read_runtime_events(self.state, limit=5000)
        self.assertEqual(len(queued), 1200)
        self.assertEqual(queued[0]["data"]["index"], 0)
        self.assertEqual(queued[-1]["data"]["index"], 1199)

    def test_emit_read_and_ack_is_delivery_buffer_contract(self):
        one = emit_runtime_event(
            self.state,
            "INSTANCE_DRIFT_DETECTED",
            instance_id="instance-one",
            agent_id="agent-one",
            data={"observed_state": "stopped"},
            severity="warning",
        )
        two = emit_runtime_event(
            self.state,
            "INSTANCE_RECOVERED",
            instance_id="instance-one",
            agent_id="agent-one",
        )
        queued = read_runtime_events(self.state)
        self.assertEqual([item["event_id"] for item in queued], [one["event_id"], two["event_id"]])
        removed = acknowledge_runtime_events(self.state, [one["event_id"]])
        self.assertEqual(removed, 1)
        remaining = read_runtime_events(self.state)
        self.assertEqual([item["event_id"] for item in remaining], [two["event_id"]])


if __name__ == "__main__":
    unittest.main()
