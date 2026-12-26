#!/usr/bin/env python3
from __future__ import annotations

import socket
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "agents" / "linux" / "runtime"
DASHBOARD = ROOT / "dashboard"
DATABASE = ROOT / "database"
for path in (RUNTIME, DASHBOARD, DATABASE):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import instance_telemetry as telemetry
from materializers import systemd as systemd_materializer
from customer_instance_workspace_service import CustomerInstanceWorkspaceService


class _FakeSocket:
    def __init__(self, responses):
        self.responses = list(responses)
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.timeout = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def settimeout(self, value):
        self.timeout = value

    def sendto(self, payload, address):
        self.sent.append((payload, address))
        return len(payload)

    def recvfrom(self, _size):
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response, ("127.0.0.1", 27016)


class _ContentPolicy:
    mods_allowed = False
    plugins_allowed = False
    modpacks_allowed = False
    datapacks_allowed = False
    workshop_allowed = False

    def as_dict(self):
        return {}


class InstanceRuntimeTelemetryTest(unittest.TestCase):
    @staticmethod
    def _a2s_info_payload(players=7, players_max=60):
        return (
            b"\xff\xff\xff\xffI"
            + bytes([17])
            + b"Capivara DayZ\x00chernarusplus\x00dayz\x00DayZ\x00"
            + (1234).to_bytes(2, "little")
            + bytes([players, players_max, 0])
        )

    def test_systemd_unit_enables_ip_accounting(self):
        spec = {
            "instance_id": "dayz-001",
            "agent_id": "agent-001",
            "runtime_id": "runtime-001",
            "user": "capivara-instance",
            "executable": "/opt/dayz/DayZServer",
            "arguments": [],
            "working_directory": "/opt/dayz",
            "instance_state_root": "/var/lib/capivara-instances/dayz-001",
        }
        rendered = systemd_materializer.render_unit(spec)
        self.assertIn("\nIPAccounting=yes\n", rendered)

    def test_systemd_resources_cover_whole_unit(self):
        completed = SimpleNamespace(
            returncode=0,
            stdout="CPUUsageNSec=2500000000\nMemoryCurrent=949792768\n",
        )
        with patch.object(telemetry.subprocess, "run", return_value=completed) as run:
            self.assertEqual(telemetry._systemd_resources("palworld-001"), (2500000000, 949792768))
        command = run.call_args.args[0]
        self.assertIn("capivara-instance-palworld-001.service", command)
        self.assertIn("--property=CPUUsageNSec", command)
        self.assertIn("--property=MemoryCurrent", command)

    def test_unavailable_systemd_resources_are_unknown(self):
        completed = SimpleNamespace(
            returncode=0,
            stdout="CPUUsageNSec=[not set]\nMemoryCurrent=\n",
        )
        with patch.object(telemetry.subprocess, "run", return_value=completed):
            self.assertEqual(telemetry._systemd_resources("palworld-001"), (None, None))

    def test_systemd_cpu_percent_uses_unit_counter_delta(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(telemetry, "SAMPLE_STATE_DIR", Path(directory)):
            with patch.object(telemetry.time, "monotonic", side_effect=[100.0, 102.0]):
                self.assertIsNone(telemetry._systemd_cpu_percent("palworld-001", 1_000_000_000))
                self.assertEqual(telemetry._systemd_cpu_percent("palworld-001", 1_500_000_000), 25.0)

    def test_systemd_network_returns_instance_counters(self):
        completed = SimpleNamespace(
            returncode=0,
            stdout="IPIngressBytes=123456\nIPEgressBytes=654321\n",
        )
        with patch.object(telemetry.subprocess, "run", return_value=completed) as run:
            self.assertEqual(telemetry._systemd_network("dayz-001"), (123456, 654321))
        command = run.call_args.args[0]
        self.assertIn("capivara-instance-dayz-001.service", command)
        self.assertIn("--property=IPIngressBytes", command)
        self.assertIn("--property=IPEgressBytes", command)

    def test_unavailable_systemd_network_is_unknown_not_zero(self):
        completed = SimpleNamespace(
            returncode=0,
            stdout="IPIngressBytes=[not set]\nIPEgressBytes=\n",
        )
        with patch.object(telemetry.subprocess, "run", return_value=completed):
            self.assertEqual(telemetry._systemd_network("dayz-001"), (None, None))

    def test_dayz_uses_reserved_steam_query_port(self):
        record = {"ports": {"steam_query": {"port": 27123, "protocol": "udp"}}}
        with patch.object(
            telemetry,
            "_a2s_info",
            return_value={"players_online": 5, "players_max": 60},
        ) as query:
            result = telemetry._dayz_query(record, {})
        self.assertEqual(result["players_online"], 5)
        query.assert_called_once_with("127.0.0.1", 27123, 2)

    def test_native_a2s_info_parses_players(self):
        fake = _FakeSocket([self._a2s_info_payload(players=11, players_max=64)])
        with patch.object(telemetry.socket, "socket", return_value=fake):
            result = telemetry._a2s_info("127.0.0.1", 27016, 1)
        self.assertEqual(result["players_online"], 11)
        self.assertEqual(result["players_max"], 64)
        self.assertIsInstance(result["latency_ms"], float)
        self.assertEqual(fake.sent[0][0], telemetry._A2S_INFO_REQUEST)

    def test_native_a2s_info_handles_challenge(self):
        challenge = b"\x01\x02\x03\x04"
        fake = _FakeSocket([
            b"\xff\xff\xff\xffA" + challenge,
            self._a2s_info_payload(players=3, players_max=50),
        ])
        with patch.object(telemetry.socket, "socket", return_value=fake):
            result = telemetry._a2s_info("127.0.0.1", 27016, 1)
        self.assertEqual(result["players_online"], 3)
        self.assertEqual(len(fake.sent), 2)
        self.assertEqual(fake.sent[1][0], telemetry._A2S_INFO_REQUEST + challenge)

    @staticmethod
    def _bedrock_pong(players=4, players_max=20):
        motd = f"MCPE;Capivara Bedrock;999;1.21.100;{players};{players_max};123456;Bedrock level;Survival;1;19132;19133;".encode("utf-8")
        return (
            b"\x1c"
            + (123).to_bytes(8, "big")
            + (456).to_bytes(8, "big")
            + telemetry._RAKNET_MAGIC
            + len(motd).to_bytes(2, "big")
            + motd
        )

    def test_bedrock_uses_nethernet_signaling_port_when_available(self):
        record = {"ports": {"signaling": {"port": 24100, "protocol": "tcp"}}}
        with patch.object(
            telemetry,
            "_tcp_connect_latency",
            return_value={"latency_ms": 4.2},
        ) as query:
            result = telemetry._bedrock_query(record, {})
        self.assertEqual(result["latency_ms"], 4.2)
        query.assert_called_once_with("127.0.0.1", 24100, 2)

    def test_bedrock_falls_back_to_reserved_raknet_ipv4_port(self):
        record = {"ports": {"game_ipv4": {"port": 24100, "protocol": "udp"}}}
        with patch.object(
            telemetry,
            "_bedrock_ping",
            return_value={"players_online": 2, "players_max": 10, "latency_ms": 3.5},
        ) as query:
            result = telemetry._bedrock_query(record, {})
        self.assertEqual(result["players_online"], 2)
        self.assertEqual(result["latency_ms"], 3.5)
        query.assert_called_once_with("127.0.0.1", 24100, 2)

    def test_tcp_connect_latency_reports_round_trip(self):
        fake = _FakeSocket([])
        with patch.object(telemetry.socket, "create_connection", return_value=fake) as connect, patch.object(
            telemetry.time, "monotonic", side_effect=[20.0, 20.004]
        ):
            result = telemetry._tcp_connect_latency("127.0.0.1", 24006, 1)
        self.assertEqual(result["latency_ms"], 4.0)
        connect.assert_called_once_with(("127.0.0.1", 24006), timeout=1)

    def test_native_bedrock_ping_parses_players_and_latency(self):
        fake = _FakeSocket([self._bedrock_pong(players=6, players_max=30)])
        with patch.object(telemetry.socket, "socket", return_value=fake), patch.object(
            telemetry.time, "monotonic", side_effect=[9.5, 10.0, 10.012]
        ):
            result = telemetry._bedrock_ping("127.0.0.1", 19132, 1)
        self.assertEqual(result["players_online"], 6)
        self.assertEqual(result["players_max"], 30)
        self.assertEqual(result["latency_ms"], 12.0)
        self.assertEqual(fake.sent[0][1], ("127.0.0.1", 19132))
        self.assertEqual(fake.sent[0][0][0], 0x01)
        self.assertIn(telemetry._RAKNET_MAGIC, fake.sent[0][0])

    def test_native_bedrock_failure_is_unknown(self):
        malformed = _FakeSocket([b"not-raknet"])
        with patch.object(telemetry.socket, "socket", return_value=malformed):
            self.assertEqual(telemetry._bedrock_ping("127.0.0.1", 19132, 1), {})

    def test_native_a2s_failure_is_unknown(self):
        malformed = _FakeSocket([b"not-a2s"])
        with patch.object(telemetry.socket, "socket", return_value=malformed):
            self.assertEqual(telemetry._a2s_info("127.0.0.1", 27016, 1), {})
        timed_out = _FakeSocket([socket.timeout("timeout")])
        with patch.object(telemetry.socket, "socket", return_value=timed_out):
            self.assertEqual(telemetry._a2s_info("127.0.0.1", 27016, 1), {})

    def test_storage_zero_only_for_measurable_empty_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(telemetry._storage_used(directory), 0)
            Path(directory, "data.bin").write_bytes(b"abc")
            self.assertEqual(telemetry._storage_used(directory), 3)
            self.assertIsNone(telemetry._storage_used(directory, max_entries=0))
        self.assertIsNone(telemetry._storage_used("/path/that/does/not/exist"))
        self.assertIsNone(telemetry._storage_used(None))

    def test_collect_prefers_complete_state_root_for_storage_measurement(self):
        record = {
            "instance_id": "bedrock-001",
            "agent_id": "agent-test",
            "game_id": "minecraft",
            "environment_id": "minecraft.bedrock.vanilla",
            "profile": "minecraft-bedrock",
            "adapter": "systemd",
            "files_root": "/instance/runtime",
            "instance_state_root": "/instance",
            "ports": {"signaling": {"port": 24006, "protocol": "tcp"}},
        }
        with tempfile.TemporaryDirectory() as backup_root, tempfile.TemporaryDirectory() as state_root:
            runtime = Path(state_root, "runtime")
            runtime.mkdir()
            (runtime / "world").write_bytes(b"a" * 234)
            Path(state_root, "state").write_bytes(b"b" * 1000)
            record.update(instance_state_root=state_root, files_root=str(runtime))
            with patch.dict(telemetry.os.environ, {"CAPIVARA_BACKUP_ROOT": backup_root}):
                with patch.object(telemetry.instance_runtime, "list_instances", return_value=[{"instance_id": "bedrock-001"}]),              patch.object(telemetry.instance_runtime, "get_instance", return_value=record),              patch.object(telemetry.instance_runtime, "status", return_value={"observed_state": "running"}),              patch.object(telemetry, "_systemd_main_pid", return_value=None),              patch.object(telemetry, "_systemd_resources", return_value=(None, None)),              patch.object(telemetry, "_systemd_network", return_value=(None, None)),              patch.object(telemetry, "_bedrock_query", return_value={"latency_ms": 1.2}):
                    samples = telemetry.collect_instance_telemetry({})
        self.assertEqual(samples[0]["storage_used_bytes"], 1234)

    def test_collect_does_not_report_partial_storage_when_state_root_unreadable(self):
        record = {
            "instance_id": "dayz-002",
            "game_id": "dayz",
            "profile": "dayz",
            "adapter": "systemd",
            "files_root": "/instance/files",
            "instance_state_root": "/instance",
        }
        def measure(path):
            return None if path == "/instance" else 122400000
        with patch.object(telemetry.instance_runtime, "list_instances", return_value=[{"instance_id": "dayz-002"}]), \
             patch.object(telemetry.instance_runtime, "get_instance", return_value=record), \
             patch.object(telemetry.instance_runtime, "status", return_value={"observed_state": "running"}), \
             patch.object(telemetry, "_systemd_main_pid", return_value=None), \
             patch.object(telemetry, "_systemd_resources", return_value=(None, None)), \
             patch.object(telemetry, "_systemd_network", return_value=(None, None)), \
             patch.object(telemetry, "_dayz_query", return_value={}), \
             patch.object(telemetry, "_storage_used", side_effect=measure):
            samples = telemetry.collect_instance_telemetry({})
        self.assertIsNone(samples[0]["storage_used_bytes"])

    def test_storage_scan_error_is_unknown_not_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(telemetry.os, "walk", side_effect=OSError("denied")):
                self.assertIsNone(telemetry._storage_used(directory))

    def test_workspace_resolves_resource_limits_from_catalog_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "catalog" / "v2" / "games" / "dayz" / "resource-profiles.json"
            target.parent.mkdir(parents=True)
            target.write_text('{"schema_version":2,"kind":"GameResourceProfiles","game":"dayz","default_profile_id":"standard","profiles":[{"id":"standard","name":"Standard","memory_mb":8192,"storage_mb":40960,"cpu_cores":4,"swap_mb":2048,"pids_limit":768}]}\n')
            service = object.__new__(CustomerInstanceWorkspaceService)
            service.root = root
            result = service._resolved_resource_policy(
                {"game_id": "dayz", "contract_metadata": {"resource_profile_id": "standard"}, "instance_metadata": {}},
                {"resource_profile_id": "standard", "cpu_limit_cores": None, "memory_limit_bytes": None, "storage_limit_bytes": None, "player_limit": None},
            )
            self.assertEqual(result["cpu_limit_cores"], 4.0)
            self.assertEqual(result["memory_limit_bytes"], 8192 * 1024 * 1024)
            self.assertEqual(result["storage_limit_bytes"], 40960 * 1024 * 1024)

    def test_explicit_workspace_quota_wins_over_catalog_profile(self):
        service = object.__new__(CustomerInstanceWorkspaceService)
        service.root = Path("/does/not/need/to/exist")
        result = service._resolved_resource_policy(
            {"game_id": "dayz", "contract_metadata": {"resource_profile_id": "standard"}, "instance_metadata": {}},
            {"resource_profile_id": "standard", "storage_limit_bytes": 12345},
        )
        self.assertEqual(result["storage_limit_bytes"], 12345)

    def test_workspace_keeps_usage_separate_from_quota(self):
        service = object.__new__(CustomerInstanceWorkspaceService)
        service.root = ROOT
        service.repo = SimpleNamespace(
            workspace_policy=lambda _instance_id: {"storage_limit_bytes": 10_000},
            telemetry=lambda _instance_id, _limit: [{"storage_used_bytes": None}],
        )
        service.provisioning = SimpleNamespace(latest_for_instance=lambda _instance_id: None)
        service.require = lambda _user, _instance_id, _permission: {
            "id": "dayz-001",
            "name": "DayZ",
            "game_id": "dayz",
            "runtime_id": "dayz-runtime",
            "agent_id": "agent-001",
            "instance_metadata": {},
            "contract_metadata": {},
        }
        service.permissions = lambda _user, _instance_id: {"instance.view"}
        service._location = lambda _agent_id: {}
        service._ports = lambda _instance_id: []
        service._contract_policy = lambda _context, _policy: ({}, _ContentPolicy())

        result = service.overview({"role": "customer"}, "dayz-001")

        self.assertIsNone(result["storage"]["used_bytes"])
        self.assertEqual(result["storage"]["limit_bytes"], 10_000)
        self.assertIsNone(result["storage"]["percent"])
        self.assertIsNone(result["telemetry"]["storage_used_bytes"])

        service._location = lambda _agent_id: {"agent_metadata": {"instance_telemetry": [{
            "instance_id": "dayz-001",
            "instance_storage_used_bytes": 5000,
            "backup_inventory_status": "unknown",
        }]}}
        result = service.overview({"role": "customer"}, "dayz-001")
        self.assertEqual(result["storage"]["used_bytes"], 5000)
        self.assertEqual(result["storage"]["percent"], 50)
        self.assertIsNone(result["storage"]["backup_used_bytes"])


if __name__ == "__main__":
    unittest.main()
