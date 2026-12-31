#!/usr/bin/env python3
"""Fail-closed gate for the startup-only DayZ shutdown message configuration."""
from __future__ import annotations
from typing import Any, Mapping

def require_stopped_instance(view: Mapping[str, Any] | None) -> None:
    """Require an Agent-local runtime observation, not a persisted desired state.

    This check must run under the per-instance lifecycle lock to prevent a
    concurrent DSM start from racing with the messages.xml materialization.
    """
    state = view.get("adapter_state") if isinstance(view, Mapping) else None
    if (
        not isinstance(state, Mapping)
        or state.get("available") is not True
        or str(state.get("active_state") or "").strip().lower() != "inactive"
        or str(view.get("observed_state") or "").strip().lower() != "stopped"
    ):
        raise RuntimeError(
            "DayZ native restart preparation requires a verified stopped instance; "
            "messages.xml is startup-only and no running-process countdown is guaranteed"
        )


def require_prepared_start(
    record: Mapping[str, Any],
    requirement: Mapping[str, Any],
    history: Mapping[str, Any] | None,
) -> None:
    """Ensure the ACK still describes the mission/XML at authorized start.

    Must run inside lifecycle:start lock. This is a configuration check,
    not evidence that the game supports or loaded native shutdown.
    """
    from datetime import datetime, timedelta, timezone
    from xml.etree import ElementTree as ET
    from dayz_messages import MANAGED_TEXT, interval_policy_for_command, native_restart_plan

    def utc(value):
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
                str(value or "").replace("Z", "+00:00")
            )
        except (TypeError, ValueError) as exc:
            raise RuntimeError("DayZ native start requires a valid due_at") from exc
        if parsed.tzinfo is None:
            raise RuntimeError("DayZ native start requires a timezone-aware due_at")
        return parsed.astimezone(timezone.utc)

    if not isinstance(requirement, Mapping) or not isinstance(history, Mapping):
        raise RuntimeError("DayZ native start lacks Agent-local preparation history")
    if str(requirement.get("command_id") or "") != str(history.get("command_id") or ""):
        raise RuntimeError("DayZ native start command ID does not match preparation")
    if str(history.get("status") or "") != "completed" or (
        str(history.get("instance_id") or "") != str(record.get("instance_id") or "")
    ):
        raise RuntimeError("DayZ native start has no completed preparation for this instance")
    payload = history.get("result")
    if not isinstance(payload, Mapping) or (
        payload.get("kind") != "CapivaraDayZNativeRestartPrepared"
        or payload.get("materialized") is not True
    ):
        raise RuntimeError("DayZ native start preparation result is incomplete")
    due = utc(requirement.get("due_at"))
    if utc(payload.get("due_at")) != due:
        raise RuntimeError("DayZ native start preparation due_at mismatch")
    current = datetime.now(timezone.utc)
    if due <= current + timedelta(seconds=30) or due > current + timedelta(days=7):
        raise RuntimeError("DayZ native start due_at is expired, imminent or too far away")
    generated = utc(history.get("generated_at"))
    if generated > current + timedelta(seconds=30) or current - generated > timedelta(minutes=5):
        raise RuntimeError("DayZ native start preparation acknowledgement is stale")
    try:
        deadline = int(payload.get("deadline_minutes"))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("DayZ native start countdown value is invalid") from exc
    # Both the authorization and the local receipt must agree. A legacy
    # non-interval authorization cannot silently consume an interval receipt.
    expected_policy = requirement.get("interval_policy")
    actual_policy = payload.get("interval_policy")
    if expected_policy is not None or actual_policy is not None:
        if not isinstance(expected_policy, Mapping) or not isinstance(actual_policy, Mapping):
            raise RuntimeError("DayZ interval preparation policy is missing")
        expected = interval_policy_for_command({"payload": dict(expected_policy)})
        actual = interval_policy_for_command({"payload": dict(actual_policy)})
        if (
            expected is None or expected != actual
            or expected != dict(expected_policy) or actual != dict(actual_policy)
            or "policy_revision" not in expected
            or deadline != expected["interval_seconds"] // 60
        ):
            raise RuntimeError("DayZ interval preparation policy or deadline mismatch")
    if not (1 <= deadline <= 10080):
        raise RuntimeError("DayZ native start countdown outside allowed limits")
    plan = native_restart_plan(dict(record), deadline)
    if str(plan.mission) != str(payload.get("mission") or ""):
        raise RuntimeError("DayZ native start mission changed after preparation")
    try:
        root = ET.parse(plan.messages_path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise RuntimeError("DayZ native start messages.xml is unavailable or invalid") from exc
    found = [
        item for item in root.findall("message")
        if str(item.findtext("text") or "").strip() == MANAGED_TEXT
        and str(item.findtext("shutdown") or "").strip() == "1"
        and str(item.findtext("deadline") or "").strip() == str(deadline)
    ]
    if root.tag != "messages" or len(found) != 1:
        raise RuntimeError("DayZ native start messages.xml was changed after preparation")
    if payload.get("configuration_sha256") is not None:
        from dayz_messages import startup_configuration_sha256
        if startup_configuration_sha256(dict(record), deadline) != payload["configuration_sha256"]:
            raise RuntimeError("DayZ native startup configuration changed after preparation")



def systemd_interval_start_proof(
    requirement: Mapping[str, Any], operation: Mapping[str, Any], *,
    start_requested_monotonic_us: int, observed_monotonic_us: int, observed_at,
) -> dict[str, Any] | None:
    """Return process-start evidence, never infer startup from an idempotent ACK.

    systemd's monotonic process timestamp is translated using the local Agent
    clock observed at receipt creation. It is not evidence of game XML loading.
    Missing or stale evidence returns None; the Controller must not arm it.
    """
    from datetime import timedelta
    import re

    if not isinstance(operation, Mapping) or (
        operation.get("action") != "start"
        or operation.get("changed") is not True
        or operation.get("idempotent") is not False
    ):
        return None
    state = operation.get("state")
    if not isinstance(state, Mapping) or (
        state.get("available") is not True or state.get("active_state") != "active"
    ):
        return None
    pid = state.get("main_pid")
    invocation = state.get("invocation_id")
    started = state.get("main_start_monotonic_us")
    boot_id = state.get("boot_id")
    if (
        type(pid) is not int or pid <= 0
        or not isinstance(invocation, str)
        or not re.fullmatch(r"[0-9a-fA-F]{32}", invocation)
        or invocation == "0" * 32
        or not isinstance(boot_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", boot_id)
        or boot_id == "0" * 32
        or state.get("exec_main_pid") != pid
        or type(started) is not int
        or not 0 < start_requested_monotonic_us <= started <= observed_monotonic_us
        or observed_at.tzinfo is None
    ):
        return None
    actual_start = observed_at - timedelta(microseconds=observed_monotonic_us - started)
    return {
        "preparation_command_id": str(requirement["command_id"]),
        "preparation_due_at": str(requirement["due_at"]),
        "interval_policy": dict(requirement["interval_policy"]),
        "main_pid": pid,
        "invocation_id": invocation,
        "boot_id": boot_id,
        "main_start_monotonic_us": started,
        "started_at": actual_start.isoformat().replace("+00:00", "Z"),
        "source": "systemd-exec-main-start-monotonic",
    }


__all__ = ["require_stopped_instance", "require_prepared_start", "systemd_interval_start_proof"]
