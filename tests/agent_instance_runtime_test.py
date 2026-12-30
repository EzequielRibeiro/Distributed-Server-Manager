#!/usr/bin/env python3

from __future__ import annotations

import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "database", ROOT / "dashboard", ROOT / "agents" / "linux" / "runtime"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import instance_runtime
from adapters.base import AdapterError, InstanceRuntimeAdapter
from adapters.systemd import SystemdAdapter, unit_for_instance
from agent_instance_runtime_repository import AgentInstanceRuntimeRepository
from agent_pairing_repository import AgentPairingRepository
from agent_remote_http import dispatch_enroll, dispatch_heartbeat
from backend import DatabaseConfig
from backend_factory import create_backend
from registry import installation_profile_identity
from registry_repository import RegistryRepository


class FakeAdapter(InstanceRuntimeAdapter):
    name = "fake"

    def status(self, instance):
        return {"adapter": self.name, "available": True, "active_state": "inactive", "running": False}

    def start(self, instance):
        return {"action": "start", "changed": True, "state": {"available": True, "active_state": "active", "running": True}}

    def stop(self, instance):
        return {"action": "stop", "changed": True, "state": {"available": True, "active_state": "inactive", "running": False}}

    def restart(self, instance):
        return {"action": "restart", "changed": True, "state": {"available": True, "active_state": "active", "running": True}}

    def doctor(self, instance):
        return {"adapter": self.name, "status": "healthy", "ready": True, "findings": []}


class AgentLocalInstanceRuntimeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = Path(self.temp.name)
        self.original_paths = (instance_runtime.STATE_DIR, instance_runtime.INSTANCE_DIR, instance_runtime.RESULT_DIR, instance_runtime.HISTORY_DIR)
        self.original_resolver = instance_runtime.resolve_adapter
        instance_runtime.STATE_DIR = self.state
        instance_runtime.INSTANCE_DIR = self.state / "instances"
        instance_runtime.RESULT_DIR = self.state / "instance-results"
        instance_runtime.HISTORY_DIR = self.state / "instance-command-history"
        self.config = {"agent_id": "agent-one"}

    def tearDown(self):
        instance_runtime.STATE_DIR, instance_runtime.INSTANCE_DIR, instance_runtime.RESULT_DIR, instance_runtime.HISTORY_DIR = self.original_paths
        instance_runtime.resolve_adapter = self.original_resolver
        self.temp.cleanup()

    def test_status_doctor_and_inventory_are_agent_owned(self):
        target = self.state / "serverfiles"; target.mkdir()
        instance_runtime.register_instance({
            "instance_id": "instance-one", "agent_id": "agent-one", "game_id": "generic-game",
            "environment_id": "generic.stable", "runtime_id": "runtime-one",
            "path": str(target), "observed_state": "stopped",
        })
        view = instance_runtime.status(self.config, "instance-one")
        self.assertTrue(view["path_exists"])
        self.assertEqual(view["scope"], "instance-local")
        doctor = instance_runtime.doctor(self.config, "instance-one")
        self.assertEqual(doctor["status"], "degraded")
        self.assertEqual(len(instance_runtime.inventory(self.config)), 1)

    def test_ownership_and_action_allowlist_are_enforced(self):
        instance_runtime.register_instance({"instance_id": "foreign", "agent_id": "agent-two"})
        with self.assertRaises(PermissionError):
            instance_runtime.status(self.config, "foreign")
        result = instance_runtime.handle_command(self.config, {"command_id": "cmd-shell", "instance_id": "foreign", "action": "shell"})
        self.assertEqual(result["status"], "failed")
        self.assertIn("unsupported instance action", result["error"])

    def test_command_is_idempotent_and_history_survives_ack(self):
        instance_runtime.register_instance({"instance_id": "instance-one", "agent_id": "agent-one"})
        command = {"command_id": "cmd-one", "instance_id": "instance-one", "action": "status"}
        first = instance_runtime.handle_command(self.config, command)
        second = instance_runtime.handle_command(self.config, command)
        self.assertEqual(first, second)
        self.assertIsNotNone(instance_runtime.read_result())
        instance_runtime.clear_result("cmd-one")
        self.assertIsNone(instance_runtime.read_result())
        self.assertTrue((instance_runtime.HISTORY_DIR / "cmd-one.json").is_file())

    def test_remove_is_idempotent_when_local_runtime_is_already_absent(self):
        result = instance_runtime.handle_command(self.config, {
            "command_id": "cmd-remove-absent", "instance_id": "already-gone", "action": "remove",
        })
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["result"]["already_absent"])
        self.assertFalse(result["result"]["operation"]["changed"])
        self.assertTrue(result["result"]["operation"]["idempotent"])

    def test_lifecycle_is_adapter_owned_and_idempotent_by_command_id(self):
        instance_runtime.resolve_adapter = lambda record: FakeAdapter()
        instance_runtime.register_instance({
            "instance_id": "instance-one", "agent_id": "agent-one", "runtime_id": "runtime-one", "adapter": "fake",
        })
        command = {"command_id": "cmd-start", "instance_id": "instance-one", "action": "start"}
        first = instance_runtime.handle_command(self.config, command)
        second = instance_runtime.handle_command(self.config, command)
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["result"]["observed_state"], "running")
        stored = instance_runtime.get_instance("instance-one")
        self.assertEqual(stored["desired_state"], "running")
        self.assertEqual(stored["observed_state"], "running")


