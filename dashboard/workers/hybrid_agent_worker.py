#!/usr/bin/env python3
"""Persistent local Hybrid Agent inventory/heartbeat worker."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("DSM_ROOT", Path(__file__).resolve().parents[2])).resolve()
DATABASE = ROOT / "database"
DASHBOARD = ROOT / "dashboard"
for path in (ROOT, DATABASE, DASHBOARD):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

# Configure the embedded Agent context before importing any module that may
# transitively import capabilities/content_security/security_yarax. Those
# modules resolve managed security paths at import time.
_HYBRID_STATE = ROOT / "runtime" / "hybrid-agent-state"
os.environ.setdefault("CAPIVARA_AGENT_MODE", "hybrid")
os.environ.setdefault("CAPIVARA_DSM_ROOT", str(ROOT))
os.environ.setdefault("CAPIVARA_AGENT_ROOT", str(ROOT / "agents" / "linux"))
os.environ.setdefault("CAPIVARA_AGENT_STATE_DIR", str(_HYBRID_STATE))
os.environ.setdefault("CAPIVARA_GAME_DATA_ROOT", str(_HYBRID_STATE / "game-data"))
os.environ.setdefault("CAPIVARA_AGENT_CONFIG", str(_HYBRID_STATE / "agent.json"))
os.environ.setdefault("CAPIVARA_AGENT_SERVICE", "dsm-dashboard-worker.service")

from agents.common.client_latency_probe import start_probe
from customer_latency_probe import METADATA_KEY, configured_probes
from agent_instance_runtime_repository import AgentInstanceRuntimeRepository
from dayz_management_repository import DayZManagementRepository
from native_restart_repository import NativeRestartRepository
from agent_public_network import AgentPublicNetworkRepository
from agent_instance_runtime_health_repository import AgentInstanceRuntimeHealthRepository
from backup_repository import BackupRepository
from configuration_repository import ConfigurationRepository
from runtime_secret_integration import install_runtime_secret_transport
install_runtime_secret_transport()
from content_repository import ContentRepository
from hybrid_game_data_client import process_hybrid_game_data_cycle
from hybrid_instance_provisioning_client import process_hybrid_instance_provisioning_cycle
from hybrid_local_reconciliation import reconcile_local_hybrid_runtime
from hybrid_runtime_port_backfill import HybridRuntimePortBackfillError
from instance_workspace_repository import InstanceWorkspaceRepository
from observability_repository import ObservabilityRepository
from registry_repository import RegistryRepository
from yarax_admin_operation_repository import YaraXAdminOperationRepository
from runtime_backend import backend_from_environment

# The shared reader lives with the Agent. Append (not prepend) its runtime
# path so it cannot shadow Dashboard/DB imports. The marker itself is fixed
# under root-owned /run, outside the replaceable DSM installation.
_AGENT_RUNTIME = ROOT / "agents" / "linux" / "runtime"
if str(_AGENT_RUNTIME) not in sys.path:
    sys.path.append(str(_AGENT_RUNTIME))
from game_uptime_maintenance_hold import observe as observe_no_drain_hold
_WORKER_MODULE_DIR = str(Path(__file__).resolve().parent)
if _WORKER_MODULE_DIR not in sys.path:
    sys.path.insert(0, _WORKER_MODULE_DIR)
from maintenance_hold_gate import tracked_operation
from universal_event_repository import UniversalEventRepository

_latency_probe = None

INTERVAL_SECONDS = max(10, int(os.environ.get("DSM_HYBRID_HEARTBEAT_SECONDS", "30")))
HYBRID_AGENT_LOG_MAX_BYTES = 262144
HYBRID_AGENT_LOG_MAX_LINES = 200
_ALLOWED_DB_KEYS = {
    "DSM_DATABASE_DRIVER",
    "DSM_DATABASE",
    "DSM_DATABASE_HOST",
    "DSM_DATABASE_PORT",
    "DSM_DATABASE_NAME",
    "DSM_DATABASE_USER",
    "DSM_DATABASE_PASSWORD_FILE",
    "DSM_DATABASE_TLS",
}
_SAFE_INSTANCE_ID = re.compile(r"^[A-Za-z0-9._-]{1,191}$")


def _held_content_instance_ids() -> frozenset[str]:
    """Reversible operator hold for one instance during unsafe content drift.

    Suppress both pending commands and stale Agent reports: old reports can
    trigger rollback of a separately committed Server Pack revision.
    """
    raw = os.environ.get("DSM_CONTENT_HOLD_INSTANCE_IDS", "").strip()
    if not raw:
        return frozenset()
    names = [item.strip() for item in raw.split(",")]
    if any(not _SAFE_INSTANCE_ID.fullmatch(name) for name in names):
        raise RuntimeError("invalid content-hold instance identifier")
    return frozenset(names)


def _hybrid_agent_log_path(root: Path) -> Path:
    return root / "runtime" / "hybrid-agent-state" / "agent-runtime.log"


def _append_hybrid_agent_log(root: Path, message: str, *, error: bool = False) -> str:
    line = (
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
        f"{'ERROR' if error else 'INFO'} {message}"
    )
    path = _hybrid_agent_log_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > HYBRID_AGENT_LOG_MAX_BYTES:
            path.replace(path.with_suffix(".log.1"))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    return line


def _recent_hybrid_agent_logs(root: Path, limit: int = HYBRID_AGENT_LOG_MAX_LINES) -> list[str]:
    try:
        return _hybrid_agent_log_path(root).read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()[-limit:]
    except OSError:
        return []


def _publish_hybrid_agent_logs(backend, root: Path, agent_id: str) -> int:
    from agent_heartbeat_api import _store_agent_metadata

    logs = _recent_hybrid_agent_logs(root)
    payload = {"agent_logs": logs} if logs else {}
    if agent_id in configured_probes():
        probe = _latency_probe[1] if _latency_probe is not None and _latency_probe[0] == agent_id else None
        payload[METADATA_KEY] = probe.url if probe else None
    if payload:
        _store_agent_metadata(agent_id, payload, backend=backend)
    return len(logs)


def _read_shell_values(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    pattern = re.compile(r'^([A-Z0-9_]+)=(?:"([^"]*)"|\'([^\']*)\'|([^#\s]*))\s*$')
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = pattern.match(line)
        if not match:
            continue
        result[match.group(1)] = next((v for v in match.groups()[1:] if v is not None), "")
    return result


def _database_environment(root: Path) -> dict[str, str]:
    environment = dict(os.environ)
    for key, value in _read_shell_values(root / "config" / "dsm.conf").items():
        if key in _ALLOWED_DB_KEYS and key not in environment:
            environment[key] = value
    environment.setdefault("DSM_ROOT", str(root))
    return environment


def _hybrid_agent_config(
    root: Path,
    agent_id: str,
    *,
    optional: bool = False,
) -> dict[str, Any] | None:
    path = root / "runtime" / "hybrid-agent-state" / "agent.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        if optional:
            return None
        raise RuntimeError(f"Hybrid Agent config is unavailable: {exc}") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Hybrid Agent config is unavailable: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Hybrid Agent config must be a JSON object")
    configured = str(value.get("agent_id") or "").strip()
    if configured != agent_id:
        raise RuntimeError("Hybrid Agent config identity does not match agent.conf")
    return value


def _instance_runtime_module(root: Path):
    state = root / "runtime" / "hybrid-agent-state"
    os.environ.setdefault("CAPIVARA_AGENT_ROOT", str(root / "agents" / "linux"))
    os.environ.setdefault("CAPIVARA_AGENT_STATE_DIR", str(state))
    os.environ.setdefault("CAPIVARA_AGENT_CONFIG", str(state / "agent.json"))
    os.environ.setdefault(
        "CAPIVARA_MATERIALIZER_UNIT_TEMPLATE",
        "dsm-hybrid-agent-materialize@{instance_id}.service",
    )
    runtime = root / "agents" / "linux" / "runtime"
    if str(runtime) not in sys.path:
        sys.path.insert(0, str(runtime))
    import instance_runtime
    return instance_runtime


def _public_ipv4_observer_module(root: Path):
    _instance_runtime_module(root)
    import public_ip
    return public_ip


def process_hybrid_public_network_cycle(backend, root: Path, agent_id: str) -> dict[str, Any]:
    observation=_public_ipv4_observer_module(root).observe_public_ipv4()
    if str(observation.get("status") or "")!="observed" or not observation.get("public_ipv4"):
        return {"status":"unavailable","public_ipv4":None,"error":observation.get("error")}
    network=AgentPublicNetworkRepository(backend).sync_observed_ipv4(
        agent_id,observation.get("public_ipv4"),source=observation.get("source")
    )
    return {"status":"completed","public_ipv4":network.get("public_ipv4"),"mode":network.get("public_ipv4_mode")}


def _runtime_reconciler_module(root: Path):
    _instance_runtime_module(root)
    import runtime_reconciler
    return runtime_reconciler


def _instance_telemetry_module(root: Path):
    _instance_runtime_module(root)
    import instance_telemetry
    return instance_telemetry


def _runtime_health_module(root: Path):
    _instance_runtime_module(root)
    import runtime_health
    return runtime_health


def _backup_client_module(root: Path):
    _instance_runtime_module(root)
    import backup_client
    return backup_client


def _configuration_client_module(root: Path):
    _instance_runtime_module(root)
    import configuration_client
    return configuration_client


def _content_client_module(root: Path):
    _instance_runtime_module(root)
    import content_client
    return content_client


def _content_cache_inventory_module(root: Path):
    _instance_runtime_module(root)
    import content_cache_inventory
    return content_cache_inventory


def _prepare_hybrid_customer_files_access(instance_id: str) -> None:
    if not _SAFE_INSTANCE_ID.fullmatch(instance_id):
        raise ValueError("invalid instance_id for Hybrid files access helper")
    template = os.environ.get(
        "CAPIVARA_HYBRID_FILES_ACCESS_UNIT_TEMPLATE",
        "dsm-hybrid-agent-files-access@{instance_id}.service",
    )
    unit = template.format(instance_id=instance_id)
    subprocess.run(
        ["systemctl", "start", unit, "--no-pager"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )



def _runtime_events_module(root: Path):
    _instance_runtime_module(root)
    import runtime_events
    return runtime_events


def process_hybrid_runtime_event_cycle(
    backend,
    root: Path,
    agent_id: str,
    *,
    batch_size: int = 1000,
    max_batches: int = 5,
) -> dict[str, Any]:
    """Persist and acknowledge embedded Hybrid runtime events into the UEP.

    Read a bounded backlog window once, ingest it in repository-sized chunks,
    then compact the local queue once. This avoids rewriting a very large
    JSONL queue once per 1000-event batch.
    """
    runtime_events = _runtime_events_module(root)
    repository = UniversalEventRepository(backend)
    repository.initialize()

    bounded_batch = max(1, min(int(batch_size), 1000))
    bounded_batches = max(1, int(max_batches))
    window_limit = bounded_batch * bounded_batches
    state_dir = root / "runtime" / "hybrid-agent-state"
    priority_events = runtime_events.read_runtime_events_matching(
        state_dir,
        event_types=("YARAX_SCAN_STARTED", "YARAX_SCAN_COMPLETED", "YARAX_SCAN_FAILED"),
        limit=200,
    )
    fifo_events = runtime_events.read_runtime_events(
        state_dir,
        limit=window_limit,
    )
    seen_ids: set[str] = set()
    events: list[dict[str, Any]] = []
    for event in [*priority_events, *fifo_events]:
        event_id = str(event.get("event_id") or "").strip()
        if not event_id or event_id in seen_ids:
            continue
        seen_ids.add(event_id)
        events.append(event)
    if not events:
        return {
            "status": "idle",
            "batches": 0,
            "accepted": 0,
            "created": 0,
            "rejected": 0,
            "acknowledged": 0,
            "remaining_sample": 0,
        }

    accepted = created = rejected = batches = 0
    accepted_ids: list[str] = []
    for offset in range(0, len(events), bounded_batch):
        chunk = events[offset:offset + bounded_batch]
        result = repository.ingest_agent_events(
            agent_id,
            chunk,
            max_events=bounded_batch,
        )
        ids = [str(value) for value in (result.get("accepted_event_ids") or []) if str(value)]
        accepted_ids.extend(ids)
        accepted += int(result.get("accepted") or 0)
        created += int(result.get("created") or 0)
        rejected += int(result.get("rejected") or 0)
        batches += 1
        if not ids and int(result.get("rejected") or 0):
            break

    acknowledged = runtime_events.acknowledge_runtime_events(
        state_dir,
        accepted_ids,
    ) if accepted_ids else 0

    remaining = len(
        runtime_events.read_runtime_events(
            state_dir,
            limit=1000,
        )
    )
    return {
        "status": "completed",
        "batches": batches,
        "accepted": accepted,
        "created": created,
        "rejected": rejected,
        "acknowledged": int(acknowledged or 0),
        "remaining_sample": remaining,
    }

def process_hybrid_instance_reconcile_cycle(root: Path, agent_id: str) -> dict[str, Any]:
    """Reconcile embedded Hybrid runtimes and repair customer-manageable file access."""
    config = _hybrid_agent_config(root, agent_id, optional=True)
    if config is None:
        return {
            "status": "unavailable",
            "reason": "config_unavailable",
            "instances": 0,
            "healthy": 0,
            "files_access_prepared": 0,
            "files_access_failed": 0,
        }

    reconciler = _runtime_reconciler_module(root)
    held = _held_content_instance_ids()
    results = (reconciler.reconcile_all(config, skip_instance_ids=held)
               if held else reconciler.reconcile_all(config))
    if not isinstance(results, list):
        raise RuntimeError("Hybrid runtime reconciler returned an invalid payload")

    healthy = 0
    prepared = 0
    access_failed = 0
    for result in results:
        if not isinstance(result, dict):
            continue
        if str(result.get("status") or "").lower() == "healthy":
            healthy += 1
        instance_id = str(result.get("instance_id") or "").strip()
        if not instance_id:
            continue
        try:
            _prepare_hybrid_customer_files_access(instance_id)
            prepared += 1
        except (OSError, ValueError, subprocess.SubprocessError):
            access_failed += 1

    return {
        "status": "completed",
        "instances": len(results),
        "healthy": healthy,
        "files_access_prepared": prepared,
        "files_access_failed": access_failed,
    }


def process_hybrid_instance_runtime_cycle(
    backend,
    root: Path,
    agent_id: str,
    *,
    allowed_actions: set[str] | None = None,
) -> dict[str, Any]:
    """Consume one Controller runtime command using the embedded Hybrid runtime."""
    repository = AgentInstanceRuntimeRepository(backend)
    command = repository.command_for_agent(agent_id)
    if not isinstance(command, dict):
        return {"status": "idle"}

    command_id = str(command.get("command_id") or "").strip()
    if not command_id:
        raise RuntimeError("Hybrid instance command is missing command_id")
    action = str(command.get("action") or "").strip().lower()
    if allowed_actions is not None and action not in allowed_actions:
        return {
            "status": "blocked",
            "reason": "local_reconcile_degraded",
            "command_id": command_id,
            "instance_id": command.get("instance_id"),
            "action": action,
        }

    repository.mark_delivered(command_id)
    runtime = _instance_runtime_module(root)
    report = runtime.handle_command(_hybrid_agent_config(root, agent_id), command)
    completed = repository.apply_result(agent_id, report)
    if isinstance(completed, dict) and str(completed.get("status") or "").lower() in {"completed", "failed"}:
        runtime.clear_result(command_id)
    return {
        "status": str((completed or {}).get("status") or report.get("status") or "unknown"),
        "command_id": command_id,
        "instance_id": command.get("instance_id"),
        "action": command.get("action"),
    }


def process_hybrid_native_restart_cycle(backend, root: Path, agent_id: str) -> dict[str, Any]:
    """Execute one queued native restart preparation through the embedded Hybrid Agent."""
    repository = NativeRestartRepository(backend)
    repository.initialize()
    command = repository.command_for_agent(agent_id)
    if not isinstance(command, dict):
        return {"status": "idle"}

    command_id = str(command.get("command_id") or "").strip()
    repository.mark_delivered(command_id)

    _instance_runtime_module(root)
    import native_restart_client

    report = native_restart_client.handle_command(
        _hybrid_agent_config(root, agent_id),
        command,
    )
    completed = repository.apply_result(agent_id, report)
    if (
        isinstance(completed, dict)
        and str(completed.get("status") or "").lower() in {"completed", "failed"}
    ):
        native_restart_client.clear_result(command_id)

    return {
        "status": str(
            (completed or {}).get("status")
            or report.get("status")
            or "unknown"
        ),
        "command_id": command_id,
        "instance_id": command.get("instance_id"),
        "game_id": command.get("game_id"),
        "strategy": command.get("strategy"),
    }


def process_hybrid_dayz_operation_cycle(backend, root: Path, agent_id: str) -> dict[str, Any]:
    """Execute one due DayZ map/wipe operation through the embedded Agent."""
    repository = DayZManagementRepository(backend)
    repository.initialize()
    runtime_dir = root / "agents" / "linux" / "runtime"
    common_dir = root / "agents" / "common"
    for item in (runtime_dir, common_dir):
        if str(item) not in sys.path:sys.path.insert(0,str(item))
    # Check the embedded runtime rather than relying on cached inventory.
    capabilities = {}
    try:
        from dayz_log_policy_remote import POLICY_CONTRACT
        capabilities["dayz_log_policy_contract"] = POLICY_CONTRACT
    except ImportError:
        pass
    import dayz_operation_client
    # Flush a persisted administrative receipt independently of whether its
    # original command is still eligible for dispatch. This is essential after
    # a worker crash between helper persistence and the database acknowledgement.
    policy_actions={"log_policy_show","log_policy_save","log_policy_audit_show"}
    if capabilities.get("dayz_log_policy_contract")==1:
        pending=dayz_operation_client.read_result(actions=policy_actions)
        if isinstance(pending,dict):
            oid=str(pending.get("operation_id") or "")
            try:
                accepted=repository.apply_result(agent_id,pending)
            except (KeyError,PermissionError,ValueError):
                # Keep rejected evidence for an administrator; do not abort
                # the rest of the Hybrid heartbeat (telemetry/backup/etc.).
                return {"status":"policy_receipt_rejected","operation_id":oid}
            if isinstance(accepted,dict) and accepted.get("status") in {"completed","failed","canceled"}:
                dayz_operation_client.clear_result(oid)
            else:
                return {"status":"policy_receipt_pending","operation_id":oid}
    command = repository.command_for_agent(agent_id,capabilities=capabilities)
    if not isinstance(command, dict):
        return {"status": "idle"}
    operation_id = str(command.get("operation_id") or "").strip()
    delivered=repository.mark_delivered(operation_id)
    if command.get("action") in policy_actions and (not isinstance(delivered,dict) or delivered.get("status")!="delivered"):
        return {"status":"idle"}
    previous_template = os.environ.get("CAPIVARA_MATERIALIZER_UNIT_TEMPLATE")
    os.environ["CAPIVARA_MATERIALIZER_UNIT_TEMPLATE"] = "dsm-hybrid-agent-materialize@{instance_id}.service"
    try:
        report = dayz_operation_client.handle_command(_hybrid_agent_config(root, agent_id), command)
    finally:
        if previous_template is None:
            os.environ.pop("CAPIVARA_MATERIALIZER_UNIT_TEMPLATE", None)
        else:
            os.environ["CAPIVARA_MATERIALIZER_UNIT_TEMPLATE"] = previous_template
    completed = repository.apply_result(agent_id, report)
    if isinstance(completed, dict) and str(completed.get("status") or "").lower() in {"completed","failed"}:
        dayz_operation_client.clear_result(operation_id)
    return {"status":str((completed or {}).get("status") or report.get("status") or "unknown"),"operation_id":operation_id,"instance_id":command.get("instance_id"),"action":command.get("action")}

def _ingest_hybrid_instance_observability(backend, agent_id: str, samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Project accepted Hybrid instance samples into the shared observability timeline."""
    from agent_heartbeat_api import _observability_from_heartbeat

    metrics = _observability_from_heartbeat(agent_id, {"instance_telemetry": samples})
    repository = ObservabilityRepository(backend)
    repository.initialize()
    return repository.ingest_agent_samples(agent_id, metrics)


