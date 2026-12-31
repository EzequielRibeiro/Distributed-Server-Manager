"""Validate a new-boot interval proof without carrying over an old countdown.

No scheduling mutation occurs here. The Agent must obtain a durable, local
pre-start receipt on the new boot before its process is launched. A status
snapshot of an already-running unit, XML mtime, or old start ACK alone is not
sufficient. Controller application must serialize on the owning instance and
consume the exact preceding binding.
"""
from datetime import datetime, timedelta, timezone
import re

from dayz_interval_process_identity import valid_id, interval_process_identity


def _utc(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timezone required")
    return parsed.astimezone(timezone.utc)


def _stamp(value):
    return value.isoformat().replace("+00:00", "Z")


def boot_recovery_binding(policy, previous, preparation, observation, *, now):
    """Return a replacement binding only for a fresh, verified new-boot start.

    The observation is an authenticated Agent status result. Its provenance and
    ownership must also be checked by the calling repository. No restart is
    requested, and already expired windows are not rolled forward.
    """
    if not all(isinstance(item, dict) for item in (policy, previous, preparation, observation)):
        raise ValueError("boot recovery inputs must be objects")
    seconds, revision = policy.get("interval_seconds"), policy.get("revision")
    if (
        policy.get("enabled") is not True or policy.get("schedule_mode") != "interval"
        or type(seconds) is not int or not 3600 <= seconds <= 604800 or seconds % 60
        or type(revision) is not int or revision < 1
        or previous.get("interval_seconds") != seconds
        or previous.get("policy_revision") != revision
    ):
        raise ValueError("boot recovery policy changed")
    typed = {"schedule_mode": "interval", "interval_seconds": seconds, "policy_revision": revision}
    envelope = preparation.get("result") or {}
    prepared = envelope.get("result") or {}
    ticket = observation.get("pre_start") or {}
    process = observation.get("process") or {}
    fingerprint = prepared.get("configuration_sha256")
    if (
        preparation.get("status") != "completed"
        or preparation.get("strategy") != "dayz-shutdown-messages"
        or not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
        or envelope.get("controller_interval_binding") != previous
        or preparation.get("command_id") != previous.get("preparation_command_id")
        or preparation.get("instance_id") != previous.get("instance_id")
        or preparation.get("agent_id") != previous.get("agent_id")
        or prepared.get("kind") != "CapivaraDayZNativeRestartPrepared"
        or prepared.get("materialized") is not True
        or prepared.get("interval_policy") != typed
        or prepared.get("deadline_minutes") != seconds // 60
        or observation.get("kind") != "CapivaraDayZIntervalBootObservation"
        or observation.get("instance_id") != previous.get("instance_id")
        or observation.get("agent_id") != previous.get("agent_id")
        or ticket.get("kind") != "CapivaraDayZIntervalPreStart"
        or ticket.get("instance_id") != previous.get("instance_id")
        or ticket.get("agent_id") != previous.get("agent_id")
        or ticket.get("preparation_command_id") != preparation.get("command_id")
        or ticket.get("interval_policy") != typed
        or ticket.get("configuration_sha256") != fingerprint
        or observation.get("configuration_sha256") != fingerprint
        or ticket.get("mission") != prepared.get("mission")
        or not valid_id(previous.get("boot_id"))
        or not valid_id(ticket.get("boot_id"))
        or previous["boot_id"] == ticket["boot_id"]
        or not valid_id(ticket.get("invocation_id"))
        or previous.get("invocation_id") == ticket["invocation_id"]
        or ticket.get("invocation_id") != process.get("invocation_id")
        or ticket.get("boot_id") != process.get("boot_id")
    ):
        raise ValueError("boot recovery preparation or pre-start identity mismatch")
    observed_mono=process.get("observed_monotonic_us")
    pre_mono=ticket.get("pre_start_monotonic_us")
    started_mono=process.get("main_start_monotonic_us")
    if (
        any(type(item) is not int for item in (pre_mono, started_mono, observed_mono))
        or not 0 < pre_mono <= started_mono <= observed_mono
        or started_mono-pre_mono > 300_000_000
    ):
        raise ValueError("new boot start was not contemporaneous with pre-start receipt")
    current=now.astimezone(timezone.utc)
    sample=_utc(observation.get("observed_at"))
    pre_at=_utc(ticket.get("created_at"))
    started=sample-timedelta(microseconds=observed_mono-started_mono)
    # Monotonic ordering is decisive on one boot; UTC checks reject stale
    # deliveries, clock discontinuities and a replay of an earlier boot.
    if (
        abs((current-sample).total_seconds()) > 60
        or not _utc(previous["started_at"]) < started
        or pre_at > started+timedelta(seconds=5)
        or started-pre_at > timedelta(minutes=5)
        or started+timedelta(seconds=seconds) <= current
        or abs((sample-pre_at).total_seconds()-(observed_mono-pre_mono)/1_000_000) > 5
    ):
        raise ValueError("boot recovery observation is stale, expired or clock-inconsistent")
    replacement={**previous,
                 "boot_id":ticket["boot_id"],"invocation_id":ticket["invocation_id"],
                 "main_pid":process.get("main_pid"),"main_start_monotonic_us":started_mono,
                 "started_at":_stamp(started),"effective_due_at":_stamp(started+timedelta(seconds=seconds)),
                 "boot_recovery":{"previous_boot_id":previous["boot_id"],
                                  "previous_due_at":previous["effective_due_at"],
                                  "pre_start_at":_stamp(pre_at),"observed_at":_stamp(sample)}}
    if interval_process_identity(replacement,process,"running") != "same-running":
        raise ValueError("recovered process identity is not running")
    return replacement


def persist_boot_recovery(repository, *, agent_id, observation, now):
    """Atomically replace a currently bound schedule after authenticated proof.

    Call only with Agent identity established by the heartbeat authenticator.
    No active maintenance run or queued lifecycle mutation may be superseded.
    Legacy rows or expired windows remain unarmed. The original preparation
    receipt is preserved, and repeated delivery cannot move the schedule.
    """
    import json
    from dayz_interval_dispatch import _lock_instance
    if not isinstance(observation,dict) or observation.get("agent_id")!=agent_id:
        return None
    iid=observation.get("instance_id")
    ticket=observation.get("pre_start")
    if not isinstance(iid,str) or not iid or not isinstance(ticket,dict):
        return None
    command_id=ticket.get("preparation_command_id")
    if not isinstance(command_id,str) or not command_id:
        return None
    ph=repository.dialect.placeholder
    with repository.session(transaction=True) as session:
        instance=_lock_instance(repository,session,iid)
        if not instance or instance["agent_id"]!=agent_id or instance["game_id"]!="dayz":
            return None
        policy_row=session.execute(
            "SELECT p.enabled,p.schedule_mode,p.interval_seconds,p.revision,s.active_run_id,s.next_due_at,s.last_error "
            "FROM instance_maintenance_policy p JOIN instance_maintenance_state s ON s.instance_id=p.instance_id "
            f"WHERE p.instance_id={ph}",(iid,)).fetchone()
        # An interrupted run with possible mutations requires operator recovery,
        # even if a later heartbeat has otherwise valid new-boot evidence.
        from maintenance_repository import BOOT_RECOVERY_UNSAFE
        if (not policy_row or policy_row["active_run_id"] or
            str(policy_row["last_error"] or "").split(":",1)[0]==BOOT_RECOVERY_UNSAFE):
            return None
        pending=session.execute(
            f"SELECT command_id FROM agent_instance_commands WHERE instance_id={ph} "
            "AND action IN ('start','stop','restart','remove','save') AND status IN ('queued','delivered')",
            (iid,)).fetchone()
        if pending:
            return None
        row=session.execute(f"SELECT * FROM native_restart_commands WHERE command_id={ph}",(command_id,)).fetchone()
        if not row:
            return None
        try:
            prep=dict(row)
            prep["result"]=json.loads(prep.pop("result_json") or "null")
            previous=prep["result"]["controller_interval_binding"]
            if (prep["instance_id"]!=iid or prep["agent_id"]!=agent_id
                or _utc(prep["due_at"])!=_utc(policy_row["next_due_at"])
                or _utc(previous["effective_due_at"])!=_utc(prep["due_at"])):
                return None
            policy={**dict(policy_row),"enabled":bool(policy_row["enabled"])}
            binding=boot_recovery_binding(policy,previous,prep,observation,now=now)
        except (KeyError,TypeError,ValueError,AttributeError):
            return None
        envelope={**prep["result"],"controller_interval_binding":binding}
        stamp=_stamp(now.astimezone(timezone.utc))
        session.execute(
            f"UPDATE native_restart_commands SET due_at={ph},result_json={ph},updated_at={ph} WHERE command_id={ph}",
            (binding["effective_due_at"],json.dumps(envelope,separators=(",",":"),sort_keys=True),stamp,command_id))
        session.execute(
            f"UPDATE instance_maintenance_state SET next_due_at={ph},last_error=NULL,updated_at={ph} WHERE instance_id={ph}",
            (binding["effective_due_at"],stamp,iid))
        return binding


def apply_heartbeat_boot_observations(repository, *, agent_id, body, now):
    """Bounded optional evidence from an already-authenticated full heartbeat."""
    if not isinstance(body,dict) or body.get("result_flush"):
        return 0
    observations=body.get("dayz_interval_boot_observations")
    if not isinstance(observations,list) or not 1 <= len(observations) <= 64:
        return 0
    seen=set()
    for item in observations:
        if not isinstance(item,dict):
            return 0
        iid=item.get("instance_id")
        if not isinstance(iid,str) or not 1 <= len(iid) <= 191 or iid in seen:
            return 0
        seen.add(iid)
    count=0
    for item in observations:
        if item.get("agent_id")!=agent_id:
            continue
        try:
            ticket=item.get("pre_start")
            process=item.get("process")
            if not isinstance(ticket,dict) or not isinstance(process,dict):
                continue
            command=ticket.get("preparation_command_id")
            if not isinstance(command,str) or not 1 <= len(command) <= 191:
                continue
            if persist_boot_recovery(repository,agent_id=agent_id,observation=item,now=now):
                count+=1
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            # Malformed optional evidence cannot prevent ordinary heartbeat.
            continue
    return count
