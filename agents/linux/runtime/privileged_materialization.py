#!/usr/bin/env python3
"""Bridge unprivileged Agent provisioning to the root-owned materializer helper."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Any

import instance_runtime
from adapters import resolve_adapter
from runtime_events import emit_runtime_event
from runtime_spec import validate_runtime_spec


def _request_root() -> Path:
    return Path(instance_runtime.STATE_DIR) / "privileged-materialization"


def _token(value: Any, label: str = "instance_id", max_length: int = 191) -> str:
    text = str(value or "").strip()
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
    if not text or len(text) > max_length or any(ch not in allowed for ch in text):
        raise ValueError(f"invalid {label}")
    return text


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def _invoke(action: str, spec: dict[str, Any], **extra: Any) -> dict[str, Any]:
    instance_id = _token(spec["instance_id"])
    root = _request_root()
    request_path = root / f"{instance_id}.request.json"
    result_path = root / f"{instance_id}.result.json"
    try:
        result_path.unlink()
    except FileNotFoundError:
        pass
    _atomic_json(
        request_path,
        {
            "schema_version": 1,
            "kind": "CapivaraPrivilegedMaterializationRequest",
            "action": action,
            "instance_id": instance_id,
            "agent_id": spec["agent_id"],
            "spec": spec,
            **extra,
        },
    )
    completed = subprocess.run(
        ["systemctl", "start", os.environ.get("CAPIVARA_MATERIALIZER_UNIT_TEMPLATE", "capivara-agent-materialize@{instance_id}.service").format(instance_id=instance_id), "--no-pager"],
        capture_output=True,
        text=True,
        check=False,
        timeout=3600 if action in {"migrate-storage-copy", "minecraft-serverpack-build-candidate", "minecraft-serverpack-prepare-inputs", "minecraft-serverpack-swap-phase"} else 60,
    )
    if completed.returncode != 0:
        helper_error = None
        try:
            failed_result = json.loads(result_path.read_text(encoding="utf-8"))
            if isinstance(failed_result, dict):
                helper_error = str(failed_result.get("error") or "").strip()
        except (OSError, ValueError):
            helper_error = None
        detail = helper_error or completed.stderr or completed.stdout or "privileged materializer helper failed"
        raise RuntimeError(str(detail)[:2000])
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"privileged materializer returned no valid result: {exc}") from exc
    if not isinstance(result, dict) or str(result.get("status") or "") != "completed":
        raise RuntimeError(str((result or {}).get("error") or "privileged materializer failed")[:2000])
    operation = result.get("operation")
    if not isinstance(operation, dict):
        raise RuntimeError("privileged materializer returned invalid operation")
    return operation


def sync_private_content(config: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    """Delegate isolated Minecraft content writes to the checked root helper."""
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    if str(normalized.get("game_id") or "").lower() != "minecraft" or not str(
        normalized.get("environment_id") or ""
    ).lower().startswith("minecraft.java."):
        raise ValueError("privileged content synchronization requires Minecraft Java")
    result = _invoke("sync-minecraft-content", normalized)
    files = result.get("content_files")
    if not isinstance(files, list) or any(not isinstance(item, str) for item in files):
        raise RuntimeError("privileged Minecraft content synchronization returned invalid files")
    return files


def prepare_minecraft_serverpack_inputs(
    config: dict[str, Any], spec: dict[str, Any], *,
    migration: dict[str, Any], selection: dict[str, Any],
) -> dict[str, Any]:
    """Prepare customer content through the constrained materializer."""
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    if (str(normalized.get("game_id") or "").lower() != "minecraft"
            or str(normalized.get("environment_id") or "").lower() != "minecraft.java.neoforge"):
        raise ValueError("Server Pack input preparation requires Minecraft Java NeoForge")
    return _invoke("minecraft-serverpack-prepare-inputs", normalized,
                   migration=migration, selection=selection)


def build_minecraft_serverpack_candidate(
    config: dict[str, Any], spec: dict[str, Any], *,
    loader_seed: str, target_loader_version: str,
) -> dict[str, Any]:
    """Build a Server Pack candidate through the validated root materializer."""
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    if (str(normalized.get("game_id") or "").lower() != "minecraft"
            or str(normalized.get("environment_id") or "").lower() != "minecraft.java.neoforge"):
        raise ValueError("Server Pack candidate requires Minecraft Java NeoForge")
    return _invoke(
        "minecraft-serverpack-build-candidate", normalized,
        loader_seed=str(loader_seed),
        target_loader_version=str(target_loader_version),
    )


def minecraft_serverpack_swap_phase(
    config: dict[str, Any], spec: dict[str, Any], phase: str, **evidence: Any,
) -> dict[str, Any]:
    """Run a fixed journal/swap phase in the privileged materializer."""
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    if (str(normalized.get("game_id") or "").lower() != "minecraft"
            or str(normalized.get("environment_id") or "").lower() != "minecraft.java.neoforge"):
        raise ValueError("Server Pack swap requires Minecraft Java NeoForge")
    if phase not in {"prepare", "switch", "commit", "recover", "archive-committed", "cleanup-finalized", "archive-recovered", "cleanup-recovered"}:
        raise ValueError("unsupported Server Pack migration phase")
    return _invoke("minecraft-serverpack-swap-phase", normalized, phase=phase, **evidence)


def migrate_storage_copy(config: dict[str, Any], spec: dict[str, Any], *, target_root: str) -> dict[str, Any]:
    """Legacy Agent-wide root migration copy; target root is validated by the root helper."""
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    return _invoke("migrate-storage-copy", normalized, target_root=str(target_root))


def migrate_storage_pool_copy(
    config: dict[str, Any],
    spec: dict[str, Any],
    *,
    target_storage_pool_id: str,
    migration_id: str,
) -> dict[str, Any]:
    """Per-instance pool migration; root helper resolves the target pool from local policy."""
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    return _invoke(
        "migrate-storage-copy",
        normalized,
        target_storage_pool_id=_token(target_storage_pool_id, "target_storage_pool_id", 64),
        migration_id=_token(migration_id, "migration_id"),
    )


def prepare_dayz_customer_read_access(
    config: dict[str, Any], spec: dict[str, Any], relative_path: str,
) -> dict[str, Any]:
    """Request narrowly scoped, read-only directory access through the root helper."""
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    if str(normalized.get("game_id") or "").lower() != "dayz":
        raise ValueError("DayZ customer read access requires a DayZ instance")
    return _invoke(
        "prepare-dayz-customer-read-access", normalized, relative_path=relative_path,
    )


def repair_dayz_dlc_ownership(config: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Delegate managed DayZ DLC ownership to the validated root materializer."""
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    if str(normalized.get("game_id") or "").lower() != "dayz":
        raise ValueError("DayZ DLC repair requires a DayZ instance")
    return _invoke("repair-dayz-dlc-ownership", normalized)


