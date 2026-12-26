#!/usr/bin/env python3
"""Per-instance telemetry for the Linux Agent.

CPU/RSS and systemd IP accounting are collected from the instance unit, not
from the Agent host. A dedicated network interface remains a fallback for
runtimes that expose one. DayZ query telemetry uses its reserved Steam query
port directly through A2S_INFO without an external helper process.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import time
from typing import Any

import instance_runtime
import sys

# Shared protocol reader works in the source tree and packaged Agent layout.
_HERE = Path(__file__).resolve()
_COMMON = next((
    candidate for candidate in (
        _HERE.parents[2] / "common",
        _HERE.parents[1] / "common",
    ) if candidate.is_dir()
), _HERE.parents[2] / "common")
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))
from minecraft_java_status import query_reserved_java_game_port
from backup_storage_accounting import backup_inventory, physical_backup_catalog


STATE_DIR = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent"))
SAMPLE_STATE_DIR = STATE_DIR / "instance-telemetry"
_A2S_INFO_REQUEST = b"\xff\xff\xff\xffTSource Engine Query\x00"
_A2S_HEADER = b"\xff\xff\xff\xff"
_RAKNET_MAGIC = bytes.fromhex("00ffff00fefefefefdfdfdfd12345678")


def _systemd_main_pid(instance_id: str) -> int | None:
    unit = f"capivara-instance-{instance_id}.service"
    try:
        result = subprocess.run(
            ["systemctl", "show", unit, "--property=MainPID", "--value", "--no-pager"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        value = int((result.stdout or "0").strip())
        return value if result.returncode == 0 and value > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _systemd_resources(instance_id: str) -> tuple[int | None, int | None]:
    """Return cumulative CPU nanoseconds and current memory for the whole unit."""
    unit = f"capivara-instance-{instance_id}.service"
    try:
        result = subprocess.run(
            [
                "systemctl",
                "show",
                unit,
                "--property=CPUUsageNSec",
                "--property=MemoryCurrent",
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if result.returncode != 0:
        return None, None
    values: dict[str, int] = {}
    for line in (result.stdout or "").splitlines():
        key, separator, raw = line.partition("=")
        if not separator or key not in {"CPUUsageNSec", "MemoryCurrent"}:
            continue
        try:
            value = int(raw.strip())
        except ValueError:
            continue
        if value >= 0:
            values[key] = value
    return values.get("CPUUsageNSec"), values.get("MemoryCurrent")


def _systemd_network(instance_id: str) -> tuple[int | None, int | None]:
    """Return per-unit IPAccounting counters without inventing zero values."""
    unit = f"capivara-instance-{instance_id}.service"
    try:
        result = subprocess.run(
            [
                "systemctl",
                "show",
                unit,
                "--property=IPIngressBytes",
                "--property=IPEgressBytes",
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if result.returncode != 0:
        return None, None
    values: dict[str, int] = {}
    for line in (result.stdout or "").splitlines():
        key, separator, raw = line.partition("=")
        if not separator or key not in {"IPIngressBytes", "IPEgressBytes"}:
            continue
        try:
            value = int(raw.strip())
        except ValueError:
            continue
        if value >= 0:
            values[key] = value
    return values.get("IPIngressBytes"), values.get("IPEgressBytes")


def _proc_stat(pid: int) -> tuple[int, int] | None:
    try:
        parts = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()
        return int(parts[13]) + int(parts[14]), int(parts[21])
    except (OSError, ValueError, IndexError):
        return None


def _rss_bytes(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _host_uptime() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _systemd_cpu_percent(instance_id: str, usage_nsec: int) -> float | None:
    now = time.monotonic()
    path = SAMPLE_STATE_DIR / f"{instance_id}.systemd.json"
    previous = None
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"monotonic": now, "usage_nsec": usage_nsec}), encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, path)
    if not isinstance(previous, dict):
        return None
    try:
        elapsed = now - float(previous["monotonic"])
        delta = usage_nsec - int(previous["usage_nsec"])
        if elapsed <= 0 or delta < 0:
            return None
        return round((delta / 1_000_000_000.0) / elapsed * 100.0, 2)
    except (KeyError, TypeError, ValueError):
        return None


def _cpu_percent(instance_id: str, process_ticks: int) -> float | None:
    now = time.monotonic()
    path = SAMPLE_STATE_DIR / f"{instance_id}.json"
    previous = None
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"monotonic": now, "ticks": process_ticks}), encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, path)
    if not isinstance(previous, dict):
        return None
    try:
        elapsed = now - float(previous["monotonic"])
        delta = process_ticks - int(previous["ticks"])
        if elapsed <= 0 or delta < 0:
            return None
        hz = int(os.sysconf("SC_CLK_TCK"))
        return round((delta / hz) / elapsed * 100.0, 2)
    except (KeyError, TypeError, ValueError, OSError):
        return None


def _network(interface: str | None) -> tuple[int | None, int | None]:
    interface = str(interface or "").strip()
    if not interface or "/" in interface or ".." in interface:
        return None, None
    base = Path("/sys/class/net") / interface / "statistics"
    try:
        rx = int((base / "rx_bytes").read_text().strip())
        tx = int((base / "tx_bytes").read_text().strip())
        return rx, tx
    except (OSError, ValueError):
        return None, None


def _storage_used(path_value: Any, *, max_entries: int = 200000) -> int | None:
    """Measure a complete tree or return unknown; never publish a partial total."""
    raw = str(path_value or "").strip()
    if not raw:
        return None
    try:
        root = Path(raw).resolve()
        if not root.is_dir():
            return None
    except OSError:
        return None
    total = 0
    seen = 0
    walk_failed = False

    def _walk_error(_error: OSError) -> None:
        nonlocal walk_failed
        walk_failed = True

    try:
        for current, dirs, files in os.walk(root, followlinks=False, onerror=_walk_error):
            safe_dirs: list[str] = []
            for name in dirs:
                try:
                    if not (Path(current) / name).is_symlink():
                        safe_dirs.append(name)
                except OSError:
                    return None
            dirs[:] = safe_dirs
            for name in files:
                seen += 1
                if seen > max_entries:
                    return None
                path = Path(current) / name
                try:
                    if not path.is_symlink():
                        total += path.stat().st_size
                except OSError:
                    return None
    except OSError:
        return None
    return None if walk_failed else total


def _protected_storage_used(instance_id: str) -> int | None:
    path = os.environ.get(
        "CAPIVARA_AGENT_CONSOLE_READER_SOCKET", "/run/capivara-agent-console/reader.sock",
    )
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(path)
            request = {"operation": "storage_usage", "instance_id": instance_id}
            client.sendall(json.dumps(request).encode("utf-8") + b"\n")
            with client.makefile("rb") as response:
                payload = json.loads(response.readline(256))
    except (OSError, ValueError):
        return None
    used = payload.get("used_bytes") if isinstance(payload, dict) else None
    return used if type(used) is int and used >= 0 else None


def _read_cstring(payload: bytes, offset: int) -> tuple[bytes, int] | None:
    end = payload.find(b"\x00", offset)
    if end < 0:
        return None
    return payload[offset:end], end + 1


def _parse_a2s_info(payload: bytes) -> dict[str, int]:
    if len(payload) < 6 or payload[:4] != _A2S_HEADER or payload[4] != 0x49:
        return {}
    offset = 6  # response type + protocol byte
    for _ in range(4):  # name, map, folder, game
        parsed = _read_cstring(payload, offset)
        if parsed is None:
            return {}
        _, offset = parsed
    if offset + 4 > len(payload):
        return {}
    offset += 2  # app id
    return {
        "players_online": int(payload[offset]),
        "players_max": int(payload[offset + 1]),
    }


def _a2s_info(host: str, port: int, timeout_seconds: int = 2) -> dict[str, Any]:
    """Perform A2S_INFO, including the optional Source challenge round trip."""
    try:
        port = int(port)
        timeout = max(1, min(int(timeout_seconds), 5))
    except (TypeError, ValueError):
        return {}
    if not 1 <= port <= 65535:
        return {}
    started = time.monotonic()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(_A2S_INFO_REQUEST, (host, port))
            payload, _ = sock.recvfrom(4096)
            if len(payload) >= 5 and payload[:4] == _A2S_HEADER and payload[4] == 0x41:
                if len(payload) < 9:
                    return {}
                challenge = payload[5:9]
                sock.sendto(_A2S_INFO_REQUEST + challenge, (host, port))
                payload, _ = sock.recvfrom(4096)
    except (OSError, socket.timeout):
        return {}
    result: dict[str, Any] = _parse_a2s_info(payload)
    if result:
        result["latency_ms"] = round((time.monotonic() - started) * 1000.0, 2)
    return result


def _parse_bedrock_pong(payload: bytes) -> dict[str, int]:
    # RakNet Unconnected Pong: id + ping time + server guid + magic + u16 string + MOTD.
    if len(payload) < 35 or payload[0] != 0x1C or payload[17:33] != _RAKNET_MAGIC:
        return {}
    size = int.from_bytes(payload[33:35], "big")
    if size <= 0 or 35 + size > len(payload):
        return {}
    try:
        fields = payload[35:35 + size].decode("utf-8", errors="strict").split(";")
    except UnicodeDecodeError:
        return {}
    if len(fields) < 6 or fields[0] not in {"MCPE", "MCEE"}:
        return {}
    try:
        players = int(fields[4])
        maximum = int(fields[5])
    except (TypeError, ValueError):
        return {}
    if players < 0 or maximum < 0:
        return {}
    return {"players_online": players, "players_max": maximum}


def _bedrock_ping(host: str, port: int, timeout_seconds: int = 2) -> dict[str, Any]:
    """Query a Minecraft Bedrock server using the RakNet unconnected ping."""
    try:
        port = int(port)
        timeout = max(1, min(int(timeout_seconds), 5))
    except (TypeError, ValueError):
        return {}
    if not 1 <= port <= 65535:
        return {}
    stamp = int(time.monotonic() * 1000) & ((1 << 63) - 1)
    packet = b"\x01" + struct.pack(">Q", stamp) + _RAKNET_MAGIC + struct.pack(">Q", 0)
    started = time.monotonic()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(packet, (host, port))
            payload, _ = sock.recvfrom(4096)
    except (OSError, socket.timeout):
        return {}
    result: dict[str, Any] = _parse_bedrock_pong(payload)
    if result:
        result["latency_ms"] = round((time.monotonic() - started) * 1000.0, 2)
    return result


def _tcp_connect_latency(host: str, port: int, timeout_seconds: int = 2) -> dict[str, Any]:
    try:
        port = int(port)
        timeout = max(1, min(int(timeout_seconds), 5))
    except (TypeError, ValueError):
        return {}
    if not 1 <= port <= 65535:
        return {}
    started = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError:
        return {}
    return {"latency_ms": round((time.monotonic() - started) * 1000.0, 2)}


def _bedrock_query(record: dict[str, Any], telemetry_config: dict[str, Any]) -> dict[str, Any]:
    ports = record.get("ports") if isinstance(record.get("ports"), dict) else {}
    timeout = telemetry_config.get("query_timeout_seconds") or 2

    # Bedrock 1.26.50+ can use NetherNet, where the published server port is a
    # TCP signaling endpoint instead of the legacy RakNet UDP listener.  A TCP
    # connect round trip gives us a local server-response latency without
    # pretending that the old RakNet ping is still available.
    signaling = ports.get("signaling")
    raw_signaling = signaling.get("port") if isinstance(signaling, dict) else signaling
    if raw_signaling is not None:
        result = _tcp_connect_latency("127.0.0.1", raw_signaling, timeout)
        if result:
            return result

    # Preserve legacy RakNet telemetry for older Bedrock runtime profiles.
    binding = ports.get("game_ipv4")
    raw_port = binding.get("port") if isinstance(binding, dict) else binding
    if raw_port is None:
        return {}
    return _bedrock_ping("127.0.0.1", raw_port, timeout)


def _dayz_query(record: dict[str, Any], telemetry_config: dict[str, Any]) -> dict[str, Any]:
    ports = record.get("ports") if isinstance(record.get("ports"), dict) else {}
    query = ports.get("steam_query")
    raw_port = query.get("port") if isinstance(query, dict) else query
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        return {}
    timeout = telemetry_config.get("query_timeout_seconds") or 2
    # The collector runs on the same Agent as the instance. Keeping this query
    # loopback-only avoids turning runtime metadata into an arbitrary UDP probe.
    return _a2s_info("127.0.0.1", port, timeout)


def _game_query(config: dict[str, Any]) -> dict[str, Any]:
    """Legacy explicit query helper retained for non-DayZ runtimes."""
    argv = config.get("query_argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
        return {}
    executable = str(argv[0])
    if not executable.startswith("/"):
        return {}
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=max(1, min(int(config.get("query_timeout_seconds") or 5), 15)),
        )
        if result.returncode != 0:
            return {}
        value = json.loads(result.stdout or "{}")
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def collect_instance_telemetry(config: dict[str, Any]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for summary in instance_runtime.list_instances(config):
        instance_id = str(summary.get("instance_id") or "").strip()
        if not instance_id:
            continue
        record = instance_runtime.get_instance(instance_id) or {}
        adapter = str(record.get("adapter") or "").strip().lower()
        pid = _systemd_main_pid(instance_id) if adapter == "systemd" else None
        cpu = memory = uptime = None
        if adapter == "systemd":
            cpu_usage_nsec, unit_memory = _systemd_resources(instance_id)
            if cpu_usage_nsec is not None:
                cpu = _systemd_cpu_percent(instance_id, cpu_usage_nsec)
            memory = unit_memory
        if pid:
            stat = _proc_stat(pid)
            if stat:
                ticks, started = stat
                if cpu is None:
                    cpu = _cpu_percent(instance_id, ticks)
                host_uptime = _host_uptime()
                if host_uptime is not None:
                    try:
                        uptime = max(0, int(host_uptime - (started / int(os.sysconf("SC_CLK_TCK")))))
                    except (ValueError, OSError, ZeroDivisionError):
                        uptime = None
            if memory is None:
                memory = _rss_bytes(pid)

        telemetry_config = record.get("telemetry") if isinstance(record.get("telemetry"), dict) else {}
        rx, tx = _systemd_network(instance_id) if adapter == "systemd" else (None, None)
        if rx is None and tx is None:
            rx, tx = _network(telemetry_config.get("network_interface"))

        game_id = str(record.get("game_id") or "").strip().lower()
        profile = str(record.get("profile") or "").strip().lower()
        environment_id = str(record.get("environment_id") or "").strip().lower()
        if game_id in {"dayz", "dayz.stable"} or profile == "dayz":
            game = _dayz_query(record, telemetry_config)
        elif profile == "minecraft-bedrock" or environment_id == "minecraft.bedrock.vanilla":
            game = _bedrock_query(record, telemetry_config)
        elif game_id == "minecraft" and (
            profile == "minecraft-java" or environment_id.startswith("minecraft.java.")
        ):
            game = query_reserved_java_game_port(record, telemetry_config) or _game_query(telemetry_config)
        else:
            game = _game_query(telemetry_config)

        try:
            view = instance_runtime.status(config, instance_id)
            state = str(view.get("observed_state") or "unknown").lower()
            health = "healthy" if state == "running" else ("degraded" if state in {"starting", "failed", "unavailable"} else "unknown")
        except Exception:
            health = "unknown"

        # Prefer the instance-owned state tree: files_root can contain only
        # customer-editable files and omit logs, profiles and other owned data.
        # Never add both roots (files_root may be nested under state_root).
        # Shared game installations outside state_root are not customer usage.
        state_root = record.get("instance_state_root")
        files_root = record.get("files_root")
        measured = None
        if state_root:
            from backup_storage_accounting import measure_instance_storage
            try:
                measured = measure_instance_storage(Path(state_root))
            except (OSError, ValueError):
                pass
        state_usage = sum(measured.values()) if measured is not None else None
        if (state_usage is None and game_id in {"dayz", "dayz.stable"}
                and record.get("adapter") == "systemd"
                and state_root == files_root == f"/var/lib/capivara-instances/{instance_id}"
                and os.environ.get("CAPIVARA_AGENT_MODE") != "hybrid"):
            state_usage = _protected_storage_used(instance_id)
        if state_usage is None and os.environ.get("CAPIVARA_AGENT_MODE") == "hybrid":
            from hybrid_private_storage import request_storage_usage
            measured = request_storage_usage(config, record, STATE_DIR, breakdown=True)
            state_usage = sum(measured.values()) if measured is not None else None
        files_usage = _storage_used(files_root) if files_root else None
        if state_usage is not None:
            storage_used = state_usage
            if files_usage is not None and files_root:
                try:
                    state_path = Path(str(state_root)).resolve()
                    files_path = Path(str(files_root)).resolve()
                    files_path.relative_to(state_path)
                except ValueError:
                    # Separate customer-owned trees cannot be safely combined
                    # without an explicit ownership contract.
                    storage_used = None
        elif state_root:
            # A restricted or unreadable state tree must not silently report
            # the smaller customer-editable tree as the full instance usage.
            storage_used = None
        else:
            storage_used = files_usage if files_root else _storage_used(record.get("path"))
        # #1066: archived backups are stored outside the instance state
        # tree. Count physical archives, including historical/unindexed files.
        # Report unknown rather than a misleading partial quota when scanning
        # fails (permission, symlink, hardlink, or incomplete tree).
        private_usage = measured["operational"] if measured is not None and storage_used is not None else storage_used
        backup_usage = None
        backup_count = None
        manifest_only_count = None
        invalid_count = None
        inventory_status = "unknown"
        physical_catalog = {"status": "unavailable", "files": []}
        try:
            backup_base = Path(os.environ.get(
                "CAPIVARA_BACKUP_ROOT", str(STATE_DIR / "backups")
            ))
            inventory = backup_inventory(backup_base, instance_id)
            physical_catalog = physical_backup_catalog(backup_base, instance_id)
            backup_usage = inventory["bytes"]
            backup_count = inventory["file_count"]
            manifest_only_count = inventory["manifest_only_count"]
            invalid_count = inventory["invalid_count"]
            inventory_status = "ok"
            if storage_used is not None:
                backup_directory = (backup_base / instance_id).resolve()
                private_directory = Path(str(state_root or files_root or record.get("path") or "")).resolve()
                if backup_directory.is_relative_to(private_directory):
                    private_usage = max(0, private_usage - backup_usage)
                else:
                    storage_used += backup_usage
        except (OSError, ValueError, RuntimeError):
            inventory_status = "unknown"
            backup_usage = None
            storage_used = None
        results.append({
            "instance_id": instance_id,
            "instance_storage_used_bytes": private_usage,
            "backup_storage_used_bytes": backup_usage,
            "managed_staging_bytes": measured["staging"] if measured is not None else None,
            "temporary_recovery_bytes": measured["recovery"] if measured is not None else None,
            "backup_storage_file_count": backup_count,
            "backup_manifest_only_count": manifest_only_count,
            "backup_invalid_count": invalid_count,
            "backup_inventory_status": inventory_status,
            "backup_physical_catalog": physical_catalog,
            "storage_pool_id": str(record.get("storage_pool_id") or "") or None,
            "cpu_percent": cpu,
            "memory_bytes": memory,
            "storage_used_bytes": storage_used,
            "network_rx_bytes": rx,
            "network_tx_bytes": tx,
            "players_online": game.get("players_online"),
            "players_max": game.get("players_max"),
            "latency_ms": game.get("latency_ms"),
            "uptime_seconds": uptime,
            "health": str(game.get("health") or health),
        })
    return results


__all__ = ["collect_instance_telemetry"]
