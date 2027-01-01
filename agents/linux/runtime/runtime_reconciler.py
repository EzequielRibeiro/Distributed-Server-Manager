#!/usr/bin/env python3
"""Continuous desired/observed reconciliation and safe recovery for Agent runtimes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
from typing import Any

import game_runtime
import instance_runtime
import privileged_materialization
import runtime_materialization
from adapters import resolve_adapter
from materializers import resolve_materializer
from runtime_events import emit_runtime_event
from runtime_limits import runtime_limits
from runtime_metrics import increment, observe_duration
from runtime_operations import runtime_operation
from game_update_admission import UpdateAdmissionBusy
from runtime_spec import validate_runtime_spec

DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_BASE_BACKOFF_SECONDS = 15
DEFAULT_MAX_BACKOFF_SECONDS = 300


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime | None = None) -> str:
    return (value or _now()).isoformat().replace("+00:00", "Z")


def _parse(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _settings(config: dict[str, Any]) -> tuple[int, int, int]:
    limits = runtime_limits(config)
    configured = max(1, int(config.get("reconcile_failure_threshold", DEFAULT_FAILURE_THRESHOLD)))
    threshold = min(configured, limits.max_reconcile_retries)
    base = max(1, int(config.get("reconcile_base_backoff_seconds", DEFAULT_BASE_BACKOFF_SECONDS)))
    maximum = max(base, int(config.get("reconcile_max_backoff_seconds", DEFAULT_MAX_BACKOFF_SECONDS)))
    return threshold, base, maximum


def _event(event_type: str, record: dict[str, Any], data: dict[str, Any] | None = None) -> None:
    emit_runtime_event(
        Path(instance_runtime.STATE_DIR), event_type,
        instance_id=str(record["instance_id"]), agent_id=str(record["agent_id"]), data=dict(data or {}),
    )


def _save(record: dict[str, Any], *, status: str, observed_state: str | None = None, drift: str | None = None,
          retry_count: int = 0, next_retry_at: str | None = None, error: str | None = None,
          recovery_action: str | None = None) -> dict[str, Any]:
    body = dict(record)
    if observed_state is not None:
        body["observed_state"] = observed_state
    body["reconcile_status"] = status
    body["reconcile_retry_count"] = int(retry_count)
    body["reconcile_last_attempt_at"] = _stamp()
    body["reconcile_next_retry_at"] = next_retry_at
    body["reconcile_last_error"] = error
    body["reconcile_drift"] = drift
    body["reconcile_last_action"] = recovery_action
    if status == "healthy":
        body["reconcile_last_success_at"] = _stamp()
    return instance_runtime.register_instance(body)


def _backoff(config: dict[str, Any], retry_count: int) -> int:
    _, base, maximum = _settings(config)
    return min(maximum, base * (2 ** max(0, retry_count - 1)))


def _failure(config: dict[str, Any], record: dict[str, Any], exc: Exception, *, drift: str | None = None) -> dict[str, Any]:
    retries = int(record.get("reconcile_retry_count") or 0) + 1
    threshold, _, _ = _settings(config)
    delay = _backoff(config, retries)
    next_retry = _stamp(_now() + timedelta(seconds=delay))
    status = "degraded" if retries >= threshold else "retry_wait"
    error = str(exc)[:2000]
    # A failed reconciliation must not preserve a historic "running" observation.
    # Query the adapter for fresh evidence, failing closed when it is unavailable.
    observed = "unknown"
    try:
        adapter_state = instance_runtime._adapter_state(record)
        observed = instance_runtime._observed_state(adapter_state, "unknown")
    except Exception:
        pass
    updated = _save(record, status=status, observed_state=observed, drift=drift,
                    retry_count=retries, next_retry_at=next_retry, error=error)
    increment("reconcile_failed")
    if status == "degraded":
        increment("instance_degraded")
    _event("INSTANCE_DEGRADED" if status == "degraded" else "INSTANCE_RECONCILE_FAILED", updated,
           {"retry_count": retries, "next_retry_at": next_retry, "error": error, "drift": drift})
    return {"instance_id": record["instance_id"], "status": status, "retry_count": retries,
            "next_retry_at": next_retry, "error": error, "drift": drift}


def _reconcile_locked(config: dict[str, Any], record: dict[str, Any], normalized: dict[str, Any]) -> dict[str, Any]:
    drift: str | None = None
    recovered = False
    recovery_action: str | None = None
    try:
        # Reload under the operation lock (the caller's snapshot may predate
        # interval preparation or a Controller lifecycle command).
        record=instance_runtime._owned(config,normalized["instance_id"])
        normalized=validate_runtime_spec(record,expected_agent_id=str(config.get("agent_id") or ""))
        from profiles.registry import automatic_start_hold_reason
        reason=automatic_start_hold_reason(instance_runtime.STATE_DIR,record) if normalized["desired_state"]=="running" else None
        if reason:
            observed=instance_runtime._observed_state(instance_runtime._adapter_state(record),"unknown")
            if observed!="running":
                _save(record,status="held",observed_state=observed,drift=reason)
                return {"instance_id":normalized["instance_id"],"status":"held","reason":reason,
                        "desired_state":"running","observed_state":observed,"recovered":False}
        migrated_spec, migrated = game_runtime.migrate_runtime_spec(config, record)
        if migrated:
            from_version = int(record.get("profile_version") or 1)
            to_version = int(migrated_spec.get("profile_version") or 1)
            drift = "profile_outdated"
            increment("drift_detected")
            _event("INSTANCE_DRIFT_DETECTED", record, {
                "drift": drift, "profile": migrated_spec.get("profile"),
                "from_version": from_version, "to_version": to_version,
            })
            materialized_profile = privileged_materialization.materialize(config, migrated_spec)
            record = instance_runtime._owned(config, normalized["instance_id"])
            normalized = validate_runtime_spec(record, expected_agent_id=str(config.get("agent_id") or ""))
            recovered = True
            recovery_action = "profile_migrate"
            increment("runtime_profile_migrated")
            _event("INSTANCE_RUNTIME_PROFILE_MIGRATED", record, {
                "profile": record.get("profile"), "from_version": from_version, "to_version": to_version,
                "changed": bool((materialized_profile.get("operation") or {}).get("changed")),
            })

        materializer = resolve_materializer(normalized)
        materialized = materializer.inspect(normalized)
        if materialized.get("exists") and not materialized.get("owned"):
            drift = "ownership_violation"
            increment("drift_detected")
            _event("INSTANCE_DRIFT_DETECTED", normalized, {"drift": drift})
            raise PermissionError("runtime ownership validation failed; automatic repair refused")
        if not materialized.get("exists"):
            drift = "runtime_missing"
        elif not materialized.get("matches"):
            drift = "runtime_modified"
        if drift and drift != "profile_outdated":
            increment("drift_detected")
            _event("INSTANCE_DRIFT_DETECTED", normalized, {"drift": drift})
            privileged_materialization.materialize(config, normalized)
            recovered = True
            recovery_action = "rematerialize"

        adapter = resolve_adapter(normalized)
        before = adapter.status(normalized)
        observed_before = instance_runtime._observed_state(before, record.get("observed_state"))
        desired = normalized["desired_state"]
        if desired == "running" and observed_before != "running":
            if drift is None:
                drift = "process_not_running"
                increment("drift_detected")
                _event("INSTANCE_DRIFT_DETECTED", normalized, {"drift": drift, "observed_state": observed_before})
            if recovery_action is None:
                recovery_action = "start"
            recovered = True
        elif desired == "stopped" and observed_before == "running":
            if drift is None:
                drift = "unexpected_running"
                increment("drift_detected")
                _event("INSTANCE_DRIFT_DETECTED", normalized, {"drift": drift, "observed_state": observed_before})
            if recovery_action is None:
                recovery_action = "stop"
            recovered = True

        result = runtime_materialization.reconcile(config, normalized["instance_id"])
        observed = str(result.get("observed_state") or "unknown")
        if result.get("deferred") and result.get("start_held") is True:
            reason=str(result.get("reason") or "automatic_start_held")
            latest=instance_runtime._owned(config,normalized["instance_id"])
            _save(latest,status="held",observed_state=observed,drift=reason)
            return {"instance_id":normalized["instance_id"],"status":"held","reason":reason,
                    "desired_state":desired,"observed_state":observed,"recovered":False}
        if recovery_action == "start" and desired == "running" and observed == "running":
            runtime_id = str(normalized.get("runtime_id") or "").strip().lower()
            default_seconds = 20 if runtime_id.startswith("dayz.") else 0
            try:
                stabilize_seconds = max(0, min(int(config.get("reconcile_start_stabilize_seconds", default_seconds)), 300))
            except (TypeError, ValueError):
                stabilize_seconds = default_seconds
            if stabilize_seconds:
                deadline = time.monotonic() + stabilize_seconds
                while time.monotonic() < deadline:
                    time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
                    confirmation = adapter.status(normalized)
                    observed = instance_runtime._observed_state(confirmation, observed)
                    if observed != "running":
                        raise RuntimeError(f"runtime failed during start stabilization: observed={observed}")
        converged = (desired == "running" and observed == "running") or (desired == "stopped" and observed == "stopped")
        if not converged:
            raise RuntimeError(f"runtime did not converge: desired={desired} observed={observed}")
        latest = instance_runtime._owned(config, normalized["instance_id"])
        updated = _save(latest, status="healthy", observed_state=observed, drift=None, retry_count=0,
                        next_retry_at=None, error=None, recovery_action=recovery_action)
        if recovered:
            increment("instance_recovered")
        increment("reconcile_completed")
        if recovered:
            _event("INSTANCE_RECOVERED", updated, {"desired_state": desired, "observed_state": observed, "action": recovery_action})
        return {"instance_id": normalized["instance_id"], "status": "healthy", "desired_state": desired,
                "observed_state": observed, "recovered": recovered, "action": recovery_action, "retry_count": 0}
    except Exception as exc:
        latest = instance_runtime.get_instance(normalized["instance_id"]) or record
        return _failure(config, latest, exc, drift=drift)


def _archive_recovered_metadata(config, normalized):
    if normalized.get("environment_id") != "minecraft.java.neoforge":
        return
    from runtime_operations import read_recovered_migration
    recovery = read_recovered_migration(normalized["instance_id"])
    if not isinstance(recovery, dict) or not isinstance(recovery.get("recovery"), dict):
        return
    if not recovery["recovery"].get("cleanup_journal_sha256"):
        return
    from minecraft_serverpack_recovered_cleanup import archive_due
    if archive_due(Path(normalized["instance_state_root"]), recovery):
        receipt = privileged_materialization.minecraft_serverpack_swap_phase(
            config, normalized, "archive-recovered")
        if receipt.get("status") != "archived":
            raise RuntimeError("recovery journal archival not confirmed")


def _deferred_recovered_cleanup(config, normalized, result):
    """Retire a proven failed candidate only after desired state converged.

    The outer runtime_operation still holds the per-instance lock. Cleanup
    failure is not lifecycle drift and cannot stop or restart the game.
    """
    if (result.get("status") != "healthy" or result.get("observed_state") not in {"running", "stopped"}
            or normalized.get("environment_id") != "minecraft.java.neoforge"):
        return
    try:
        from runtime_operations import read_recovered_migration
        recovery = read_recovered_migration(normalized["instance_id"])
        if not isinstance(recovery, dict) or not isinstance(recovery.get("recovery"), dict):
            return
        if not recovery["recovery"].get("cleanup_journal_sha256"):
            return
        from minecraft_serverpack_recovered_cleanup import cleanup_due
        if cleanup_due(Path(normalized["instance_state_root"]), recovery):
            receipt = privileged_materialization.minecraft_serverpack_swap_phase(
                config, normalized, "cleanup-recovered")
            result["recovery_cleanup"] = receipt.get("status", "pending")
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        result["recovery_cleanup"] = "pending"
        result["recovery_cleanup_error"] = type(exc).__name__


def reconcile_instance(config: dict[str, Any], instance_id: str, *, force: bool = False) -> dict[str, Any]:
    record = instance_runtime._owned(config, instance_id)
    normalized = validate_runtime_spec(record, expected_agent_id=str(config.get("agent_id") or ""))
    retry_at = _parse(record.get("reconcile_next_retry_at"))
    if not force and retry_at is not None and retry_at > _now():
        return {"instance_id": normalized["instance_id"], "status": str(record.get("reconcile_status") or "retry_wait"),
                "retry_count": int(record.get("reconcile_retry_count") or 0), "next_retry_at": _stamp(retry_at), "skipped": True}
    started = time.monotonic()
    limits = runtime_limits(config)
    try:
        with runtime_operation(config, normalized["instance_id"], "reconcile", lock_timeout_seconds=limits.lock_timeout_seconds):
            _archive_recovered_metadata(config, normalized)
            result = _reconcile_locked(config, record, normalized)
            _deferred_recovered_cleanup(config, normalized, result)
    except UpdateAdmissionBusy:
        # Expected contention with a game update is not reconciliation drift.
        # Do not rewrite the instance record outside the update's admission.
        result = {"instance_id": normalized["instance_id"], "status": "held",
                  "reason": "game_update_admission", "skipped": True}
    except Exception as exc:
        latest = instance_runtime.get_instance(normalized["instance_id"]) or record
        result = _failure(config, latest, exc, drift="operation_conflict")
    observe_duration("reconcile", int((time.monotonic() - started) * 1000))
    return result


def reconcile_all(config: dict[str, Any], *, force: bool = False, skip_instance_ids: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for item in instance_runtime.list_instances(config):
        instance_id = str(item.get("instance_id") or "")
        if not instance_id:
            continue
        if instance_id in skip_instance_ids:
            results.append({"instance_id": instance_id, "status": "held", "reason": "operator_content_activation_quiescence"})
            continue
        try:
            results.append(reconcile_instance(config, instance_id, force=force))
        except Exception as exc:
            results.append({"instance_id": instance_id, "status": "failed", "error": str(exc)[:2000]})
    return results


def reconciliation_inventory(config: dict[str, Any]) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    for item in instance_runtime.list_instances(config):
        instance_id = str(item.get("instance_id") or "")
        record = instance_runtime.get_instance(instance_id) if instance_id else None
        if not record:
            continue
        values.append({"instance_id": instance_id, "desired_state": record.get("desired_state"),
                       "observed_state": record.get("observed_state", "unknown"),
                       "reconcile_status": record.get("reconcile_status", "unknown"),
                       "retry_count": int(record.get("reconcile_retry_count") or 0),
                       "last_attempt_at": record.get("reconcile_last_attempt_at"),
                       "last_success_at": record.get("reconcile_last_success_at"),
                       "next_retry_at": record.get("reconcile_next_retry_at"),
                       "last_error": record.get("reconcile_last_error"), "drift": record.get("reconcile_drift")})
    return values


__all__ = ["reconcile_all", "reconcile_instance", "reconciliation_inventory"]
