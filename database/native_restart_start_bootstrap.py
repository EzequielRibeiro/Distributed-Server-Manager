#!/usr/bin/env python3
"""Defer an authorized DayZ start until its startup-only countdown is prepared.

This is Controller-side ordering, not proof of game-side countdown or shutdown.
The Agent must independently verify stopped state before materializing XML.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

def _utc(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return parsed.astimezone(timezone.utc)


def _fail_queued_start(repository, command, reason):
    """Record dispatch failure without projecting a new game runtime state."""
    ph = repository.dialect.placeholder
    with repository.session(transaction=True) as session:
        session.execute(
            f"UPDATE agent_instance_commands SET status='failed', last_error={ph}, "
            f"completed_at={ph}, updated_at={ph} WHERE command_id={ph} "
            "AND instance_id=" + ph + " AND status='queued' AND action='start'",
            (
                str(reason)[:2000],
                datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                str(command["command_id"]), str(command["instance_id"]),
            ),
        )


def authorize_dispatch(repository, command, *, now=None):
    """Return True only if start can safely be sent to the owning Agent.

    Governs interval manual and scheduled starts. Fixed-time maintenance
    retains its existing checked preparation/start sequence.
    """
    if str(command.get("action") or "") != "start":
        return True
    if str(command.get("status") or "") not in {"queued", "delivered"}:
        return True

    ph = repository.dialect.placeholder
    with repository.session() as session:
        row = session.execute(
            "SELECT i.game_id, p.enabled, p.schedule_mode, p.interval_seconds, p.revision, s.next_due_at, s.active_run_id FROM instances i "
            "LEFT JOIN instance_maintenance_policy p ON p.instance_id=i.id "
            "LEFT JOIN instance_maintenance_state s ON s.instance_id=i.id "
            f"WHERE i.id={ph} AND i.agent_id={ph}",
            (str(command["instance_id"]), str(command["agent_id"])),
        ).fetchone()
    if row is None:
        _fail_queued_start(repository, command, "Instance/Agent binding is no longer valid")
        return False
    saved = command.get("parameters")
    # A manual start remains bound to its original typed preparation even
    # before its acknowledgement/authorization. Never bypass an outstanding
    # interval preparation when policy is disabled, switched or replaced.
    owned_preparation_id = None
    if command.get("requested_by") != "maintenance-worker":
        with repository.session() as session:
            owned = session.execute(
                "SELECT command_id,payload_json FROM native_restart_commands "
                f"WHERE instance_id={ph} AND agent_id={ph} AND requested_by={ph} "
                "AND strategy='dayz-shutdown-messages' LIMIT 2",
                (str(command["instance_id"]), str(command["agent_id"]), "interval-bootstrap:" + str(command["command_id"])),
            ).fetchall()
        if owned:
            from dayz_interval_dispatch import interval_policy
            try:
                if str(row["game_id"] or "").lower() != "dayz":
                    raise ValueError("preparation game mismatch")
                typed = interval_policy(row)
                payload = json.loads(owned[0]["payload_json"] or "null")
                if len(owned) != 1 or not isinstance(payload, dict) or any(payload.get(k) != v for k, v in typed.items()):
                    raise ValueError("preparation mismatch")
                owned_preparation_id = str(owned[0]["command_id"])
            except (KeyError, ValueError, TypeError):
                _fail_queued_start(repository, command, "DayZ interval bootstrap blocked: existing preparation no longer matches policy")
                return False
    if isinstance(saved, dict) and "native_interval_authorization" in saved and (
        str(row["game_id"] or "").lower() != "dayz" or not bool(row["enabled"])
        or row["schedule_mode"] != "interval"
    ):
        _fail_queued_start(repository, command, "DayZ interval policy changed after authorization")
        return False
    if str(row["game_id"] or "").lower() != "dayz" or not bool(row["enabled"]):
        return True

    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if row["schedule_mode"] == "interval":
        from dayz_interval_dispatch import authorize_interval_start
        return authorize_interval_start(repository, command, row, current, owned_preparation_id=owned_preparation_id)
    if str(command.get("requested_by") or "") == "maintenance-worker":
        return True
    try:
        due = _utc(row["next_due_at"])
    except (ValueError, TypeError):
        _fail_queued_start(repository, command, "DayZ maintenance schedule has no valid next due time")
        return False
    # Bootstrap a future startup window, never a stale or imminent countdown.
    if due <= current + timedelta(minutes=2) or due > current + timedelta(days=7):
        _fail_queued_start(
            repository, command,
            "DayZ native maintenance start bootstrap requires a window "
            "more than 2 minutes away and within 7 days; update schedule first",
        )
        return False

    start_created = _utc(command["created_at"])
    if current - start_created > timedelta(minutes=5):
        _fail_queued_start(
            repository, command, "DayZ native preparation was not confirmed within 5 minutes"
        )
        return False

    from dayz_native_restart_repository import DayZNativeRestartRepository, DayZNativeRestartCommandConflict
    native = DayZNativeRestartRepository(repository.backend)
    prepared = native.for_instance_due(str(command["instance_id"]), due)

    # An old XML preparation does not automatically survive a new stop/start.
    if prepared is not None:
        status = str(prepared.get("status") or "").lower()
        prepare_created = _utc(prepared["created_at"])
        if prepare_created >= start_created:
            if status == "completed" and prepared.get("completed_at"):
                envelope = prepared.get("result")
                payload = envelope.get("result") if isinstance(envelope, dict) else None
                try:
                    reported_due_matches = (
                        isinstance(payload, dict)
                        and _utc(payload.get("due_at")) == due
                    )
                except (TypeError, ValueError):
                    reported_due_matches = False
                if (
                    _utc(prepared["completed_at"]) >= start_created
                    and reported_due_matches
                    and payload.get("kind") == "CapivaraDayZNativeRestartPrepared"
                    and payload.get("materialized") is True
                    and str(prepared.get("strategy") or "") == "dayz-shutdown-messages"
                    and str(prepared.get("agent_id") or "") == str(command["agent_id"])
                ):
                    # A per-command, pathless proof is forwarded to the Agent.
                    # The Agent still validates its own mission and XML before start.
                    command["native_bootstrap"] = {
                        "command_id": str(prepared["command_id"]),
                        "due_at": due.isoformat().replace("+00:00", "Z"),
                    }
                    return True
                _fail_queued_start(
                    repository, command,
                    "DayZ native preparation acknowledgement is incomplete or mismatched",
                )
                return False
            if status in {"queued", "delivered"}:
                return False
            if status == "failed":
                _fail_queued_start(
                    repository, command,
                    "DayZ native maintenance preparation failed: "
                    + str(prepared.get("last_error") or "see Agent result"),
                )
                return False
            _fail_queued_start(repository, command, "Unrecognized DayZ native preparation state")
            return False
    # Never create a *new* countdown for a start that was already
    # delivered: the Agent may have received it and must see the same proof
    # on all redeliveries, not an unbound restart.
    if str(command.get("status") or "") == "delivered":
        return False
    try:
        native.enqueue(
            agent_id=str(command["agent_id"]),
            instance_id=str(command["instance_id"]),
            due_at=due,
            requested_by="instance-start-bootstrap",
        )
    except (DayZNativeRestartCommandConflict, ValueError, PermissionError) as exc:
        _fail_queued_start(repository, command, "DayZ native start bootstrap blocked: " + str(exc))
    return False


__all__ = ["authorize_dispatch"]
