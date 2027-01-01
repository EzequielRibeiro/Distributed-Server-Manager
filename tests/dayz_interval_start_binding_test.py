#!/usr/bin/env python3
"""Regression for interval preparation identity and actual startup anchoring."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from unittest.mock import patch
from types import SimpleNamespace
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "agents" / "common", ROOT / "database"):
    sys.path.insert(0, str(path))
from dayz_interval_start_binding import interval_start_binding
from dayz_native_preparation_guard import require_prepared_start, systemd_interval_start_proof
from dayz_messages import DayZMessagesError, DayZShutdownMessage, interval_policy_for_command, render_shutdown_messages_xml


class DayZIntervalStartBindingTest(unittest.TestCase):
    now = datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc)

    def fixture(self):
        policy = {"enabled": True, "schedule_mode": "interval", "interval_seconds": 28800, "revision": 7}
        typed = {"schedule_mode": "interval", "interval_seconds": 28800, "policy_revision": 7}
        due = (self.now + timedelta(minutes=125)).isoformat()
        prep = {"command_id": "p", "instance_id": "i", "agent_id": "a",
                "strategy": "dayz-shutdown-messages", "status": "completed", "due_at": due,
                "payload": typed, "result": {"command_id": "p", "instance_id": "i",
                "generated_at": self.now.isoformat(), "result": {
                    "kind": "CapivaraDayZNativeRestartPrepared", "materialized": True,
                    "interval_policy": typed, "deadline_minutes": 480, "due_at": due}}}
        operation = {"action": "start", "changed": True, "idempotent": False,
                     "state": {"available": True, "active_state": "active", "main_pid": 1069,
                               "invocation_id": "a" * 32, "boot_id": "b" * 32, "exec_main_pid": 1069, "main_start_monotonic_us": 5_000_000}}
        proof = systemd_interval_start_proof(
            {"command_id": "p", "due_at": due, "interval_policy": typed}, operation,
            start_requested_monotonic_us=4_000_000, observed_monotonic_us=7_000_000,
            observed_at=self.now + timedelta(seconds=62))
        start = {"command_id": "s", "action": "start", "instance_id": "i", "agent_id": "a",
                 "status": "completed", "result": {"command_id": "s", "instance_id": "i",
                    "generated_at": (self.now + timedelta(seconds=63)).isoformat(),
                    "result": {"kind": "CapivaraInstanceLifecycle", "observed_state": "running",
                               "adapter": "systemd", "operation": operation,
                               "native_interval_start_proof": proof}}}
        return policy, prep, start

    def test_actual_start_plus_480_not_previous_due(self):
        policy, prep, start = self.fixture()
        binding = interval_start_binding(policy, prep, start)
        self.assertEqual(binding["boot_id"], "b" * 32)
        self.assertEqual(binding["main_start_monotonic_us"], 5_000_000)
        self.assertEqual(binding["started_at"], "2026-12-30T16:01:00Z")
        self.assertEqual(binding["effective_due_at"], "2026-12-31T00:01:00Z")
        self.assertEqual(binding, interval_start_binding(policy, prep, start))

    def test_policy_change_and_wrong_deadline_rejected(self):
        policy, prep, start = self.fixture()
        for name, value in (("revision", 8), ("interval_seconds", 7200)):
            with self.subTest(name=name), self.assertRaises(ValueError):
                interval_start_binding({**policy, name: value}, prep, start)
        prep["result"]["result"]["deadline_minutes"] = 125
        with self.assertRaises(ValueError):
            interval_start_binding(policy, prep, start)

    def test_wrong_preparation_or_instance_rejected(self):
        policy, prep, start = self.fixture()
        for key in ("instance_id", "agent_id"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                interval_start_binding(policy, prep, {**start, key: "other"})
        start["result"]["result"]["native_interval_start_proof"]["preparation_command_id"] = "old"
        with self.assertRaises(ValueError):
            interval_start_binding(policy, prep, start)

    def test_stale_or_missing_start_evidence_rejected(self):
        policy, prep, start = self.fixture()
        for changed in ("missing", "idempotent", "stale", "identity"):
            candidate = deepcopy(start)
            payload = candidate["result"]["result"]
            if changed == "missing":
                payload.pop("native_interval_start_proof")
            elif changed == "idempotent":
                payload["operation"]["idempotent"] = True
            elif changed == "stale":
                payload["native_interval_start_proof"]["started_at"] = (self.now - timedelta(seconds=1)).isoformat()
            else:
                payload["operation"]["state"]["main_pid"] = 999
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                interval_start_binding(policy, prep, candidate)

    def test_systemd_old_or_idempotent_process_is_not_new_start(self):
        _, prep, start = self.fixture()
        op = start["result"]["result"]["operation"]
        req = {"command_id": "p", "due_at": prep["due_at"], "interval_policy": prep["payload"]}
        for candidate, lower in ((op, 6_000_000), ({**op, "idempotent": True}, 4_000_000)):
            self.assertIsNone(systemd_interval_start_proof(req, candidate,
                start_requested_monotonic_us=lower, observed_monotonic_us=7_000_000, observed_at=self.now))

    def test_local_start_guard_checks_policy_revision_and_xml(self):
        typed = {"schedule_mode": "interval", "interval_seconds": 28800, "policy_revision": 7}
        now = datetime.now(timezone.utc)
        due = (now + timedelta(hours=8)).isoformat()
        requirement = {"command_id": "p", "due_at": due, "interval_policy": typed}
        history = {"command_id": "p", "instance_id": "i", "status": "completed",
                   "generated_at": now.isoformat(), "result": {
                       "kind": "CapivaraDayZNativeRestartPrepared", "materialized": True,
                       "mission": "namalsk", "deadline_minutes": 480, "due_at": due,
                       "interval_policy": typed}}
        record = {"instance_id": "i"}
        with tempfile.TemporaryDirectory() as root:
            xml = Path(root) / "messages.xml"
            xml.write_text(render_shutdown_messages_xml(DayZShutdownMessage(480)))
            with patch("dayz_messages.native_restart_plan", return_value=SimpleNamespace(
                    mission="namalsk", messages_path=xml)):
                require_prepared_start(record, requirement, history)
                with self.assertRaises(RuntimeError):
                    require_prepared_start(record, {**requirement, "interval_policy": {**typed, "policy_revision": 8}}, history)
                with self.assertRaises(RuntimeError):
                    require_prepared_start(record, {k: v for k, v in requirement.items() if k != "interval_policy"}, history)
                xml.write_text(render_shutdown_messages_xml(DayZShutdownMessage(125)))
                with self.assertRaises(RuntimeError):
                    require_prepared_start(record, requirement, history)

    def test_missing_interval_or_invalid_revision_fail_closed(self):
        for payload in ({"schedule_mode": "interval"},
                        {"schedule_mode": "interval", "interval_seconds": 28800, "policy_revision": True}):
            with self.subTest(payload=payload), self.assertRaises(DayZMessagesError):
                interval_policy_for_command({"payload": payload})


if __name__ == "__main__":
    unittest.main()