def apply_dayz_battleye(config: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Only update the private BattlEye directory and owned unit of a stopped DayZ."""
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    if str(normalized.get("game_id") or "").lower() != "dayz":
        raise ValueError("BattlEye apply requires DayZ")
    # The narrow helper owns the unit + RuntimeSpec transaction together so
    # a failed state write cannot leave the unit changed and state stale.
    return _invoke("apply-dayz-battleye", normalized)


def materialize(config: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    agent_id = str(config.get("agent_id") or "").strip()
    normalized = validate_runtime_spec(spec, expected_agent_id=agent_id)
    emit_runtime_event(
        Path(instance_runtime.STATE_DIR), "INSTANCE_RUNTIME_MATERIALIZING",
        instance_id=normalized["instance_id"], agent_id=agent_id,
    )
    try:
        operation = _invoke("apply", normalized)
        record = instance_runtime.register_instance({**normalized, "observed_state": "unknown", "materialized": True})
        event = emit_runtime_event(
            Path(instance_runtime.STATE_DIR), "INSTANCE_RUNTIME_READY",
            instance_id=normalized["instance_id"], agent_id=agent_id,
            data={"adapter": normalized["adapter"], "changed": bool(operation.get("changed"))},
        )
        return {"spec": normalized, "instance": record, "operation": operation, "event": event}
    except Exception as exc:
        emit_runtime_event(
            Path(instance_runtime.STATE_DIR), "INSTANCE_RUNTIME_FAILED",
            instance_id=normalized["instance_id"], agent_id=agent_id,
            data={"phase": "privileged-materialize", "error": str(exc)[:2000]},
        )
        raise


def remove(config: dict[str, Any], instance_id: str) -> dict[str, Any]:
    from privileged_firewall import remove as remove_firewall

    record = instance_runtime._owned(config, instance_id)
    normalized = validate_runtime_spec(record, expected_agent_id=str(config.get("agent_id") or ""))
    adapter = resolve_adapter(normalized)
    state = adapter.status(normalized)
    stopped = adapter.stop(normalized) if bool(state.get("running")) else None

    # Remove externally reachable rules only after the process is stopped.
    # If firewall cleanup fails, keep materialization/registration intact so
    # the operation can be retried safely.
    firewall = remove_firewall(normalized)

    operation = _invoke("remove", normalized)
    try:
        instance_runtime._instance_path(instance_id).unlink()
    except FileNotFoundError:
        pass
    event = emit_runtime_event(
        Path(instance_runtime.STATE_DIR), "INSTANCE_RUNTIME_REMOVED",
        instance_id=normalized["instance_id"], agent_id=normalized["agent_id"],
        data={"changed": bool(operation.get("changed"))},
    )
    return {
        "instance_id": normalized["instance_id"],
        "stop": stopped,
        "firewall": firewall,
        "operation": operation,
        "event": event,
    }


__all__ = ["materialize", "sync_private_content", "migrate_storage_copy", "migrate_storage_pool_copy", "remove"]