def process_hybrid_instance_telemetry_cycle(backend, root: Path, agent_id: str) -> dict[str, Any]:
    """Collect and persist telemetry for instances owned by the embedded Hybrid Agent."""
    config = _hybrid_agent_config(root, agent_id, optional=True)
    if config is None:
        return {
            "status": "unavailable",
            "reason": "config_unavailable",
            "samples": 0,
            "accepted": 0,
            "rejected": 0,
        }

    telemetry = _instance_telemetry_module(root)
    samples = telemetry.collect_instance_telemetry(config)
    if not isinstance(samples, list):
        raise RuntimeError("Hybrid instance telemetry collector returned an invalid payload")

    repository = InstanceWorkspaceRepository(backend)
    repository.initialize()
    accepted = 0
    rejected = 0
    accepted_samples: list[dict[str, Any]] = []
    for sample in samples[:500]:
        if not isinstance(sample, dict):
            rejected += 1
            continue
        instance_id = str(sample.get("instance_id") or "").strip()
        if not instance_id:
            rejected += 1
            continue
        try:
            context = repository.instance_context(instance_id)
            if str(context.get("agent_id") or "") != agent_id:
                rejected += 1
                continue
            repository.record_telemetry(instance_id, sample)
            accepted += 1
            accepted_samples.append(dict(sample))
        except (KeyError, ValueError, PermissionError):
            rejected += 1

    _ingest_hybrid_instance_observability(backend, agent_id, accepted_samples)
    # Remote Agents publish the full backup inventory in their heartbeat
    # metadata. The Hybrid Agent shares this collector but must explicitly
    # publish its accepted samples as well; the customer storage summary reads
    # agents.metadata_json rather than the narrow telemetry history table.
    # Publish even an empty snapshot to avoid displaying stale inventory.
    from agent_heartbeat_api import _store_agent_metadata
    _store_agent_metadata(
        agent_id, {"instance_telemetry": accepted_samples}, backend=backend
    )
    return {
        "status": "completed",
        "samples": len(samples),
        "accepted": accepted,
        "rejected": rejected,
    }


