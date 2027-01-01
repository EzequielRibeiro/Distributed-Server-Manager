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


def scheduled_interval_owner(run_id):
    return "interval-maintenance:" + str(run_id)


def _scheduled_context(repository, session, command, run_id):
    """Only the active run may authorize its exact start and preparation."""
    if not run_id:
        return None
    ph = repository.dialect.placeholder
    row = session.execute(
        f"SELECT run_id,instance_id,agent_id,status,start_command_id,event_json,created_at "
        f"FROM instance_maintenance_runs WHERE run_id={ph}", (run_id,)).fetchone()
    if not row or row["status"] not in {"pending", "running"} or (
        row["instance_id"] != command["instance_id"] or row["agent_id"] != command["agent_id"]
    ):
        return None
    try:
        event = json.loads(row["event_json"] or "{}")
        recovery = event.get("recovery")
        if isinstance(recovery, dict):
            if recovery.get("phase") == "start" and recovery.get("start_command_id") == command["command_id"]:
                return {"recovery": True}
            return None
        if row["start_command_id"] != command["command_id"]:
            return None
        state = event.get("native_restart") or {}
        if state.get("status") != "completed" or not state.get("command_id") or not state.get("due_at"):
            return None
        return {"run_id": str(run_id), "prepared_id": state["command_id"],
                "due_at": state["due_at"], "created_at": row["created_at"]}
    except (AttributeError, TypeError, ValueError):
        return None


def authorize_interval_start(repository, command, policy, now, *, owned_preparation_id=None):
    """Authorize a manual or scheduled start using its exact preparation."""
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
    worker = command.get("requested_by") == "maintenance-worker"
    context = None
    if worker:
        with repository.session() as session:
            context = _scheduled_context(repository, session, command, policy["active_run_id"])
        if not context:
            # The worker must persist mark_start before dispatch.
            if command["status"] == "queued" and now - created > timedelta(minutes=5):
                return fail("DayZ scheduled start was not correlated to its active run")
            return False
        if context.get("recovery"):
            # A rollback recovery restores the previous runtime; it never
            # authorizes a new native countdown or binds a next due.
            return command.get("parameters") is None
    run_id = context["run_id"] if context else None
    # Redelivery is immutable and must not be recomputed after a policy change.
    saved = command.get("parameters")
    if isinstance(saved, dict) and "native_interval_authorization" in saved:
        requirement = saved["native_interval_authorization"]
        if requirement.get("interval_policy") != typed or saved.get("native_interval_run_id") != run_id:
            return fail("DayZ interval policy changed after authorization")
        if command["status"] == "queued" and not timedelta(0) <= now - created <= timedelta(minutes=5):
            return fail("DayZ interval start request expired: preparation not confirmed within 5 minutes")
        command["native_bootstrap"] = requirement
        return True
    if command["status"] == "delivered":
        return False
    if not timedelta(0) <= now - created <= timedelta(minutes=5):
        return fail("DayZ interval start request expired: preparation not confirmed within 5 minutes")
    if policy["active_run_id"] and not worker:
        return fail("DayZ scheduled maintenance is already active")

    try:
        due = _utc(context["due_at"]) if context else created + timedelta(seconds=typed["interval_seconds"])
        owner = scheduled_interval_owner(run_id) if context else "interval-bootstrap:" + sid
        earliest = _utc(context["created_at"]) if context else created
        prepared = (native.snapshot(context["prepared_id"]) if context
                    else native.snapshot(owned_preparation_id) if owned_preparation_id
                    else native.for_instance_due(iid, due))
        stored_payload = (prepared or {}).get("payload")
        if owned_preparation_id and (
            prepared is None or prepared.get("requested_by") != owner
            or _utc(prepared["due_at"]) != due
            or not isinstance(stored_payload, dict)
            or any(stored_payload.get(k) != v for k, v in typed.items())
        ):
            return fail("DayZ interval bootstrap blocked: existing preparation no longer matches policy")
        if prepared is None or prepared.get("requested_by") != owner:
            if context:
                return fail("DayZ scheduled preparation ownership mismatch")
            native.enqueue(agent_id=aid, instance_id=iid, due_at=due, requested_by=owner,
                           interval_seconds=typed["interval_seconds"], policy_revision=typed["policy_revision"])
            return False
    except DayZNativeRestartCommandConflict as exc:
        return fail("DayZ interval start bootstrap blocked: " + str(exc))
    except (KeyError, ValueError, PermissionError) as exc:
        return fail(str(exc))
    if prepared["status"] in {"queued", "delivered"}:
        return False
    if prepared["status"] != "completed":
        return fail("DayZ interval preparation failed: " + str(prepared.get("last_error") or "see Agent result"))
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
            and earliest <= _utc(envelope["generated_at"]) <= now + timedelta(seconds=30)
            and now - _utc(envelope["generated_at"]) <= timedelta(minutes=5)
        )
    except (AttributeError, KeyError, ValueError, TypeError):
        valid = False
    if not valid:
        return fail("DayZ interval preparation acknowledgement is incomplete or mismatched")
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
        if not instance or instance["agent_id"] != aid or not current or current["active_run_id"] != run_id:
            return False
        if run_id and _scheduled_context(repository, session, command, run_id) != context:
            return False
        try:
            if interval_policy(current) != typed:
                return False
        except ValueError:
            return False
        session.execute(
            f"UPDATE agent_instance_commands SET parameters_json={ph} WHERE command_id={ph} "
            "AND action='start' AND status='queued' AND parameters_json IS NULL",
            (_json({"native_interval_authorization": requirement, **({"native_interval_run_id": run_id} if run_id else {})}), sid))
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
    run_id = (current.get("parameters") or {}).get("native_interval_run_id")
    if not row or row["active_run_id"] != run_id:
        return None
    try:
        if run_id:
            context = _scheduled_context(repository, session, current, run_id)
            if not context or context.get("recovery") or context["prepared_id"] != auth.get("command_id") or _utc(context["due_at"]) != _utc(auth["due_at"]):
                return None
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
        expected_owner = scheduled_interval_owner(run_id) if run_id else "interval-bootstrap:" + current["command_id"]
        if prep["requested_by"] != expected_owner or _utc(prep["due_at"]) != _utc(auth["due_at"]):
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
    if run_id:
        binding["maintenance_run_id"] = run_id
    envelope = {**prep["result"], "controller_interval_binding": binding}
    session.execute(f"UPDATE native_restart_commands SET due_at={ph},result_json={ph},updated_at={ph} WHERE command_id={ph}",
                    (binding["effective_due_at"], _json(envelope), now, prep["command_id"]))
    session.execute(f"UPDATE instance_maintenance_state SET next_due_at={ph},last_error=NULL,updated_at={ph} WHERE instance_id={ph}",
                    (binding["effective_due_at"], now, iid))
    return binding
