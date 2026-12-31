#!/usr/bin/env python3
"""Agent-owned, game-agnostic instance observation and lifecycle state."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from adapters import AdapterError, resolve_adapter

STATE_DIR = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent"))
INSTANCE_DIR = STATE_DIR / "instances"
RESULT_DIR = STATE_DIR / "instance-results"
HISTORY_DIR = STATE_DIR / "instance-command-history"
_TOKEN = re.compile(r"^[A-Za-z0-9._-]{1,191}$")
VALID_ACTIONS = {"status", "doctor", "save", "start", "stop", "restart", "remove", "systemd_lifecycle_evidence"}
LIFECYCLE_ACTIONS = {"start", "stop", "restart"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _token(value: Any, label: str) -> str:
    value = str(value or "").strip()
    if not _TOKEN.fullmatch(value):
        raise ValueError(f"invalid {label}")
    return value


def _read(path: Path) -> dict[str, Any] | None:
    try:value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):return None
    return value if isinstance(value, dict) else None


def _existing_owner(path: Path) -> tuple[int, int] | None:
    try:current = path.stat()
    except FileNotFoundError:return None
    return current.st_uid, current.st_gid


def _preserve_owner(temp: Path, owner: tuple[int, int] | None) -> None:
    if owner is None:return
    current = temp.stat()
    if (current.st_uid, current.st_gid) != owner:os.chown(temp, owner[0], owner[1])


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True);owner=_existing_owner(path);temp=path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8");os.chmod(temp,0o600);_preserve_owner(temp,owner);os.replace(temp,path)
    finally:
        try:temp.unlink()
        except FileNotFoundError:pass


def _instance_path(instance_id: str) -> Path:return INSTANCE_DIR / f"{_token(instance_id, 'instance_id')}.json"
def get_instance(instance_id: str) -> dict[str, Any] | None:return _read(_instance_path(instance_id))
def register_instance(record: dict[str, Any]) -> dict[str, Any]:
    body=dict(record or {});instance_id=_token(body.get("instance_id"),"instance_id");body["instance_id"]=instance_id;body["agent_id"]=_token(body.get("agent_id"),"agent_id");body.setdefault("schema_version",1);body.setdefault("kind","CapivaraAgentInstance");body["updated_at"]=_now();body.setdefault("created_at",body["updated_at"]);_write(_instance_path(instance_id),body);return body

def _owned(config: dict[str, Any], instance_id: str) -> dict[str, Any]:
    record=get_instance(instance_id)
    if record is None:raise LookupError(f"instance not found: {instance_id}")
    local_agent=str(config.get("agent_id") or "").strip()
    if not local_agent or str(record.get("agent_id") or "")!=local_agent:raise PermissionError("instance belongs to another Agent")
    return record

def _adapter_state(record: dict[str, Any]) -> dict[str, Any] | None:
    if not str(record.get("adapter") or "").strip():return None
    return resolve_adapter(record).status(record)
def _observed_state(adapter_state: dict[str, Any] | None, fallback: Any) -> str:
    if not isinstance(adapter_state,dict):return str(fallback or "unknown")
    if not adapter_state.get("available"):return "unavailable"
    active=str(adapter_state.get("active_state") or "").lower()
    if active=="active":return "running"
    if active=="failed":return "failed"
    if active in {"inactive","deactivating"} and adapter_state.get("stop_failure"):
        return "failed" if active=="inactive" else "unknown"
    if active in {"inactive","deactivating"}:return "stopped"
    if active=="activating":return "starting"
    return str(fallback or "unknown")
def list_instances(config: dict[str, Any], *, boot_observations=None) -> list[dict[str, Any]]:
    local_agent=str(config.get("agent_id") or "").strip();values=[]
    try:paths=sorted(INSTANCE_DIR.glob("*.json"))
    except OSError:paths=[]
    for path in paths:
        item=_read(path)
        if item and str(item.get("agent_id") or "")==local_agent:
            try:adapter_state=_adapter_state(item)
            except (AdapterError,OSError,RuntimeError,ValueError):adapter_state=None
            if boot_observations is not None and item.get("game_id") == "dayz" and item.get("adapter") == "systemd":
                from dayz_interval_boot_observation import MAX_OBSERVATIONS, boot_observation, read_ticket
                if len(boot_observations) < MAX_OBSERVATIONS:
                    ticket = read_ticket(item.get("instance_id"))
                    proof = boot_observation(item, adapter_state, ticket=ticket, observed_at=datetime.now(timezone.utc))
                    if proof is not None:boot_observations.append(proof)
            values.append({"instance_id":item.get("instance_id"),"game_id":item.get("game_id"),"environment_id":item.get("environment_id"),"adapter":item.get("adapter"),"observed_state":_observed_state(adapter_state,item.get("observed_state","unknown"))})
    return values
def status(config: dict[str, Any], instance_id: str) -> dict[str, Any]:
    record=_owned(config,instance_id);configured_path=str(record.get("path") or "").strip();adapter_state=_adapter_state(record)
    if isinstance(adapter_state,dict) and adapter_state.get("adapter")=="systemd":
        try:
            from systemd_observation_history import record_observation
            record_observation(STATE_DIR, record["instance_id"], adapter_state)
        except (OSError, ValueError, TypeError):
            # Observability must not interrupt instance status or maintenance.
            pass
    return {"schema_version":2,"kind":"CapivaraInstanceStatus","scope":"instance-local","instance_id":record["instance_id"],"agent_id":record["agent_id"],"game_id":record.get("game_id"),"environment_id":record.get("environment_id"),"runtime_id":record.get("runtime_id"),"adapter":record.get("adapter"),"desired_state":record.get("desired_state"),"observed_state":_observed_state(adapter_state,record.get("observed_state")),"adapter_state":adapter_state,"path":configured_path or None,"path_exists":bool(configured_path and Path(configured_path).exists()),"updated_at":record.get("updated_at")}
def systemd_lifecycle_evidence(config: dict[str, Any], instance_id: str, *, since: str, until: str) -> dict[str, Any]:
    """Agent-owned, read-only lifecycle observations; not maintenance approval.

    This function is intentionally not exposed as an instance command until
    Controller protocol and authorization checks are implemented.
    """
    record = _owned(config, instance_id)
    if str(record.get("adapter") or "") != "systemd":
        raise ValueError("systemd adapter required")
    from systemd_journal_reader import read_systemd_transitions
    events = read_systemd_transitions(record["instance_id"], since=since, until=until)
    return {
        "schema_version": 1,
        "kind": "CapivaraSystemdLifecycleObservations",
        "scope": "instance-local",
        "instance_id": record["instance_id"],
        "agent_id": record["agent_id"],
        "events": events,
        "verified_native_shutdown": False,
    }


def doctor(config: dict[str, Any], instance_id: str) -> dict[str, Any]:
    record=_owned(config,instance_id);view=status(config,instance_id);findings=[];adapter_doctor=None
    if not view.get("adapter"):findings.append({"code":"adapter_unconfigured","severity":"warning","message":"Instance runtime adapter is not configured."})
    else:
        try:
            adapter_doctor=resolve_adapter(record).doctor(record)
            for item in adapter_doctor.get("findings",[]):
                if isinstance(item,dict):findings.append(dict(item))
        except AdapterError as exc:findings.append({"code":"adapter_error","severity":"critical","message":str(exc)[:2000]})
    if not view.get("runtime_id"):findings.append({"code":"runtime_unconfigured","severity":"warning","message":"Instance runtime identity is not configured."})
    if view.get("path") and not view.get("path_exists"):findings.append({"code":"instance_path_missing","severity":"critical","message":"Configured instance path does not exist."})
    severities={item["severity"] for item in findings};state="critical" if "critical" in severities else "degraded" if "warning" in severities else "healthy"
    return {"schema_version":2,"kind":"CapivaraInstanceDoctor","scope":"instance-local","status":state,"ready":state!="critical","instance":view,"adapter_doctor":adapter_doctor,"findings":findings}
def save(config:dict[str,Any],instance_id:str)->dict[str,Any]:
    from runtime_limits import runtime_limits
    from runtime_metrics import increment
    from runtime_operations import runtime_operation
    limits=runtime_limits(config)
    with runtime_operation(config,instance_id,"maintenance:save",lock_timeout_seconds=limits.lock_timeout_seconds):
        record=_owned(config,instance_id);adapter=resolve_adapter(record);result=adapter.save(record);increment("maintenance_save")
        return {"schema_version":1,"kind":"CapivaraInstanceSave","scope":"instance-local","instance_id":record["instance_id"],"agent_id":record["agent_id"],"adapter":adapter.name,"operation":result}
def lifecycle(config: dict[str, Any], instance_id: str, action: str, *, native_bootstrap=None) -> dict[str, Any]:
    action=str(action or "").strip().lower()
    if action not in LIFECYCLE_ACTIONS:raise ValueError("unsupported instance lifecycle action")
    from runtime_limits import runtime_limits
    from runtime_metrics import increment
    from runtime_operations import runtime_operation
    limits=runtime_limits(config)
    with runtime_operation(config,instance_id,f"lifecycle:{action}",lock_timeout_seconds=limits.lock_timeout_seconds):
        record=_owned(config,instance_id);firewall=None
        interval_start_requested=None
        if action=="start" and native_bootstrap is not None:
            if str(record.get("game_id") or "").lower()!="dayz":
                raise ValueError("native bootstrap start requirement is only valid for DayZ")
            from dayz_native_restart_client import read_history
            from dayz_native_preparation_guard import require_prepared_start
            if not isinstance(native_bootstrap,dict):
                raise ValueError("invalid native bootstrap start requirement")
            require_prepared_start(
                record, native_bootstrap,
                read_history(str(native_bootstrap.get("command_id") or "")),
            )
            if native_bootstrap.get("interval_policy") is not None:
                from dayz_native_preparation_guard import require_stopped_instance
                require_stopped_instance(status(config, instance_id))
                # Durable before adapter.start: reconciliation must not race
                # the prepared window, including across Agent crashes.
                from dayz_interval_reconcile_fence import hold
                hold(STATE_DIR,record,native_bootstrap["command_id"],native_bootstrap["interval_policy"],authorized=True)
        if action in {"start","restart"} and not (action=="start" and isinstance(native_bootstrap,dict) and native_bootstrap.get("interval_policy") is not None):
            from dayz_interval_reconcile_fence import revoke_prestart_authorization
            revoke_prestart_authorization(STATE_DIR,record)
        if action in {"start","restart"} and isinstance(record.get("catalog_runtime_policy"),dict):
            from privileged_firewall import reconcile as reconcile_firewall
            firewall=reconcile_firewall(record)
        adapter=resolve_adapter(record)
        projected_dayz = (str(record.get("game_id") or "").lower() == "dayz"
                          and bool(record.get("content_dayz_mod_aliases")))
        if action in {"start", "restart"} and str(record.get("game_id") or "").lower() == "dayz":
            from privileged_materialization import repair_dayz_dlc_ownership
            if projected_dayz:
                before=adapter.status(record)
                if action=="restart":
                    # Validate residual stop evidence even if already inactive.
                    adapter.stop(record)
                elif action=="start" and before.get("running"):
                    # Idempotent start must not migrate a running legacy game.
                    pass
                if action!="start" or not before.get("running"):
                    repair_dayz_dlc_ownership(config, record)
            else:
                repair_dayz_dlc_ownership(config, record)
        if projected_dayz and action=="restart":
            result={**adapter.start(record), "action":"restart", "idempotent":False}
        else:
            if action=="start" and isinstance(native_bootstrap,dict) and native_bootstrap.get("interval_policy") is not None:
                import time
                interval_start_requested=time.monotonic_ns()//1000
            result=getattr(adapter,action)(record)
        state=result.get("state") if isinstance(result,dict) else None;observed_state=_observed_state(state if isinstance(state,dict) else None,record.get("observed_state"));updated=dict(record);updated["desired_state"]="stopped" if action=="stop" else "running";updated["observed_state"]=observed_state;register_instance(updated)
        if action in {"start","restart"} and observed_state=="running" and interval_start_requested is None:
            from dayz_interval_reconcile_fence import release_after_explicit_start
            release_after_explicit_start(STATE_DIR,record)
        if action=="stop" and isinstance(record.get("catalog_runtime_policy"),dict):
            from privileged_firewall import remove as remove_firewall
            firewall=remove_firewall(record)
        increment(f"lifecycle_{action}");payload={"schema_version":1,"kind":"CapivaraInstanceLifecycle","scope":"instance-local","instance_id":record["instance_id"],"agent_id":record["agent_id"],"adapter":adapter.name,"action":action,"observed_state":observed_state,"operation":result}
        if interval_start_requested is not None and adapter.name=="systemd":
            from datetime import datetime, timezone
            from dayz_native_preparation_guard import systemd_interval_start_proof
            proof=systemd_interval_start_proof(
                native_bootstrap,result,
                start_requested_monotonic_us=interval_start_requested,
                observed_monotonic_us=time.monotonic_ns()//1000,
                observed_at=datetime.now(timezone.utc),
            )
            if proof is not None:payload["native_interval_start_proof"]=proof
        if firewall is not None:payload["firewall"]=firewall
        return payload
def remove(config: dict[str, Any], instance_id: str) -> dict[str, Any]:
    from runtime_limits import runtime_limits
    from runtime_metrics import increment
    from runtime_operations import runtime_operation
    instance_id=_token(instance_id,"instance_id");limits=runtime_limits(config)
    with runtime_operation(config,instance_id,"remove",lock_timeout_seconds=limits.lock_timeout_seconds):
        if get_instance(instance_id) is None:
            increment("lifecycle_remove");return {"schema_version":1,"kind":"CapivaraInstanceRemoval","scope":"instance-local","instance_id":instance_id,"agent_id":str(config.get("agent_id") or ""),"shared_game_data_preserved":True,"already_absent":True,"operation":{"action":"remove","changed":False,"idempotent":True}}
        from privileged_materialization import remove as remove_materialized_runtime
        result=remove_materialized_runtime(config,instance_id);increment("lifecycle_remove");return {"schema_version":1,"kind":"CapivaraInstanceRemoval","scope":"instance-local","instance_id":instance_id,"agent_id":str(config.get("agent_id") or ""),"shared_game_data_preserved":True,"already_absent":False,"operation":result}
def inventory(config:dict[str,Any], *, boot_observations=None)->list[dict[str,Any]]:
    return list_instances(config, boot_observations=boot_observations)
def _history(command_id:str)->Path:return HISTORY_DIR/f"{_token(command_id,'command_id')}.json"
def _result(command_id:str)->Path:return RESULT_DIR/f"{_token(command_id,'command_id')}.json"
def handle_command(config:dict[str,Any],command:dict[str,Any])->dict[str,Any]:
    command_id=_token(command.get("command_id"),"command_id");previous=_read(_history(command_id))
    if previous is not None:_write(_result(command_id),previous);return previous
    instance_id=str(command.get("instance_id") or "").strip();action=str(command.get("action") or "").strip().lower()
    try:
        _token(instance_id,"instance_id")
        if action not in VALID_ACTIONS:raise ValueError("unsupported instance action")
        if action=="systemd_lifecycle_evidence":
            from systemd_evidence_request import validate_evidence_request
            query=validate_evidence_request(command)
            payload=systemd_lifecycle_evidence(config,instance_id,since=query["since"],until=query["until"])
        elif action=="status":payload=status(config,instance_id)
        elif action=="doctor":payload=doctor(config,instance_id)
        elif action=="save":payload=save(config,instance_id)
        elif action=="remove":payload=remove(config,instance_id)
        else:payload=lifecycle(config,instance_id,action,native_bootstrap=command.get("native_bootstrap") if action=="start" else None)
        result={"command_id":command_id,"instance_id":instance_id,"action":action,"status":"completed","result":payload,"generated_at":_now()}
    except Exception as exc:result={"command_id":command_id,"instance_id":instance_id or None,"action":action or None,"status":"failed","error":str(exc)[:2000],"generated_at":_now()}
    _write(_history(command_id),result);_write(_result(command_id),result);return result
def read_result()->dict[str,Any]|None:
    try:paths=sorted(RESULT_DIR.glob("*.json"))
    except OSError:paths=[]
    for path in paths:
        value=_read(path)
        if value:return value
    return None
def clear_result(command_id:str)->None:
    try:_result(command_id).unlink()
    except FileNotFoundError:pass
__all__=["LIFECYCLE_ACTIONS","VALID_ACTIONS","clear_result","doctor","get_instance","handle_command","inventory","lifecycle","list_instances","read_result","register_instance","remove","save","status"]