def process_hybrid_instance_health_cycle(
    backend,
    root: Path,
    agent_id: str,
) -> dict[str, Any]:
    """Persist embedded Hybrid instance runtime health in Controller state."""
    config = _hybrid_agent_config(root, agent_id, optional=True)
    if config is None:
        return {
            "status": "unavailable",
            "reason": "config_unavailable",
            "samples": 0,
            "applied": 0,
            "healthy": 0,
            "degraded": 0,
            "unknown": 0,
        }

    runtime_health = _runtime_health_module(root)
    inventory = runtime_health.health_inventory(config)

    if not isinstance(inventory, list):
        raise RuntimeError(
            "Hybrid runtime health collector returned an invalid payload"
        )

    inventory = [
        dict(item)
        for item in inventory[:1000]
        if isinstance(item, dict)
    ]

    repository = AgentInstanceRuntimeHealthRepository(backend)
    repository.initialize()
    applied = repository.apply_inventory(agent_id, inventory)

    if not isinstance(applied, list):
        raise RuntimeError(
            "Hybrid runtime health repository returned an invalid result"
        )

    return {
        "status": "completed",
        "samples": len(inventory),
        "applied": len(applied),
        "healthy": sum(
            1
            for item in applied
            if str(item.get("health") or "").lower() == "healthy"
        ),
        "degraded": sum(
            1
            for item in applied
            if str(item.get("health") or "").lower() == "degraded"
        ),
        "unknown": sum(
            1
            for item in applied
            if str(item.get("health") or "").lower() == "unknown"
        ),
    }