class SystemdAdapterTest(unittest.TestCase):
    def test_unit_is_derived_only_from_instance_id(self):
        self.assertEqual(unit_for_instance({"instance_id": "srv-001", "unit": "ssh.service"}), "capivara-instance-srv-001.service")
        with self.assertRaises(AdapterError):
            unit_for_instance({"instance_id": "../../ssh"})

    def test_start_uses_only_derived_unit_and_validates_result(self):
        calls = []
        states = iter(["inactive", "active", "active"])

        def runner(command, timeout):
            calls.append((list(command), timeout))
            if command[1] == "show":
                active = next(states, "active")
                return 0, f"LoadState=loaded\nActiveState={active}\nSubState={'running' if active == 'active' else 'dead'}", ""
            return 0, "", ""

        result = SystemdAdapter(runner=runner).start({"instance_id": "srv-001"})
        self.assertTrue(result["changed"])
        self.assertEqual(calls[1][0], ["systemctl", "start", "capivara-instance-srv-001.service", "--no-pager"])
        self.assertEqual(calls[1][1], 30)

    def test_start_is_idempotent_when_already_running(self):
        def runner(command, timeout):
            return 0, "LoadState=loaded\nActiveState=active\nSubState=running", ""

        result = SystemdAdapter(runner=runner).start({"instance_id": "srv-001"})
        self.assertFalse(result["changed"])
        self.assertTrue(result["idempotent"])

    def test_start_detects_immediate_crash_during_settle_window(self):
        calls = []
        states = iter(["inactive", "active", "failed"])

        def runner(command, timeout):
            calls.append((list(command), timeout))
            if command[1] == "show":
                active = next(states)
                sub = "running" if active == "active" else "failed" if active == "failed" else "dead"
                return 0, f"LoadState=loaded\nActiveState={active}\nSubState={sub}", ""
            return 0, "", ""

        with patch("adapters.systemd.time.sleep", return_value=None), patch(
            "adapters.systemd.time.monotonic", side_effect=[0.0, 0.0, 3.0]
        ):
            with self.assertRaisesRegex(AdapterError, "startup settle window"):
                SystemdAdapter(runner=runner).start({"instance_id": "srv-001"})

    def test_stop_waits_longer_than_materialized_systemd_stop_budget(self):
        calls = []
        states = iter(["active", "inactive"])

        def runner(command, timeout):
            calls.append((list(command), timeout))
            if command[1] == "show":
                active = next(states)
                return 0, f"LoadState=loaded\nActiveState={active}\nSubState={'running' if active == 'active' else 'dead'}", ""
            return 0, "", ""

        result = SystemdAdapter(runner=runner).stop({"instance_id": "srv-001"})
        self.assertTrue(result["changed"])
        self.assertEqual(calls[1][0], ["systemctl", "stop", "capivara-instance-srv-001.service", "--no-pager"])
        self.assertGreater(calls[1][1], 60)

    def test_restart_uses_stop_capable_timeout_budget(self):
        calls = []
        states = iter(["active", "active", "active"])

        def runner(command, timeout):
            calls.append((list(command), timeout))
            if command[1] == "show":
                active = next(states, "active")
                return 0, f"LoadState=loaded\nActiveState={active}\nSubState=running", ""
            return 0, "", ""

        result = SystemdAdapter(runner=runner).restart({"instance_id": "srv-001"})
        self.assertTrue(result["changed"])
        self.assertEqual(calls[1][0], ["systemctl", "restart", "capivara-instance-srv-001.service", "--no-pager"])
        self.assertGreater(calls[1][1], 60)


class ControllerInstanceRuntimeQueueTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend = create_backend(DatabaseConfig(driver="sqlite", database=str(Path(self.temp.name) / "capivara.db")))
        self.backend.initialize()
        identity = installation_profile_identity(RegistryRepository(self.backend), profile="controller", hostname="instance-controller")
        issued = AgentPairingRepository(self.backend).issue_token(controller_id=str(identity["controller_id"]), ttl_seconds=300)
        status, enrolled = dispatch_enroll({
            "pairing_token": issued.token, "agent_id": "agent-instance", "node_id": "node-instance", "name": "Instance Agent",
            "fingerprint": "sha256:instance-agent", "hostname": "instance-agent", "os": "linux", "architecture": "x86_64",
        }, backend=self.backend)
        self.assertEqual(status, 201)
        self.controller_id = enrolled["controller_id"]
        self.headers = {
            "X-Capivara-Agent-Credential": enrolled["credential_id"],
            "X-Capivara-Agent-Secret": enrolled["credential_secret"],
            "X-Capivara-Agent-Fingerprint": "sha256:instance-agent",
        }
        status, _ = dispatch_heartbeat({"agent_id": "agent-instance"}, headers=self.headers, backend=self.backend)
        self.assertEqual(status, 200)
        with self.backend.transaction() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO customers(id,controller_id,name,status) VALUES (?,?,?,?)", (1, self.controller_id, "Customer", "active"))
            cur.execute(
                "INSERT INTO instances(id,node_id,game_id,name,status,controller_id,agent_id,customer_id) VALUES (?,?,?,?,?,?,?,?)",
                ("instance-one", "node-instance", "generic-game", "Instance One", "offline", self.controller_id, "agent-instance", 1),
            )
            cur.close()
        with self.backend.transaction() as conn:
            conn.execute(
                "INSERT INTO service_contracts(id,customer_id,game_id,status,instance_limit) VALUES (?,?,?,?,?)",
                ("contract-instance-one", 1, "generic-game", "active", 1),
            )
            conn.execute(
                "INSERT INTO instance_contracts(instance_id,contract_id) VALUES (?,?)",
                ("instance-one", "contract-instance-one"),
            )
        self.commands = AgentInstanceRuntimeRepository(self.backend); self.commands.initialize()

    def tearDown(self):
        self.backend.close(); self.temp.cleanup()

    def test_authenticated_heartbeat_delivers_and_acknowledges_lifecycle(self):
        created = self.commands.enqueue(agent_id="agent-instance", instance_id="instance-one", action="restart")
        status, delivered = dispatch_heartbeat({"agent_id": "agent-instance"}, headers=self.headers, backend=self.backend)
        self.assertEqual(status, 200)
        self.assertEqual(delivered["instance_command"]["command_id"], created["command_id"])
        self.assertEqual(delivered["instance_command"]["action"], "restart")
        status, completed = dispatch_heartbeat({
            "agent_id": "agent-instance",
            "instance_result": {"command_id": created["command_id"], "instance_id": "instance-one", "action": "restart", "status": "completed", "result": {"observed_state": "running"}},
        }, headers=self.headers, backend=self.backend)
        self.assertEqual(status, 200)
        self.assertEqual(completed["instance_state"]["status"], "completed")
        self.assertNotIn("instance_command", completed)

    def test_dayz_start_bootstrap_waits_for_authenticated_native_result(self):
        from maintenance_repository import MaintenanceRepository
        from datetime import datetime, timezone
        with self.backend.transaction() as connection:
            connection.execute("UPDATE instances SET game_id='dayz' WHERE id=?", ("instance-one",))
        MaintenanceRepository(self.backend).set_policy("instance-one", {
            "enabled": True, "schedule_mode": "interval",
            "interval_seconds": 28800, "warning_offsets_seconds": [],
            "broadcast_enabled": False,
        })
        start = self.commands.enqueue(
            agent_id="agent-instance", instance_id="instance-one", action="start",
            requested_by="customer-command",
        )
        status, first = dispatch_heartbeat(
            {"agent_id": "agent-instance"}, headers=self.headers, backend=self.backend,
        )
        self.assertEqual(status, 200)
        self.assertNotIn("instance_command", first)
        # Runtime queue is polled after the native queue in a heartbeat.
        # Its first poll enqueues preparation; the next heartbeat delivers it.
        status, second = dispatch_heartbeat(
            {"agent_id": "agent-instance"}, headers=self.headers, backend=self.backend,
        )
        self.assertEqual(status, 200)
        self.assertNotIn("instance_command", second)
        prepared = second["native_restart_command"]
        self.assertIsInstance(prepared, dict)
        self.assertEqual(prepared["instance_id"], "instance-one")
        self.assertEqual(prepared["game_id"], "dayz")

        status, second = dispatch_heartbeat({
            "agent_id": "agent-instance",
            "native_restart_result": {
                "command_id": prepared["command_id"], "instance_id": "instance-one",
                "status": "completed", "generated_at": datetime.now(timezone.utc).isoformat(), "result": {
                    "kind": "CapivaraDayZNativeRestartPrepared",
                    "materialized": True, "due_at": prepared["due_at"],
                    "deadline_minutes": 480,
                    "interval_policy": {key:prepared["payload"][key] for key in ("schedule_mode","interval_seconds","policy_revision")},
                },
            },
        }, headers=self.headers, backend=self.backend)
        self.assertEqual(status, 200)
        self.assertEqual(second["native_restart_state"]["status"], "completed")
        self.assertEqual(second["instance_command"]["command_id"], start["command_id"])
        self.assertEqual(second["instance_command"]["action"], "start")
        self.assertEqual(second["instance_command"]["native_bootstrap"]["command_id"], prepared["command_id"])
        self.assertEqual(second["instance_command"]["native_bootstrap"]["due_at"], prepared["due_at"])

    def test_result_flush_acknowledges_without_delivering_next_command(self):
        created = self.commands.enqueue(agent_id="agent-instance", instance_id="instance-one", action="restart")
        status, delivered = dispatch_heartbeat({"agent_id": "agent-instance"}, headers=self.headers, backend=self.backend)
        self.assertEqual(status, 200)
        self.assertEqual(delivered["instance_command"]["command_id"], created["command_id"])
        with patch.object(AgentInstanceRuntimeRepository, "command_for_agent", side_effect=AssertionError("result flush must not deliver commands")):
            status, completed = dispatch_heartbeat({
                "agent_id": "agent-instance",
                "result_flush": True,
                "instance_result": {"command_id": created["command_id"], "instance_id": "instance-one", "action": "restart", "status": "completed", "result": {"observed_state": "running"}},
            }, headers=self.headers, backend=self.backend)
        self.assertEqual(status, 200)
        self.assertEqual(completed["instance_state"]["status"], "completed")
        self.assertNotIn("instance_command", completed)

    def test_completed_lifecycle_reconciles_controller_instance_status(self):
        start = self.commands.enqueue(
            agent_id="agent-instance",
            instance_id="instance-one",
            action="start",
        )
        self.commands.apply_result("agent-instance", {
            "command_id": start["command_id"],
            "instance_id": "instance-one",
            "action": "start",
            "status": "completed",
            "result": {"observed_state": "running"},
        })
        with self.backend.connect() as conn:
            row = conn.execute(
                "SELECT status FROM instances WHERE id=?",
                ("instance-one",),
            ).fetchone()
        self.assertEqual(row["status"], "online")

        stop = self.commands.enqueue(
            agent_id="agent-instance",
            instance_id="instance-one",
            action="stop",
        )
        self.commands.apply_result("agent-instance", {
            "command_id": stop["command_id"],
            "instance_id": "instance-one",
            "action": "stop",
            "status": "completed",
            "result": {"observed_state": "stopped"},
        })
        with self.backend.connect() as conn:
            row = conn.execute(
                "SELECT status FROM instances WHERE id=?",
                ("instance-one",),
            ).fetchone()
        self.assertEqual(row["status"], "stopped")

    def test_failed_start_projects_failed_controller_status(self):
        start = self.commands.enqueue(
            agent_id="agent-instance",
            instance_id="instance-one",
            action="start",
        )
        self.commands.apply_result("agent-instance", {
            "command_id": start["command_id"],
            "instance_id": "instance-one",
            "action": "start",
            "status": "failed",
            "error": "runtime failed to start",
        })
        with self.backend.connect() as conn:
            row = conn.execute(
                "SELECT status FROM instances WHERE id=?",
                ("instance-one",),
            ).fetchone()
        self.assertEqual(row["status"], "failed")

    def test_completed_start_with_failed_observation_does_not_project_online(self):
        start = self.commands.enqueue(
            agent_id="agent-instance",
            instance_id="instance-one",
            action="start",
        )
        self.commands.apply_result("agent-instance", {
            "command_id": start["command_id"],
            "instance_id": "instance-one",
            "action": "start",
            "status": "completed",
            "result": {"observed_state": "failed"},
        })
        with self.backend.connect() as conn:
            row = conn.execute(
                "SELECT status FROM instances WHERE id=?",
                ("instance-one",),
            ).fetchone()
        self.assertEqual(row["status"], "failed")

    def test_completed_remove_after_agent_compensation_deletes_controller_record(self):
        created = self.commands.enqueue(agent_id="agent-instance", instance_id="instance-one", action="remove")
        completed = self.commands.apply_result("agent-instance", {
            "command_id": created["command_id"], "instance_id": "instance-one", "action": "remove",
            "status": "completed", "result": {"already_absent": True, "operation": {"changed": False, "idempotent": True}},
        })
        self.assertEqual(completed["status"], "completed")
        with self.backend.connect() as conn:
            row = conn.execute("SELECT id FROM instances WHERE id=?", ("instance-one",)).fetchone()
        self.assertIsNone(row)

    def test_controller_rejects_wrong_agent_ownership_and_unsafe_action(self):
        with self.assertRaises(ValueError):
            self.commands.enqueue(agent_id="agent-instance", instance_id="instance-one", action="shell")
        with self.assertRaises(ValueError):
            self.commands.enqueue(agent_id="missing-agent", instance_id="instance-one", action="status")

    def test_controller_rejects_result_metadata_mismatch(self):
        created = self.commands.enqueue(agent_id="agent-instance", instance_id="instance-one", action="doctor")
        with self.assertRaises(ValueError):
            self.commands.apply_result("agent-instance", {
                "command_id": created["command_id"], "instance_id": "another-instance", "action": "doctor",
                "status": "completed", "result": {"status": "healthy"},
            })
        with self.assertRaises(ValueError):
            self.commands.apply_result("agent-instance", {
                "command_id": created["command_id"], "instance_id": "instance-one", "action": "status",
                "status": "completed", "result": {"status": "healthy"},
            })
        self.assertEqual(self.commands.snapshot(created["command_id"])["status"], "queued")


if __name__ == "__main__":
    unittest.main()
