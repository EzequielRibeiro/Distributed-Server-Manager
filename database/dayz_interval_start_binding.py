"""Pure Controller validation for an interval preparation/start binding.

This does not mutate schedules: callers must persist the validated binding
and effective due atomically, under an unchanged maintenance-policy revision.
"""
from datetime import datetime, timedelta, timezone
import re


def _utc(value):
    parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def interval_start_binding(policy, preparation, start):
    """Compute the effective due only from a fresh correlated systemd startup."""
    seconds = policy.get("interval_seconds")
    revision = policy.get("revision")
    if (
        policy.get("enabled") is not True or policy.get("schedule_mode") != "interval"
        or type(seconds) is not int or not 3600 <= seconds <= 604800 or seconds % 60
        or type(revision) is not int or revision < 1
    ):
        raise ValueError("invalid enabled DayZ interval policy")
    expected = {"schedule_mode": "interval", "interval_seconds": seconds, "policy_revision": revision}
    prep_envelope = preparation.get("result") or {}
    prep = prep_envelope.get("result") or {}
    start_envelope = start.get("result") or {}
    lifecycle = start_envelope.get("result") or {}
    proof = lifecycle.get("native_interval_start_proof") or {}
    operation = lifecycle.get("operation") or {}
    state = operation.get("state") or {}
    typed = preparation.get("payload") or {}
    if (
        preparation.get("status") != "completed" or start.get("status") != "completed"
        or preparation.get("strategy") != "dayz-shutdown-messages"
        or start.get("action") != "start"
        or not preparation.get("agent_id") or preparation["agent_id"] != start.get("agent_id")
        or not preparation.get("instance_id") or preparation["instance_id"] != start.get("instance_id")
        or not preparation.get("command_id") or not start.get("command_id")
        or prep_envelope.get("command_id") != preparation["command_id"]
        or start_envelope.get("command_id") != start["command_id"]
        or prep_envelope.get("instance_id") != preparation["instance_id"]
        or start_envelope.get("instance_id") != start["instance_id"]
        or any(typed.get(key) != value for key, value in expected.items())
        or prep.get("kind") != "CapivaraDayZNativeRestartPrepared"
        or prep.get("materialized") is not True
        or prep.get("interval_policy") != expected
        or type(prep.get("deadline_minutes")) is not int
        or prep["deadline_minutes"] != seconds // 60
        or lifecycle.get("kind") != "CapivaraInstanceLifecycle"
        or lifecycle.get("observed_state") != "running"
        or lifecycle.get("adapter") != "systemd"
        or operation.get("changed") is not True or operation.get("idempotent") is not False
        or operation.get("action") != "start"
        or state.get("available") is not True or state.get("active_state") != "active"
        or proof.get("preparation_command_id") != preparation["command_id"]
        or proof.get("interval_policy") != expected
        or proof.get("source") != "systemd-exec-main-start-monotonic"
    ):
        raise ValueError("DayZ interval preparation/start proof is incomplete or mismatched")
    pid, invocation, monotonic = (proof.get(key) for key in ("main_pid", "invocation_id", "main_start_monotonic_us"))
    boot_id = proof.get("boot_id")
    if (
        type(pid) is not int or pid <= 0
        or not isinstance(invocation, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", invocation)
        or invocation == "0" * 32
        or not isinstance(boot_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", boot_id)
        or boot_id == "0" * 32
        or state.get("exec_main_pid") != pid
        or type(monotonic) is not int or monotonic <= 0
        or any(proof.get(key) != state.get(key) for key in ("main_pid", "invocation_id", "main_start_monotonic_us", "boot_id"))
    ):
        raise ValueError("DayZ interval startup identity is unverified")
    due = _utc(preparation["due_at"])
    if _utc(prep.get("due_at")) != due or _utc(proof.get("preparation_due_at")) != due:
        raise ValueError("DayZ interval preparation due mismatch")
    prepared_at = _utc(prep_envelope.get("generated_at"))
    started_at = _utc(proof.get("started_at"))
    observed_at = _utc(start_envelope.get("generated_at"))
    if not prepared_at <= started_at <= observed_at or started_at - prepared_at > timedelta(minutes=5):
        raise ValueError("DayZ interval startup evidence is stale or inconsistent")
    effective_due = started_at + timedelta(seconds=seconds)
    return {
        "instance_id": preparation["instance_id"],
        "agent_id": preparation["agent_id"],
        "preparation_command_id": preparation["command_id"],
        "start_command_id": start["command_id"],
        "policy_revision": revision,
        "interval_seconds": seconds,
        "main_pid": pid,
        "invocation_id": invocation,
        "boot_id": boot_id,
        "main_start_monotonic_us": monotonic,
        "started_at": started_at.isoformat().replace("+00:00", "Z"),
        "effective_due_at": effective_due.isoformat().replace("+00:00", "Z"),
    }