def process_hybrid_configuration_cycle(
    backend,
    root: Path,
    agent_id: str,
) -> dict[str, Any]:
    """Round-trip Controller desired configuration through the embedded Hybrid Agent."""
    config = _hybrid_agent_config(root, agent_id, optional=True)
    if config is None:
        return {
            "status": "unavailable",
            "reason": "config_unavailable",
            "reported": 0,
            "commands": 0,
            "accepted": 0,
            "applied": 0,
            "failed": 0,
        }

    client = _configuration_client_module(root)
    repository = ConfigurationRepository(backend)
    repository.initialize()

    previous = client.configuration_state()
    if not isinstance(previous, list):
        raise RuntimeError("Hybrid configuration client returned an invalid state payload")
    previous = [item for item in previous if isinstance(item, dict)]
    reported = repository.record_agent_state(agent_id, previous)

    commands = repository.desired_for_agent(agent_id)
    if not isinstance(commands, list):
        raise RuntimeError("Hybrid configuration repository returned an invalid command payload")
    commands = [item for item in commands if isinstance(item, dict)]

    reports = client.apply_configuration_commands(commands)
    if not isinstance(reports, list):
        raise RuntimeError("Hybrid configuration client returned an invalid result payload")
    reports = [item for item in reports if isinstance(item, dict)]
    accepted = repository.record_agent_state(agent_id, reports)

    cache_inventory = _content_cache_inventory_module(root).snapshot()
    return {
        "status": "completed",
        "reported": reported,
        "commands": len(commands),
        "accepted": accepted,
        "cache": cache_inventory,
        "applied": sum(
            1 for item in reports
            if str(item.get("status") or "").lower() == "applied"
        ),
        "failed": sum(
            1 for item in reports
            if str(item.get("status") or "").lower() == "failed"
        ),
    }


