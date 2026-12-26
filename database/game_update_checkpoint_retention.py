"""Fail-closed eligibility from persisted, authenticated game update receipts.

No filesystem inventory, filename, or historical unmarked receipt is authority
to delete a checkpoint. This module does not perform deletion.
"""
import json
import re
import uuid
from datetime import datetime, timezone

REASON = "game_update_checkpoint_retention"


def _object(value):
    if isinstance(value, dict):
        return value
    try:
        decoded = json.loads(value)
        return decoded if isinstance(decoded, dict) else {}
    except (TypeError, ValueError):
        return {}


def _stamp(value):
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (TypeError, ValueError, AttributeError):
        return False


def _valid_build(detail):
    if not isinstance(detail, dict):
        return False
    installed = detail.get("installed_version")
    return (detail.get("state") == "up_to_date"
            and isinstance(installed, str) and installed.isascii()
            and installed.isdecimal() and installed == detail.get("available_version"))


def _job_data(job, agent_id, primary, action):
    if (not job or job.get("status") != "completed" or job.get("agent_id") != agent_id
            or job.get("action") != "update"):
        return None
    selection = _object(job.get("selection_json"))
    result = _object(job.get("result_json"))
    meta = selection.get("_server_update")
    if (not isinstance(meta, dict) or meta.get("instance_id") != primary
            or result.get("status") != "completed" or result.get("job_id") != job.get("job_id")):
        return None
    if action == "update":
        if meta.get("operation") != "update" or selection.get("_job_action"):
            return None
    elif (selection.get("_job_action") != action or meta.get("operation") != "maintenance"):
        return None
    return selection, result


def _checkpoints(detail, instance_id, finished, transaction, source_job_id):
    if (type(detail.get("checkpoint_retention_version")) is not int
            or detail["checkpoint_retention_version"] != 1
            or not _valid_build(detail.get("update_status_after"))):
        return []
    affected = detail.get("affected_instances")
    backups = detail.get("backups")
    if (not isinstance(affected, list) or instance_id not in affected
            or not isinstance(backups, list) or len(backups) > 200):
        return []
    rows = [item for item in backups if isinstance(item, dict)
            and item.get("instance_id") == instance_id]
    if len(rows) != 1:
        return []
    item = rows[0]
    if (not _uuid(item.get("backup_id")) or type(item.get("size_bytes")) is not int
            or item["size_bytes"] <= 0 or not isinstance(item.get("sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])):
        return []
    return [{"backup_id": item["backup_id"], "size_bytes": item["size_bytes"],
             "sha256": item["sha256"], "transaction_id": transaction,
             "source_job_id": source_job_id, "finished_at": finished}]


def eligible_checkpoints(*, agent_id, instance_id, game_jobs, update_runs,
                         maintenance_runs, replacement_created_at):
    """Only newly marked, fully committed updates older than the successor.

    All rows originate in Controller-owned tables, not an arbitrary heartbeat
    backup inventory. Uncertain, duplicate, old-format and partial evidence
    leaves the archive intact.
    """
    replacement = _stamp(replacement_created_at)
    if replacement is None:
        return []
    jobs = {row.get("job_id"): row for row in game_jobs if row.get("job_id")}
    candidates = []
    for run in update_runs:
        primary, job_id = run.get("instance_id"), run.get("game_data_job_id")
        finished = _stamp(run.get("completed_at"))
        if (not primary or not job_id or run.get("agent_id") != agent_id
                or run.get("status") != "completed" or not finished or finished >= replacement):
            continue
        job = jobs.get(job_id)
        proof = _job_data(job, agent_id, primary, "update")
        job_finished = _stamp(job.get("completed_at")) if job else None
        if not proof or not job_finished or job_finished > finished:
            continue
        _, result = proof
        if (result.get("activation") != "atomic-swap" or result.get("readiness") != "healthy"
                or result.get("rollback_performed") is not False):
            continue
        candidates.extend(_checkpoints(result, instance_id, finished, job_id, job_id))

    for run in maintenance_runs:
        primary, finished = run.get("instance_id"), _stamp(run.get("completed_at"))
        if (not primary or run.get("agent_id") != agent_id or run.get("status") != "completed"
                or not run.get("readiness_command_id") or run.get("error_code")
                or not finished or finished >= replacement):
            continue
        event = _object(run.get("event_json"))
        if event.get("recovery") or event.get("work_error"):
            continue
        work = event.get("pending_work")
        if not isinstance(work, list):
            continue
        for item in work:
            if (not isinstance(item, dict) or item.get("kind") != "game-update"
                    or item.get("status") != "committed" or item.get("rollback_job_id")):
                continue
            transaction = item.get("transaction_id")
            if not isinstance(transaction, str) or not re.fullmatch(r"game-update-[a-f0-9]{32}", transaction):
                continue
            prepare = jobs.get(item.get("job_id"))
            commit = jobs.get(item.get("finalize_job_id"))
            p = _job_data(prepare, agent_id, primary, "maintenance-update")
            c = _job_data(commit, agent_id, primary, "maintenance-commit")
            if not p or not c:
                continue
            ps, pr = p
            cs, cr = c
            prepared, committed = pr.get("maintenance_update"), cr.get("maintenance_update")
            p_end, c_end = _stamp(prepare.get("completed_at")), _stamp(commit.get("completed_at"))
            if (not p_end or not c_end or not p_end <= c_end <= finished
                    or not isinstance(prepared, dict) or not isinstance(committed, dict)
                    or prepared.get("changed") is not True or prepared.get("transaction_id") != transaction
                    or committed.get("state") != "committed" or committed.get("transaction_id") != transaction
                    or cs["_server_update"].get("transaction_id") != transaction):
                continue
            candidates.extend(_checkpoints(prepared, instance_id, finished, transaction, prepare["job_id"]))

    # No ambiguous association: a repeated ID in distinct receipts isn't a
    # second permission to delete it.
    counts = {}
    for item in candidates:
        key = item["backup_id"]
        counts[key] = counts.get(key, 0) + 1
    return [item for item in candidates if counts[item["backup_id"]] == 1]
