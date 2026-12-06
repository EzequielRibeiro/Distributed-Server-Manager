#!/usr/bin/env python3
"""Persistent Hybrid Agent worker regression tests."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
for item in (ROOT, ROOT / "database", ROOT / "dashboard" / "workers"):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backend import DatabaseConfig
from backend_factory import create_backend
from hybrid_agent_worker import (
    heartbeat_cycle,
    process_hybrid_backup_cycle,
    process_hybrid_configuration_cycle,
    process_hybrid_native_restart_cycle,
    process_hybrid_runtime_event_cycle,
    process_hybrid_minecraft_recovery_audit_cycle,
    _instance_runtime_module,
)
from infrastructure_role_cli import promote_local_controller
from registry import installation_profile_identity
from registry_repository import RegistryRepository


class HybridContentHoldTest(unittest.TestCase):
    def test_hold_filter_validates_ids_and_defaults_to_empty(self):
        import hybrid_agent_worker as worker
        with patch.dict("os.environ", {}, clear=False):
            from os import environ
            environ.pop("DSM_CONTENT_HOLD_INSTANCE_IDS", None)
            self.assertEqual(worker._held_content_instance_ids(), frozenset())
        with patch.dict("os.environ", {"DSM_CONTENT_HOLD_INSTANCE_IDS": "mc005, dayz01"}):
            self.assertEqual(worker._held_content_instance_ids(), frozenset({"mc005", "dayz01"}))
        with patch.dict("os.environ", {"DSM_CONTENT_HOLD_INSTANCE_IDS": "../unsafe"}):
            with self.assertRaises(RuntimeError):
                worker._held_content_instance_ids()

    def test_content_hold_filters_reports_and_commands_not_other_instances(self):
        import hybrid_agent_worker as worker
        previous = [{"instance_id": "mc005", "content_id": "parent"},
                    {"instance_id": "dayz01", "content_id": "map"}]
        desired = [{"instance_id": "mc005", "content_id": "mod"},
                   {"instance_id": "dayz01", "content_id": "map"}]
        client = Mock()
        client.content_state.return_value = previous
        client.apply_content_commands.return_value = [{"instance_id": "dayz01", "status": "applied"}]
        repository = Mock()
        repository.desired_for_agent.return_value = desired
        repository.record_agent_state.return_value = 1
        repository.serverpack_content_fence.return_value = (set(),set())
        with patch.dict("os.environ", {"DSM_CONTENT_HOLD_INSTANCE_IDS": "mc005"}), \
             patch.object(worker, "_hybrid_agent_config", return_value={"agent_id": "test"}), \
             patch.object(worker, "_content_client_module", return_value=client), \
             patch.object(worker, "ContentRepository", return_value=repository):
            outcome = worker.process_hybrid_content_cycle(None, Path("/tmp"), "test")
        self.assertEqual(outcome["commands"], 1)
        self.assertEqual(client.apply_content_commands.call_args.args[1], [desired[1]])
        self.assertEqual(repository.record_agent_state.call_args_list[0].args[1], [previous[1]])

    def test_reconcile_hold_uses_skip_set_and_preserves_other_instances(self):
        import hybrid_agent_worker as worker
        reconciler = Mock()
        reconciler.reconcile_all.return_value = [
            {"instance_id": "mc005", "status": "held"},
            {"instance_id": "dayz01", "status": "healthy"}]
        with patch.dict("os.environ", {"DSM_CONTENT_HOLD_INSTANCE_IDS": "mc005"}), \
             patch.object(worker, "_hybrid_agent_config", return_value={"agent_id": "test"}), \
             patch.object(worker, "_runtime_reconciler_module", return_value=reconciler), \
             patch.object(worker, "_prepare_hybrid_customer_files_access", return_value=None):
            result = worker.process_hybrid_instance_reconcile_cycle(Path("/tmp"), "test")
        self.assertEqual(result["healthy"], 1)
        self.assertEqual(reconciler.reconcile_all.call_args.kwargs["skip_instance_ids"], frozenset({"mc005"}))


class HybridAgentWorkerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "dsm"
        (self.root / "config").mkdir(parents=True)
        (self.root / "config" / "agent.conf").write_text(
            'AGENT_ID=""\nAGENT_STATUS="pending"\nDSM_NODE_ID=""\nDSM_NODE_ROLE="controller"\n',
            encoding="utf-8",
        )
        (self.root / "version").write_text("1.4.3\n", encoding="utf-8")
        self.backend = create_backend(
            DatabaseConfig(driver="sqlite", database=str(Path(self.temp.name) / "capivara.db"))
        )
        self.repository = RegistryRepository(self.backend)
        installation_profile_identity(
            self.repository,
            profile="controller",
            hostname="persistent-hybrid-host",
        )

    def tearDown(self):
        self.backend.close()
        self.temp.cleanup()

    def test_recovery_audit_is_nonfatal_when_agent_runtime_unavailable(self):
        with patch("hybrid_agent_worker._instance_runtime_module", side_effect=ImportError("unavailable")):
            state = process_hybrid_minecraft_recovery_audit_cycle(
                self.backend, self.root, "hybrid-test-agent",
            )
        self.assertEqual(state, {"status": "unavailable", "accepted": 0, "created": 0})

    def test_hybrid_recovery_audit_validated_path(self):
        state_dir = self.root / "runtime" / "hybrid-agent-state" / "instances"
        state_dir.mkdir(parents=True)
        (state_dir / "mc005.json").write_text("{}", encoding="utf-8")
        claim = {"instance_id": "mc005", "agent_id": "hybrid-agent",
                 "status": "recovered", "recovered_at": "2026-10-23T23:28:00Z"}
        _instance_runtime_module(self.root)
        with patch("runtime_operations.read_operation", return_value={}), \
             patch("minecraft_recovery_heartbeat_collector.collect_recovery_observations", return_value=[claim]) as collect, \
             patch("minecraft_recovery_heartbeat_claims.validated_heartbeat_recovery_claims", return_value=[claim]) as validate, \
             patch("minecraft_recovery_event_persistence.persist_recovery_claims", return_value={"accepted": 1, "created": 1}) as persist:
            result = process_hybrid_minecraft_recovery_audit_cycle(
                self.backend, self.root, "hybrid-agent",
            )
        self.assertEqual(result, {"status": "audited", "accepted": 1, "created": 1})
        self.assertEqual(collect.call_args.args[0], ["mc005"])
        self.assertEqual(validate.call_args.kwargs["authenticated_agent_id"], "hybrid-agent")
        persist.assert_called_once()

    def test_controller_node_is_inert(self):
        result = heartbeat_cycle(self.root, backend=self.backend)
        self.assertFalse(result["active"])
        self.assertEqual(result["reason"], "not_hybrid")

    def test_hybrid_backup_cycle_round_trips_state_and_commands(self):
        agent_id = "hybrid-backup-agent"
        config = {"agent_id": agent_id}
        previous = [
            {
                "command_id": "backup-old",
                "instance_id": "instance-1",
                "status": "completed",
            }
        ]
        commands = [
            {
                "command_id": "backup-new",
                "instance_id": "instance-1",
                "action": "create",
            }
        ]
        reports = [
            {
                "command_id": "backup-new",
                "instance_id": "instance-1",
                "action": "create",
                "status": "completed",
            }
        ]

        client = Mock()
        client.backup_state.return_value = previous
        client.apply_backup_commands.return_value = reports

        repository = Mock()
        repository.record_agent_state.side_effect = [1, 1]
        repository.commands_for_agent.return_value = commands

        with (
            patch(
                "hybrid_agent_worker._hybrid_agent_config",
                return_value=config,
            ),
            patch(
                "hybrid_agent_worker._backup_client_module",
                return_value=client,
            ),
            patch(
                "hybrid_agent_worker.BackupRepository",
                return_value=repository,
            ),
        ):
            result = process_hybrid_backup_cycle(
                self.backend,
                self.root,
                agent_id,
            )

        repository.initialize.assert_called_once_with()
        repository.record_agent_state.assert_any_call(agent_id, previous)
        repository.commands_for_agent.assert_called_once_with(agent_id, root=self.root)
        client.apply_backup_commands.assert_called_once_with(config, commands)
        repository.record_agent_state.assert_any_call(agent_id, reports)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reported"], 1)
        self.assertEqual(result["commands"], 1)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["failed"], 0)


    def test_hybrid_native_restart_cycle_materializes_and_acks_command(self):
        from types import SimpleNamespace

        agent_id = "hybrid-dayz-agent"
        command = {
            "command_id": "native-maint-001",
            "agent_id": agent_id,
            "instance_id": "dayz-001",
            "game_id": "dayz",
            "runtime_id": "dayz.stable",
            "strategy": "dayz-shutdown-messages",
            "due_at": "2026-09-23T21:00:00Z",
            "payload": {
                "schema_version": 1,
                "kind": "CapivaraDayZNativeRestart",
            },
        }
        report = {
            "command_id": command["command_id"],
            "instance_id": command["instance_id"],
            "status": "completed",
            "result": {
                "kind": "CapivaraDayZNativeRestartPrepared",
                "materialized": True,
            },
        }

        repository = Mock()
        repository.command_for_agent.return_value = command
        repository.apply_result.return_value = {
            **command,
            "status": "completed",
            "result": report,
        }
        client = SimpleNamespace(
            handle_command=Mock(return_value=report),
            clear_result=Mock(),
        )

        with (
            patch(
                "hybrid_agent_worker.NativeRestartRepository",
                return_value=repository,
            ),
            patch(
                "hybrid_agent_worker._hybrid_agent_config",
                return_value={"agent_id": agent_id},
            ),
            patch(
                "hybrid_agent_worker._instance_runtime_module",
                return_value=Mock(),
            ),
            patch.dict(sys.modules, {"native_restart_client": client}),
        ):
            result = process_hybrid_native_restart_cycle(
                self.backend,
                self.root,
                agent_id,
            )

        repository.initialize.assert_called_once_with()
        repository.command_for_agent.assert_called_once_with(agent_id)
        repository.mark_delivered.assert_called_once_with(command["command_id"])
        client.handle_command.assert_called_once_with(
            {"agent_id": agent_id},
            command,
        )
        repository.apply_result.assert_called_once_with(agent_id, report)
        client.clear_result.assert_called_once_with(command["command_id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["instance_id"], "dayz-001")
        self.assertEqual(result["strategy"], "dayz-shutdown-messages")

    def test_hybrid_native_restart_precedes_dayz_operation(self):
        import inspect
        from hybrid_agent_worker import heartbeat_cycle

        source = inspect.getsource(heartbeat_cycle)
        self.assertLess(
            source.index("process_hybrid_native_restart_cycle"),
            source.index("process_hybrid_dayz_operation_cycle"),
        )

    def test_port_backfill_failure_keeps_backup_and_safe_remove_alive(self):
        agent_id = "hybrid-degraded-agent"
        (self.root / "config" / "agent.conf").write_text(
            f'AGENT_ID="{agent_id}"\n'
            'AGENT_STATUS="active"\n'
            'DSM_NODE_ID="hybrid-node"\n'
            'DSM_NODE_ROLE="hybrid"\n',
            encoding="utf-8",
        )

        with (
            patch(
                "hybrid_agent_worker.reconcile_local_hybrid_runtime",
                side_effect=__import__(
                    "hybrid_runtime_port_backfill"
                ).HybridRuntimePortBackfillError("cannot relocate network block"),
            ),
            patch(
                "hybrid_agent_worker.process_hybrid_public_network_cycle",
                return_value={"public_ipv4": None},
            ),
            patch(
                "hybrid_agent_worker.process_hybrid_instance_runtime_cycle",
                return_value={"status": "completed", "action": "remove"},
            ) as runtime_cycle,
            patch(
                "hybrid_agent_worker.process_hybrid_instance_telemetry_cycle",
                return_value={"accepted": 0},
            ),
            patch(
                "hybrid_agent_worker.process_hybrid_instance_health_cycle",
                return_value={"healthy": 0, "applied": 0},
            ),
            patch(
                "hybrid_agent_worker.process_hybrid_backup_cycle",
                return_value={"status": "completed", "completed": 1, "failed": 0},
            ) as backup_cycle,
        ):
            result = heartbeat_cycle(self.root, backend=self.backend)

        self.assertTrue(result["active"])
        self.assertFalse(result["runtime_reconciled"])
        self.assertEqual(result["health_status"], "degraded")
        self.assertIn("cannot relocate network block", result["local_reconcile_error"])
        self.assertEqual(result["instance_reconcile"]["status"], "blocked")
        self.assertEqual(result["configuration"]["status"], "blocked")
        self.assertEqual(result["content"]["status"], "blocked")
        self.assertEqual(result["backup"]["completed"], 1)
        backup_cycle.assert_called_once_with(self.backend, self.root, agent_id)
        runtime_cycle.assert_called_once_with(
            self.backend,
            self.root,
            agent_id,
            allowed_actions={"stop", "remove"},
        )

    def test_degraded_runtime_cycle_does_not_deliver_unsafe_action(self):
        agent_id = "hybrid-degraded-agent"
        repository = Mock()
        repository.command_for_agent.return_value = {
            "command_id": "cmd-start",
            "instance_id": "instance-1",
            "action": "start",
        }

        with patch(
            "hybrid_agent_worker.AgentInstanceRuntimeRepository",
            return_value=repository,
        ):
            from hybrid_agent_worker import process_hybrid_instance_runtime_cycle
            result = process_hybrid_instance_runtime_cycle(
                self.backend,
                self.root,
                agent_id,
                allowed_actions={"stop", "remove"},
            )

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["action"], "start")
        repository.mark_delivered.assert_not_called()

    def test_hybrid_configuration_cycle_round_trips_state_and_commands(self):
        agent_id = "hybrid-configuration-agent"
        config = {"agent_id": agent_id}
        previous = [{
            "target_type": "instance",
            "target_id": "instance-1",
            "namespace": "capivara.instance.server-settings",
            "desired_revision": "1",
            "applied_revision": "1",
            "desired_checksum": "old",
            "applied_checksum": "old",
            "status": "applied",
        }]
        commands = [{
            "target_type": "instance",
            "target_id": "instance-1",
            "namespace": "capivara.instance.server-settings",
            "revision": "2",
            "checksum": "new",
            "value": {"settings": {"server_name": "Hybrid DayZ"}},
        }]
        reports = [{
            "target_type": "instance",
            "target_id": "instance-1",
            "namespace": "capivara.instance.server-settings",
            "desired_revision": "2",
            "applied_revision": "2",
            "desired_checksum": "new",
            "applied_checksum": "new",
            "status": "applied",
        }]

        client = Mock()
        client.configuration_state.return_value = previous
        client.apply_configuration_commands.return_value = reports
        repository = Mock()
        repository.record_agent_state.side_effect = [1, 1]
        repository.desired_for_agent.return_value = commands

        with (
            patch("hybrid_agent_worker._hybrid_agent_config", return_value=config),
            patch("hybrid_agent_worker._configuration_client_module", return_value=client),
            patch("hybrid_agent_worker.ConfigurationRepository", return_value=repository),
        ):
            result = process_hybrid_configuration_cycle(
                self.backend, self.root, agent_id
            )

        repository.initialize.assert_called_once_with()
        repository.record_agent_state.assert_any_call(agent_id, previous)
        repository.desired_for_agent.assert_called_once_with(agent_id)
        client.apply_configuration_commands.assert_called_once_with(commands)
        repository.record_agent_state.assert_any_call(agent_id, reports)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reported"], 1)
        self.assertEqual(result["commands"], 1)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["applied"], 1)
        self.assertEqual(result["failed"], 0)


    def test_hybrid_runtime_events_are_persisted_and_acknowledged(self):
        agent_id = "hybrid-events-agent"
        state = self.root / "runtime" / "hybrid-agent-state"
        events_dir = state / "events"
        events_dir.mkdir(parents=True, exist_ok=True)
        event_path = events_dir / "instance-runtime.jsonl"
        payload = {
            "schema_version": 1,
            "kind": "CapivaraRuntimeEvent",
            "event_id": "event-yarax-1",
            "event_type": "YARAX_SCAN_COMPLETED",
            "type": "YARAX_SCAN_COMPLETED",
            "producer": "instance-runtime",
            "source": "agent.runtime",
            "instance_id": "instance-yarax-1",
            "agent_id": agent_id,
            "severity": "critical",
            "occurred_at": "2026-09-19T14:43:16Z",
            "data": {
                "content_id": "eicar",
                "provider": "local",
                "game_id": "dayz",
                "result": "blocked",
                "duration_ms": 18,
                "engine_version": "1.20.0",
                "ruleset_version": "2026.09.18.1",
                "matches": [{"rule": "Capivara_EICAR_Test_File", "tags": ["block","malware","test"]}],
            },
        }
        event_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

        repository = Mock()
        repository.ingest_agent_events.return_value = {
            "accepted_event_ids": ["event-yarax-1"],
            "accepted": 1,
            "created": 1,
            "rejected": 0,
        }
        runtime_events = Mock()
        runtime_events.read_runtime_events_matching.return_value = [payload]
        runtime_events.read_runtime_events.side_effect = [[payload], []]
        runtime_events.acknowledge_runtime_events.return_value = 1

        with (
            patch("hybrid_agent_worker.UniversalEventRepository", return_value=repository),
            patch("hybrid_agent_worker._runtime_events_module", return_value=runtime_events),
        ):
            result = process_hybrid_runtime_event_cycle(
                self.backend,
                self.root,
                agent_id,
                batch_size=1000,
                max_batches=5,
            )

        repository.initialize.assert_called_once_with()
        repository.ingest_agent_events.assert_called_once_with(
            agent_id,
            [payload],
            max_events=1000,
        )
        runtime_events.acknowledge_runtime_events.assert_called_once_with(
            state,
            ["event-yarax-1"],
        )
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["rejected"], 0)
        self.assertEqual(result["acknowledged"], 1)

    def test_hybrid_runtime_event_backlog_is_compacted_once_per_window(self):
        agent_id = "hybrid-backlog-agent"
        state = self.root / "runtime" / "hybrid-agent-state"
        events = [{"event_id": f"event-{index}"} for index in range(2500)]
        repository = Mock()
        repository.ingest_agent_events.side_effect = [
            {"accepted_event_ids":[f"event-{index}" for index in range(0,1000)],"accepted":1000,"created":0,"rejected":0},
            {"accepted_event_ids":[f"event-{index}" for index in range(1000,2000)],"accepted":1000,"created":0,"rejected":0},
            {"accepted_event_ids":[f"event-{index}" for index in range(2000,2500)],"accepted":500,"created":500,"rejected":0},
        ]
        runtime_events = Mock()
        runtime_events.read_runtime_events_matching.return_value = []
        runtime_events.read_runtime_events.side_effect = [events, []]
        runtime_events.acknowledge_runtime_events.return_value = 2500

        with (
            patch("hybrid_agent_worker.UniversalEventRepository", return_value=repository),
            patch("hybrid_agent_worker._runtime_events_module", return_value=runtime_events),
        ):
            result = process_hybrid_runtime_event_cycle(
                self.backend,
                self.root,
                agent_id,
                batch_size=1000,
                max_batches=5,
            )

        self.assertEqual(repository.ingest_agent_events.call_count, 3)
        runtime_events.acknowledge_runtime_events.assert_called_once()
        acknowledged_ids = runtime_events.acknowledge_runtime_events.call_args.args[1]
        self.assertEqual(len(acknowledged_ids), 2500)
        self.assertEqual(result["accepted"], 2500)
        self.assertEqual(result["created"], 500)
        self.assertEqual(result["acknowledged"], 2500)

    def test_hybrid_runtime_events_prioritize_yarax_over_fifo_backlog(self):
        agent_id = "hybrid-priority-agent"
        state = self.root / "runtime" / "hybrid-agent-state"
        yara = {"event_id":"yara-1","event_type":"YARAX_SCAN_COMPLETED","instance_id":"instance-yara"}
        fifo = [{"event_id":f"fifo-{index}","event_type":"INSTANCE_RECOVERED","instance_id":"instance-yara"} for index in range(3)]
        repository = Mock()
        repository.ingest_agent_events.return_value = {
            "accepted_event_ids": ["yara-1","fifo-0","fifo-1","fifo-2"],
            "accepted": 4,
            "created": 4,
            "rejected": 0,
        }
        runtime_events = Mock()
        runtime_events.read_runtime_events_matching.return_value = [yara]
        runtime_events.read_runtime_events.side_effect = [fifo, []]
        runtime_events.acknowledge_runtime_events.return_value = 4

        with (
            patch("hybrid_agent_worker.UniversalEventRepository", return_value=repository),
            patch("hybrid_agent_worker._runtime_events_module", return_value=runtime_events),
        ):
            result = process_hybrid_runtime_event_cycle(
                self.backend,
                self.root,
                agent_id,
                batch_size=1000,
                max_batches=5,
            )

        submitted = repository.ingest_agent_events.call_args.args[1]
        self.assertEqual([item["event_id"] for item in submitted], ["yara-1","fifo-0","fifo-1","fifo-2"])
        runtime_events.read_runtime_events_matching.assert_called_once_with(
            state,
            event_types=("YARAX_SCAN_STARTED","YARAX_SCAN_COMPLETED","YARAX_SCAN_FAILED"),
            limit=200,
        )
        self.assertEqual(result["accepted"], 4)

    def test_hybrid_content_events_are_ingested_before_yarax_admin_exchange(self):
        import inspect
        from hybrid_agent_worker import heartbeat_cycle

        source = inspect.getsource(heartbeat_cycle)
        self.assertLess(
            source.index("process_hybrid_content_cycle"),
            source.index("process_hybrid_runtime_event_cycle"),
        )
        self.assertLess(
            source.index("process_hybrid_runtime_event_cycle"),
            source.index("process_hybrid_yarax_admin_cycle"),
        )

    def test_hybrid_configuration_precedes_runtime_commands_and_uses_hybrid_materializer(self):
        import inspect
        from hybrid_agent_worker import _instance_runtime_module, heartbeat_cycle

        heartbeat_source = inspect.getsource(heartbeat_cycle)
        self.assertLess(
            heartbeat_source.index("process_hybrid_configuration_cycle"),
            heartbeat_source.index("process_hybrid_instance_runtime_cycle"),
        )
        loader_source = inspect.getsource(_instance_runtime_module)
        self.assertIn("CAPIVARA_MATERIALIZER_UNIT_TEMPLATE", loader_source)
        self.assertIn("dsm-hybrid-agent-materialize@{instance_id}.service", loader_source)

    def test_promoted_hybrid_renews_runtime_heartbeat(self):
        transition = promote_local_controller(
            self.repository,
            node_id="persistent-hybrid-host",
        )
        config = self.root / "config" / "agent.conf"
        config.write_text(
            f'AGENT_ID="{transition["agent_id"]}"\n'
            'AGENT_STATUS="active"\n'
            'DSM_NODE_ID="persistent-hybrid-host"\n'
            'DSM_NODE_ROLE="hybrid"\n',
            encoding="utf-8",
        )
        original = config.read_bytes()
        config_inode = config.stat().st_ino
        inventory = {
            "hostname": "persistent-hybrid-host",
            "os_name": "linux",
            "architecture": "x86_64",
            "capivara_version": "1.4.3",
            "capabilities": {"native-linux": True, "steamcmd": True},
            "cpu": {"logical_cores": 4},
            "ram_total_bytes": 8 * 1024**3,
            "storage": {"root_free_bytes": 50 * 1024**3},
            "network": {"tcp_listen": [], "udp_listen": []},
        }
        with (
            patch("hybrid_local_reconciliation._default_inventory", return_value=inventory),
            patch.dict("os.environ", {"DSM_RUNTIME_SECRET_OUTBOX": str(self.root / "outbox")}),
        ):
            first = heartbeat_cycle(self.root, backend=self.backend)
            second = heartbeat_cycle(self.root, backend=self.backend)

        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(config.stat().st_ino, config_inode)
        self.assertEqual(first["instance_reconcile"]["status"], "completed")
        runtime_config = Path(first["runtime_config_path"])
        self.assertEqual(json.loads(runtime_config.read_bytes())["agent_id"], transition["agent_id"])
        self.assertEqual(runtime_config.stat().st_mode & 0o777, 0o600)
        self.assertTrue(first["active"])
        self.assertTrue(second["active"])
        self.assertEqual(second["health_status"], "online")
        self.assertEqual(second["agent_id"], transition["agent_id"])

        with self.repository.transaction() as session:
            row = session.execute(
                "SELECT health_status,last_seen FROM agent_runtime_inventory WHERE agent_id=?",
                (transition["agent_id"],),
            ).fetchone()
            agent_row = session.execute(
                "SELECT metadata_json FROM agents WHERE id=?",
                (transition["agent_id"],),
            ).fetchone()
        self.assertEqual(row["health_status"], "online")
        self.assertTrue(row["last_seen"])

        log_path = self.root / "runtime" / "hybrid-agent-state" / "agent-runtime.log"
        self.assertTrue(log_path.is_file())
        local_lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("hybrid heartbeat ok" in line for line in local_lines))
        self.assertTrue(any(transition["agent_id"] in line for line in local_lines))

        metadata = json.loads(agent_row["metadata_json"] or "{}")
        recent_logs = metadata.get("recent_logs") or []
        self.assertTrue(any("hybrid heartbeat ok" in line for line in recent_logs))
        self.assertTrue(any(transition["agent_id"] in line for line in recent_logs))
        self.assertEqual(second["published_log_lines"], len(recent_logs))

    def test_dashboard_worker_starts_persistent_worker(self):
        shell = (ROOT / "dashboard" / "workers" / "worker.sh").read_text(encoding="utf-8")
        self.assertIn("start_python_worker_with_env hybrid_agent_worker.py", shell)
        self.assertIn('"CAPIVARA_AGENT_MODE=hybrid"', shell)
        self.assertIn('"CAPIVARA_DSM_ROOT=${DSM_ROOT}"', shell)
        self.assertIn('env "$@" python3 "${WORKERS_DIR}/${WORKER}"', shell)

    def test_hybrid_health_cycle_persists_runtime_inventory(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from hybrid_agent_worker import process_hybrid_instance_health_cycle

        inventory = [
            {
                "instance_id": "instance-healthy",
                "health": "healthy",
                "desired_state": "running",
                "observed_state": "running",
                "reconcile_status": "healthy",
            },
            {
                "instance_id": "instance-degraded",
                "health": "degraded",
                "desired_state": "running",
                "observed_state": "failed",
                "reconcile_status": "degraded",
            },
        ]

        runtime_health = SimpleNamespace(
            health_inventory=lambda config: inventory
        )

        repository = Mock()
        repository.apply_inventory.return_value = [
            {
                "instance_id": "instance-healthy",
                "health": "healthy",
            },
            {
                "instance_id": "instance-degraded",
                "health": "degraded",
            },
        ]

        with (
            patch(
                "hybrid_agent_worker._hybrid_agent_config",
                return_value={"agent_id": "hybrid-agent"},
            ),
            patch(
                "hybrid_agent_worker._runtime_health_module",
                return_value=runtime_health,
            ),
            patch(
                "hybrid_agent_worker.AgentInstanceRuntimeHealthRepository",
                return_value=repository,
            ),
        ):
            result = process_hybrid_instance_health_cycle(
                self.backend,
                self.root,
                "hybrid-agent",
            )

        repository.initialize.assert_called_once_with()
        repository.apply_inventory.assert_called_once_with(
            "hybrid-agent",
            inventory,
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["samples"], 2)
        self.assertEqual(result["applied"], 2)
        self.assertEqual(result["healthy"], 1)
        self.assertEqual(result["degraded"], 1)

        # Fresh runtime health must be persisted before the backup
        # scheduler/command exchange runs in heartbeat_cycle.
        import inspect
        from hybrid_agent_worker import heartbeat_cycle

        source = inspect.getsource(heartbeat_cycle)
        self.assertLess(
            source.index("process_hybrid_instance_health_cycle"),
            source.index("process_hybrid_backup_cycle"),
        )



if __name__ == "__main__":
    unittest.main()