def process_hybrid_content_cycle(
    backend,
    root: Path,
    agent_id: str,
) -> dict[str, Any]:
    """Round-trip Universal Content desired state through the embedded Hybrid Agent."""
    config = _hybrid_agent_config(root, agent_id, optional=True)
    if config is None:
        return {
            "status": "unavailable",
            "reason": "config_unavailable",
            "reported": 0,
            "commands": 0,
            "accepted": 0,
            "applied": 0,
            "failed": 0,
        }

    client = _content_client_module(root)
    repository = ContentRepository(backend)
    repository.initialize()

    previous = client.content_state()
    if not isinstance(previous, list):
        raise RuntimeError("Hybrid content client returned an invalid state payload")
    protected,transacting = repository.serverpack_content_fence(agent_id)
    held = _held_content_instance_ids() | transacting
    def allowed(item):
        key=(str(item.get("instance_id") or ""),str(item.get("content_id") or ""))
        return key[0] not in held and key not in protected
    previous = [item for item in previous if isinstance(item, dict) and allowed(item)]
    reported = repository.record_agent_state(agent_id, previous)

    commands = repository.desired_for_agent(agent_id)
    if not isinstance(commands, list):
        raise RuntimeError("Hybrid content repository returned an invalid command payload")
    # Double-check the fence after readback: a migration can be queued
    # between reporting the prior state and dispatching desired work.
    fresh_protected,fresh_transacting=repository.serverpack_content_fence(agent_id)
    protected |= fresh_protected
    held |= fresh_transacting
    commands = [item for item in commands if isinstance(item, dict) and allowed(item)]

    reports = client.apply_content_commands(config, commands)
    if not isinstance(reports, list):
        raise RuntimeError("Hybrid content client returned an invalid result payload")
    reports = [item for item in reports if isinstance(item, dict) and allowed(item)]
    accepted = repository.record_agent_state(agent_id, reports)

    return {
        "status": "completed",
        "reported": reported,
        "commands": len(commands),
        "accepted": accepted,
        "applied": sum(
            1 for item in reports
            if str(item.get("status") or "").lower() == "applied"
        ),
        "failed": sum(
            1 for item in reports
            if str(item.get("status") or "").lower()
            in {"failed", "security_scan_failed", "security_blocked", "rollback_failed"}
        ),
    }


