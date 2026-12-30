"""Controller-only interval start authorization and transaction binding."""
from datetime import datetime, timedelta, timezone
import json

from dayz_interval_start_binding import interval_start_binding


def _stamp(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc(value):
    result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamp must have timezone")
    return result.astimezone(timezone.utc)


def _json(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def interval_policy(row):
    seconds, revision = row["interval_seconds"], row["revision"]
    if (not bool(row["enabled"]) or row["schedule_mode"] != "interval"
            or type(seconds) is not int or not 3600 <= seconds <= 604800 or seconds % 60
            or type(revision) is not int or revision < 1):
        raise ValueError("invalid DayZ interval policy")
    return {"schedule_mode": "interval", "interval_seconds": seconds, "policy_revision": revision}


def _lock_instance(repository, session, instance_id):
    ph = repository.dialect.placeholder
    sql = f"SELECT id,agent_id,game_id FROM instances WHERE id={ph}"
    if str(getattr(repository.backend, "name", "")).lower() != "sqlite":
        sql += " FOR UPDATE"
    return session.execute(sql, (instance_id,)).fetchone()


def authorize_interval_start(repository, command, policy, now):
    """Authorize a manual start using a stable provisional due and a unique owner."""
    from dayz_native_restart_repository import DayZNativeRestartRepository, DayZNativeRestartCommandConflict
    from native_restart_start_bootstrap import _fail_queued_start

    def fail(reason):
        _fail_queued_start(repository, command, reason)
        return False

    iid, aid, sid = (str(command[key]) for key in ("instance_id", "agent_id", "command_id"))
    try:
        typed = interval_policy(policy)
        created = _utc(command["created_at"])
    except (KeyError, ValueError, TypeError) as exc:
        return fail(str(exc))
    native = DayZNativeRestartRepository(repository.backend)
    # Redelivery is immutable and must not be recomputed after a policy change.
    saved = command.get("parameters")
    if isinstance(saved, dict) and "native_interval_authorization" in saved:
        requirement = saved["native_interval_authorization"]
        if requirement.get("interval_policy") != typed:
            return fail("DayZ interval policy changed after authorization")
        if command["status"] == "queued" and not timedelta(0) <= now - created <= timedelta(minutes=5):
            return fail("DayZ interval start request expired")
        command["native_bootstrap"] = requirement
        return True
    if command["status"] == "delivered":
        return False
    if not timedelta(0) <= now - created <= timedelta(minutes=5):
        return fail("DayZ interval start request expired")
    if policy["active_run_id"]:
        return fail("DayZ scheduled maintenance is already active")

    due = created + timedelta(seconds=typed["interval_seconds"])
    owner = "interval-bootstrap:" + sid
    try:
        prepared = native.for_instance_due(iid, due)
        if prepared is None or prepared.get("requested_by") != owner:
            native.enqueue(agent_id=aid, instance_id=iid, due_at=due, requested_by=owner,
                           interval_seconds=typed["interval_seconds"], policy_revision=typed["policy_revision"])
            return False
    except DayZNativeRestartCommandConflict:
        return False
    except (ValueError, PermissionError) as exc:
        return fail(str(exc))
    if prepared["status"] in {"queued", "delivered"}:
        return False
    if prepared["status"] != "completed":
        return fail("DayZ interval preparation failed")
    envelope = prepared.get("result") or {}
    receipt = envelope.get("result") or {}
    try:
        valid = (
            prepared["agent_id"] == aid and prepared["instance_id"] == iid
            and prepared["strategy"] == "dayz-shutdown-messages"
            and envelope["command_id"] == prepared["command_id"]
            and envelope["instance_id"] == iid
            and receipt["kind"] == "CapivaraDayZNativeRestartPrepared"
            and receipt["materialized"] is True and receipt["interval_policy"] == typed
            and type(receipt["deadline_minutes"]) is int
            and receipt["deadline_minutes"] == typed["interval_seconds"] // 60
            and _utc(receipt["due_at"]) == due
            and created <= _utc(envelope["generated_at"]) <= now + timedelta(seconds=30)
            and now - _utc(envelope["generated_at"]) <= timedelta(minutes=5)
        )
    except (AttributeError, KeyError, ValueError, TypeError):
        valid = False
    if not valid:
        return fail("DayZ interval preparation acknowledgement is invalid")
    requirement = {"command_id": prepared["command_id"], "due_at": _stamp(due), "interval_policy": typed}
    # The stored parameters slot is internal; public enqueue continues to reject
    # user-supplied start parameters. Commit before issuing the Agent command.
    ph = repository.dialect.placeholder
    with repository.session(transaction=True) as session:
        instance = _lock_instance(repository, session, iid)
        current = session.execute(
            "SELECT p.enabled,p.schedule_mode,p.interval_seconds,p.revision,s.active_run_id "
            "FROM instance_maintenance_policy p JOIN instance_maintenance_state s ON s.instance_id=p.instance_id "
            f"WHERE p.instance_id={ph}", (iid,)).fetchone()
        if not instance or instance["agent_id"] != aid or not current or current["active_run_id"]:
            return False
        try:
            if interval_policy(current) != typed:
                return False
        except ValueError:
            return False
        session.execute(
            f"UPDATE agent_instance_commands SET parameters_json={ph} WHERE command_id={ph} "
            "AND action='start' AND status='queued' AND parameters_json IS NULL",
            (_json({"native_interval_authorization": requirement}), sid))
    committed = repository.snapshot(sid)
    if committed["status"] not in {"queued", "delivered"} or (committed.get("parameters") or {}).get("native_interval_authorization") != requirement:
        return False
    command["native_bootstrap"] = requirement
    return True


def bind_interval_start_result(repository, session, current, result, now):
    """Called in the same transaction as the first final lifecycle receipt.

    Keep the original Agent evidence in the nested result. The row due_at
    becomes the verified effective schedule and carries a Controller binding.
    Never modify the schedule for a missing/stale/mismatched proof.
    """
    auth = (current.get("parameters") or {}).get("native_interval_authorization")
    if not isinstance(auth, dict):
        return None
    iid = current["instance_id"]
    ph = repository.dialect.placeholder
    instance = _lock_instance(repository, session, iid)
    if not instance or instance["agent_id"] != current["agent_id"] or instance["game_id"] != "dayz":
        return None
    row = session.execute(
        "SELECT p.enabled,p.schedule_mode,p.interval_seconds,p.revision,s.active_run_id "
        "FROM instance_maintenance_policy p JOIN instance_maintenance_state s ON s.instance_id=p.instance_id "
        f"WHERE p.instance_id={ph}", (iid,)).fetchone()
    if not row or row["active_run_id"]:
        return None
    try:
        typed = interval_policy(row)
        if auth["interval_policy"] != typed:
            return None
        prep_row = session.execute(f"SELECT * FROM native_restart_commands WHERE command_id={ph}", (auth["command_id"],)).fetchone()
        if not prep_row:
            return None
        prep = dict(prep_row)
        prep["payload"] = json.loads(prep.pop("payload_json") or "null")
        prep["result"] = json.loads(prep.pop("result_json") or "null")
        if prep["result"].get("controller_interval_binding") is not None:
            return None
        if prep["requested_by"] != "interval-bootstrap:" + current["command_id"] or _utc(prep["due_at"]) != _utc(auth["due_at"]):
            return None
        policy = {"enabled": True, "schedule_mode": "interval", "interval_seconds": typed["interval_seconds"], "revision": typed["policy_revision"]}
        binding = interval_start_binding(policy, prep, {**current, "status": result["status"], "result": result})
        # Delayed ACKs cannot re-arm an already expired window.
        if (
            _utc(binding["effective_due_at"]) <= _utc(now)
            or _utc(binding["started_at"]) > _utc(now) + timedelta(seconds=30)
            or _utc(binding["started_at"]) < _utc(current["created_at"])
        ):
            return None
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    envelope = {**prep["result"], "controller_interval_binding": binding}
    session.execute(f"UPDATE native_restart_commands SET due_at={ph},result_json={ph},updated_at={ph} WHERE command_id={ph}",
                    (binding["effective_due_at"], _json(envelope), now, prep["command_id"]))
    session.execute(f"UPDATE instance_maintenance_state SET next_due_at={ph},last_error=NULL,updated_at={ph} WHERE instance_id={ph}",
                    (binding["effective_due_at"], now, iid))
    return binding