def process_hybrid_yarax_admin_cycle(backend, root: Path, agent_id: str) -> dict[str, Any]:
    _instance_runtime_module(root)
    import yarax_admin_client
    repo = YaraXAdminOperationRepository(backend)
    repo.initialize()
    previous = yarax_admin_client.read_result()
    if isinstance(previous, dict):
        repo.apply_result(agent_id, previous)
        if str(previous.get("status") or "").lower() in {"completed", "failed"}:
            yarax_admin_client.clear_result(str(previous.get("operation_id") or ""))
    command = repo.command_for_agent(agent_id)
    if not isinstance(command, dict):
        return {"status": "idle"}
    report = yarax_admin_client.handle_command(command)
    repo.apply_result(agent_id, report)
    return {"status": report.get("status"), "operation_id": report.get("operation_id"), "action": report.get("action")}


def process_hybrid_backup_cycle(
    backend,
    root: Path,
    agent_id: str,
) -> dict[str, Any]:
    """Round-trip Universal Smart Backup commands for the embedded Hybrid Agent."""
    config = _hybrid_agent_config(root, agent_id, optional=True)
    if config is None:
        return {
            "status": "unavailable",
            "reason": "config_unavailable",
            "reported": 0,
            "commands": 0,
            "accepted": 0,
            "completed": 0,
            "failed": 0,
        }

    client = _backup_client_module(root)
    repository = BackupRepository(backend)
    repository.initialize()

    previous = client.backup_state()
    if not isinstance(previous, list):
        raise RuntimeError("Hybrid backup client returned an invalid state payload")
    previous = [item for item in previous if isinstance(item, dict)]
    reported = repository.record_agent_state(agent_id, previous)

    checkpoint_version = getattr(client, "CHECKPOINT_RETENTION_VERSION", None)
    capability = {"checkpoint_retention_supported": True} if type(checkpoint_version) is int and checkpoint_version == 1 else {}
    commands = repository.commands_for_agent(agent_id, root=root, **capability)
    if not isinstance(commands, list):
        raise RuntimeError("Hybrid backup repository returned an invalid command payload")
    commands = [item for item in commands if isinstance(item, dict)]

    reports = client.apply_backup_commands(config, commands)
    if not isinstance(reports, list):
        raise RuntimeError("Hybrid backup client returned an invalid result payload")
    reports = [item for item in reports if isinstance(item, dict)]

    accepted = repository.record_agent_state(agent_id, reports)

    return {
        "status": "completed",
        "reported": reported,
        "commands": len(commands),
        "accepted": accepted,
        "completed": sum(
            1 for item in reports
            if str(item.get("status") or "").lower() == "completed"
        ),
        "failed": sum(
            1 for item in reports
            if str(item.get("status") or "").lower() == "failed"
        ),
    }


def process_hybrid_minecraft_recovery_audit_cycle(backend, root: Path, agent_id: str) -> dict[str, Any]:
    """Audit verified journal statements without changing provisioning or runtime."""
    try:
        runtime = _instance_runtime_module(root)
        from runtime_operations import read_recovered_migration
        from minecraft_recovery_heartbeat_collector import collect_recovery_observations
        from minecraft_recovery_heartbeat_claims import validated_heartbeat_recovery_claims
        from minecraft_recovery_event_persistence import persist_recovery_claims
        state_dir = root / "runtime" / "hybrid-agent-state" / "instances"
        instance_ids = []
        for entry in sorted(state_dir.glob("*.json"))[:512]:
            instance_id = entry.stem
            if _SAFE_INSTANCE_ID.fullmatch(instance_id):
                instance_ids.append(instance_id)
        claims = collect_recovery_observations(
            instance_ids, agent_id=agent_id, read_operation=read_recovered_migration,
            read_instance=runtime.get_instance,
        )
        if not claims:
            return {"status": "idle", "accepted": 0, "created": 0}
        validated = validated_heartbeat_recovery_claims(
            backend, {"minecraft_recovery_observations": claims},
            authenticated_agent_id=agent_id,
        )
        stats = persist_recovery_claims(backend, validated)
        return {"status": "audited", **stats}
    except Exception:
        return {"status": "unavailable", "accepted": 0, "created": 0}



def process_hybrid_current_neoforge_attestation_cycle(backend, root: Path, agent_id: str) -> dict[str, Any]:
    """Collect and ownership-check current loader proof without persisting or clearing failures."""
    try:
        runtime = _instance_runtime_module(root)
        from minecraft_current_neoforge_collector import collect_current_neoforge_attestations
        from minecraft_current_neoforge_heartbeat_claims import current_attestations_from_heartbeat
        from minecraft_recovery_heartbeat_claims import owned_instance_ids_for_agent
        state_dir = root / "runtime" / "hybrid-agent-state" / "instances"
        instance_ids = [entry.stem for entry in sorted(state_dir.glob("*.json"))[:512]
                        if _SAFE_INSTANCE_ID.fullmatch(entry.stem)]
        collected = collect_current_neoforge_attestations(
            instance_ids, agent_id=agent_id, read_instance=runtime.get_instance)
        verified = current_attestations_from_heartbeat(
            {"minecraft_current_neoforge_attestations": collected},
            authenticated_agent_id=agent_id,
            owned_instance_ids=owned_instance_ids_for_agent(backend, agent_id=agent_id))
        if verified:
            from minecraft_current_neoforge_event_persistence import persist_current_neoforge_attestations
            stats = persist_current_neoforge_attestations(backend, verified)
            return {"status": "audited", "verified": len(verified), **stats}
        return {"status": "collected", "verified": 0}
    except Exception:
        return {"status": "unavailable", "verified": 0}


# Slow, read-only scan: never hash large modpacks every 30-second heartbeat.
_SERVERPACK_OBSERVATION_LAST_RUN = 0.0


def process_hybrid_serverpack_observation_cycle(backend, root: Path, agent_id: str) -> dict[str, Any]:
    global _SERVERPACK_OBSERVATION_LAST_RUN
    now=time.monotonic()
    if _SERVERPACK_OBSERVATION_LAST_RUN and now-_SERVERPACK_OBSERVATION_LAST_RUN<3600:
        return {"status":"throttled","checked":0,"verified":0}
    _SERVERPACK_OBSERVATION_LAST_RUN=now
    try:
        from minecraft_serverpack_hybrid_observer import collect_hybrid_serverpack_observations
        runtime=_instance_runtime_module(root)
        observed=collect_hybrid_serverpack_observations(
            backend,agent_id=agent_id,read_instance=runtime.get_instance,limit=1)
        from datetime import datetime, timezone
        from minecraft_serverpack_observation_events import persist_serverpack_runtime_observations
        stamp=datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
        stored=persist_serverpack_runtime_observations(
            backend,agent_id=agent_id,observations=observed,observed_at=stamp)
        return {"status":"observed","checked":len(observed),
                "verified":sum(x.get("status")=="physical_runtime_verified" for x in observed),
                "persisted":stored["created"],"observations":observed}
    except Exception:
        return {"status":"unavailable","checked":0,"verified":0}


def heartbeat_cycle(root: Path = ROOT, *, backend=None) -> dict[str, Any]:
    config = _read_shell_values(root / "config" / "agent.conf")
    if str(config.get("DSM_NODE_ROLE", "")).strip().lower() != "hybrid":
        return {"active": False, "reason": "not_hybrid"}

    node_id = str(config.get("DSM_NODE_ID", "")).strip()
    agent_id = str(config.get("AGENT_ID", "")).strip()
    if not node_id or not agent_id:
        return {"active": False, "reason": "identity_incomplete"}

    # Pause before even opening the database: local reconciliation and any
    # queued mutating cycles remain untouched while the root-owned hold exists.
    # Other worker.sh children are not fenced by this hook.
    hold = observe_no_drain_hold()
    if hold["active"]:
        return {"active": True, "agent_id": agent_id,
                "maintenance_hold": True, "reason": hold["reason"],
                "log_message": "hybrid reconciliation held for operator-controlled maintenance"}

    effective_backend = backend or backend_from_environment(_database_environment(root))
    local_reconcile_error = None
    try:
        result = reconcile_local_hybrid_runtime(
            RegistryRepository(effective_backend),
            root,
            node_id=node_id,
            agent_id=agent_id,
            hostname=socket.gethostname(),
            heartbeat_only=True,
        )
    except HybridRuntimePortBackfillError as exc:
        local_reconcile_error = str(exc)
        result = {
            "runtime_reconciled": False,
            "health_status": "degraded",
            "instance_port_reconcile": {
                "status": "failed",
                "error": local_reconcile_error,
            },
        }

    public_network = process_hybrid_public_network_cycle(effective_backend, root, agent_id)
    if local_reconcile_error is None:
        instance_reconcile = process_hybrid_instance_reconcile_cycle(root, agent_id)
        configuration = process_hybrid_configuration_cycle(effective_backend, root, agent_id)
        content = process_hybrid_content_cycle(effective_backend, root, agent_id)
        runtime_events = process_hybrid_runtime_event_cycle(effective_backend, root, agent_id)
        yarax_admin = process_hybrid_yarax_admin_cycle(effective_backend, root, agent_id)
        instance_runtime = process_hybrid_instance_runtime_cycle(effective_backend, root, agent_id)
        native_restart = process_hybrid_native_restart_cycle(effective_backend, root, agent_id)
        dayz_operation = process_hybrid_dayz_operation_cycle(effective_backend, root, agent_id)
        provisioning = process_hybrid_instance_provisioning_cycle(effective_backend, root, agent_id)
        game_data = process_hybrid_game_data_cycle(effective_backend, root, agent_id)
    else:
        # Keep destructive recovery/control-plane cleanup alive when one
        # instance's network migration cannot safely proceed. RuntimeSpec
        # reconciliation and mutating configuration/content/provisioning remain
        # fail-closed until the port conflict is resolved.
        instance_reconcile = {
            "status": "blocked",
            "reason": "instance_port_reconcile_failed",
            "instances": 0,
            "healthy": 0,
            "files_access_prepared": 0,
            "files_access_failed": 0,
        }
        configuration = {"status": "blocked", "applied": 0, "failed": 0}
        content = {"status": "blocked", "applied": 0, "failed": 0}
        runtime_events = {"status": "blocked", "accepted": 0, "rejected": 0}
        yarax_admin = {"status": "blocked"}
        instance_runtime = process_hybrid_instance_runtime_cycle(
            effective_backend,
            root,
            agent_id,
            allowed_actions={"stop", "remove"},
        )
        native_restart = {"status":"blocked","reason":"instance_port_reconcile_failed"}
        dayz_operation = {"status":"blocked","reason":"instance_port_reconcile_failed"}
        provisioning = {"status": "blocked"}
        game_data = {"state": {"status": "blocked"}}

    instance_telemetry = process_hybrid_instance_telemetry_cycle(effective_backend, root, agent_id)
    instance_health = process_hybrid_instance_health_cycle(effective_backend, root, agent_id)
    minecraft_recovery_audit = process_hybrid_minecraft_recovery_audit_cycle(effective_backend, root, agent_id)
    minecraft_current_neoforge = process_hybrid_current_neoforge_attestation_cycle(effective_backend, root, agent_id)
    minecraft_serverpack_observation = process_hybrid_serverpack_observation_cycle(effective_backend, root, agent_id)
    backup = process_hybrid_backup_cycle(effective_backend, root, agent_id)
    response = {
        "active": True,
        "agent_id": agent_id,
        "public_network": public_network,
        "instance_reconcile": instance_reconcile,
        "configuration": configuration,
        "content": content,
        "runtime_events": runtime_events,
        "yarax_admin": yarax_admin,
        "instance_runtime": instance_runtime,
        "native_restart": native_restart,
        "dayz_operation": dayz_operation,
        "instance_telemetry": instance_telemetry,
        "instance_health": instance_health,
        "minecraft_recovery_audit": minecraft_recovery_audit,
        "minecraft_current_neoforge": minecraft_current_neoforge,
        "minecraft_serverpack_observation": minecraft_serverpack_observation,
        "backup": backup,
        "provisioning": provisioning,
        "game_data": game_data,
        "local_reconcile_error": local_reconcile_error,
        **result,
    }
    game_state = game_data.get("state") if isinstance(game_data.get("state"), dict) else {}
    message = (
        f"hybrid heartbeat ok agent={agent_id} health={response.get('health_status')} "
        f"public_ipv4={public_network.get('public_ipv4') or 'unavailable'} "
        f"instance_reconcile={instance_reconcile.get('healthy', 0)}/{instance_reconcile.get('instances', 0)} "
        f"instance_files={instance_reconcile.get('files_access_prepared', 0)} "
        f"configuration={configuration.get('applied', 0)}a/{configuration.get('failed', 0)}f "
        f"content={content.get('applied', 0)}a/{content.get('failed', 0)}f "
        f"events={runtime_events.get('accepted', 0)}a/{runtime_events.get('rejected', 0)}r "
        f"yarax={yarax_admin.get('status', 'idle')} "
        f"instance_runtime={instance_runtime.get('status', 'idle')} "
        f"native_restart={native_restart.get('status', 'idle')} "
        f"dayz_operation={dayz_operation.get('status', 'idle')} "
        f"instance_telemetry={instance_telemetry.get('accepted', 0)} "
        f"instance_health={instance_health.get('healthy', 0)}/{instance_health.get('applied', 0)} "
        f"backup={backup.get('completed', 0)}c/{backup.get('failed', 0)}f "
        f"game_data={game_state.get('status', 'idle')}"
    )
    _append_hybrid_agent_log(root, message)
    try:
        from permission_reporting import pending_permission_audit, record_permission_report
        runtime = _instance_runtime_module(root)
        from permission_policy import execute_permission_command, periodic_permission_report
        owned = ()
        if os.environ.get("CAPIVARA_PERMISSION_AUTO_REPAIR") == "1":
            owned = (item["instance_id"] for item in runtime.list_instances(_hybrid_agent_config(root, agent_id))
                     if item.get("instance_id"))
        command = pending_permission_audit(effective_backend, agent_id)
        if command:
            config = _hybrid_agent_config(root, agent_id)
            report = execute_permission_command(command, lambda instance: runtime._owned(config, instance))
            record_permission_report(effective_backend, agent_id, report, command_id=command["id"])
        else:
            record_permission_report(effective_backend, agent_id,
                                     periodic_permission_report(agent_id, owned_instances=owned))
    except Exception:
        response["permission_report_unavailable"] = True
    try:
        response["published_log_lines"] = _publish_hybrid_agent_logs(
            effective_backend, root, agent_id
        )
    except Exception:
        response["published_log_lines"] = 0
    response["log_message"] = message
    return response



def tracked_heartbeat_cycle(root: Path = ROOT, *, backend=None) -> dict[str, Any]:
    """Protect the daemon/once heartbeat without changing its public function body."""
    with tracked_operation("hybrid_agent_worker", root=root) as admitted:
        if not admitted:
            return {"active": True, "maintenance_hold": True,
                    "reason": "root_owned_maintenance_hold",
                    "log_message": "hybrid reconciliation held for protected maintenance"}
        return heartbeat_cycle(root, backend=backend)


def _start_hybrid_latency_probe(root: Path):
    identity = _read_shell_values(root / "config" / "agent.conf")
    agent_id = identity.get("AGENT_ID", "").strip()
    url = configured_probes().get(agent_id)
    if identity.get("DSM_NODE_ROLE", "").strip().lower() != "hybrid" or not url:
        return None
    try:
        config = _hybrid_agent_config(root, agent_id, optional=True)
    except RuntimeError:
        return None
    settings = (config or {}).get("client_latency_probe")
    if not isinstance(settings, dict) or settings.get("public_url") != url:
        return None
    server = start_probe(settings)
    return (agent_id, server) if server is not None else None


def run_forever(root: Path = ROOT) -> None:
    global _latency_probe
    _latency_probe = _start_hybrid_latency_probe(root)
    while True:
        try:
            result = tracked_heartbeat_cycle(root)
            if result.get("active"):
                print(result.get("log_message") or "hybrid heartbeat ok", flush=True)
        except Exception as exc:
            message = f"hybrid heartbeat failed: {exc}"
            _append_hybrid_agent_log(root, message, error=True)
            print(message, file=sys.stderr, flush=True)
        time.sleep(INTERVAL_SECONDS)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "once":
        result = tracked_heartbeat_cycle(ROOT)
        print(result)
        return 0
    run_forever(ROOT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
