#!/usr/bin/env python3
"""Agent-owned transaction boundary for M5 shared game-data maintenance.

The Controller may only round-trip an opaque transaction id. Filesystem paths,
provider metadata snapshots and rollback trees never leave the Agent.
"""
from __future__ import annotations

import base64
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Callable

import instance_runtime
from backup_client import persist_update_storage_limits
from backup_client import (create_update_backup as create_backup,
                           preflight_create_lock, preflight_update_backup_storage)
from server_update_agent import ServerUpdateError, _affected, _ensure_staging_space, _provider_metadata_snapshot, _local_agent_config
from server_update_provider import detect_update
from server_update_transaction import ProviderSnapshot, validate_provider_snapshot, activate, cleanup_staging, commit, prepare_staging, restore_files, rollback
from game_data_update_lock import game_data_update_lock
from permission_policy import require_content_replace_access, require_replacement_access
from prepared_game_data_guard import reject_prepared_dayz_transaction
from game_update_admission import update_admission, require_admitted_instances

STATE_ROOT = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent"))
TRANSACTION_ROOT = STATE_ROOT / "server-update-maintenance"
_TOKEN = re.compile(r"^[A-Za-z0-9._-]{1,191}$")


class MaintenanceGameUpdateError(RuntimeError):
    pass


def _token(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not _TOKEN.fullmatch(text):
        raise MaintenanceGameUpdateError(f"invalid {label}")
    return text


def _context(selection: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    meta = selection.get("_maintenance_game_update") if isinstance(selection.get("_maintenance_game_update"), dict) else {}
    instance_id = _token(meta.get("instance_id"), "maintenance instance_id")
    record = instance_runtime.get_instance(instance_id)
    if not isinstance(record, dict):
        raise MaintenanceGameUpdateError("maintenance game update instance not found")
    game = str(selection.get("game") or "").strip()
    if not game or game != str(record.get("game_id") or ""):
        raise MaintenanceGameUpdateError("maintenance game update game identity mismatch")
    return instance_id, record, meta


def _path(transaction_id: str) -> Path:
    return TRANSACTION_ROOT / f"{_token(transaction_id, 'transaction_id')}.json"


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temp.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        os.chmod(temp, 0o600)
        os.replace(temp, path)
        os.chmod(path, 0o600)
    finally:
        try:temp.unlink()
        except FileNotFoundError:pass


def _encode_snapshot(snapshot: dict[str, ProviderSnapshot]) -> dict[str, dict[str, Any]]:
    result = {}
    for name, item in snapshot.items():
        validate_provider_snapshot(item)
        result[str(name)] = {
            "existed": item.existed,
            "data": base64.b64encode(item.data).decode("ascii") if item.existed else None,
            "mode": item.mode, "uid": item.uid, "gid": item.gid,
            "xattrs": {k: base64.b64encode(v).decode("ascii")
                       for k, v in item.xattrs.items()} if item.existed else None,
        }
    return result


def _decode_snapshot(raw: Any) -> dict[str, ProviderSnapshot]:
    if not isinstance(raw, dict):
        raise MaintenanceGameUpdateError("invalid provider metadata checkpoint")
    result = {}
    for name, item in raw.items():
        if not isinstance(item, dict) or type(item.get("existed")) is not bool:
            raise MaintenanceGameUpdateError("invalid provider metadata checkpoint entry")
        existed = item["existed"]
        try:
            if existed:
                # v1 checkpoints lack ownership/ACL receipts. Do not guess.
                if not isinstance(item.get("data"), str) or not isinstance(item.get("xattrs"), dict):
                    raise ValueError("missing permission receipt")
                snapshot = ProviderSnapshot(True,
                    base64.b64decode(item["data"], validate=True),
                    item.get("mode"), item.get("uid"), item.get("gid"),
                    {k: base64.b64decode(v, validate=True) for k, v in item["xattrs"].items()})
            else:
                if any(item.get(k) is not None for k in ("data", "mode", "uid", "gid", "xattrs")):
                    raise ValueError("invalid absent receipt")
                snapshot = ProviderSnapshot(False, None, None, None, None, None)
            validate_provider_snapshot(snapshot)
        except (ValueError, TypeError, PermissionError) as exc:
            raise MaintenanceGameUpdateError("invalid or incomplete provider permission checkpoint; recovery required") from exc
        result[str(name)] = snapshot
    return result


def _all_stopped(config: dict[str, Any], instance_ids: list[str]) -> None:
    unsafe=[]
    for instance_id in instance_ids:
        try:state=str(instance_runtime.status(config,instance_id).get("observed_state") or "unknown").lower()
        except Exception:state="unknown"
        if state!="stopped":unsafe.append(f"{instance_id}:{state}")
    if unsafe:raise MaintenanceGameUpdateError("shared game-data maintenance requires every affected instance stopped: "+",".join(unsafe))


def _load(selection: dict[str, Any], transaction_id: str) -> tuple[dict[str, Any], Path]:
    path=_path(transaction_id)
    try:payload=json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:raise MaintenanceGameUpdateError("maintenance game update transaction not found") from exc
    except (OSError,ValueError) as exc:raise MaintenanceGameUpdateError("maintenance game update transaction is unreadable") from exc
    if not isinstance(payload,dict) or payload.get("kind")!="CapivaraMaintenanceGameUpdateTransaction":raise MaintenanceGameUpdateError("invalid maintenance game update transaction")
    instance_id,record,_=_context(selection)
    try:
        _local_agent_config(record)
    except ServerUpdateError as exc:
        raise MaintenanceGameUpdateError(str(exc)) from exc
    if str(payload.get("instance_id") or "")!=instance_id:raise MaintenanceGameUpdateError("maintenance transaction belongs to another instance")
    if str(payload.get("agent_id") or "")!=str(record.get("agent_id") or ""):raise MaintenanceGameUpdateError("maintenance transaction belongs to another Agent")
    if str(payload.get("game_id") or "")!=str(record.get("game_id") or ""):raise MaintenanceGameUpdateError("maintenance transaction belongs to another game")
    directory = str(record.get("working_directory") or "").strip()
    if not directory or not Path(directory).is_absolute():
        raise MaintenanceGameUpdateError("maintenance instance has no absolute installation path")
    try:
        current_target = Path(directory).resolve(strict=True)
        checkpoint_target = Path(str(payload.get("target") or "")).resolve(strict=True)
    except OSError as exc:
        raise MaintenanceGameUpdateError("maintenance installation path is unavailable") from exc
    if current_target != checkpoint_target:
        raise MaintenanceGameUpdateError("maintenance instance installation changed since prepare")
    affected = payload.get("affected_instances")
    if not isinstance(affected, list) or instance_id not in affected:
        raise MaintenanceGameUpdateError("maintenance checkpoint has invalid affected instances")
    for current in affected:
        other = instance_runtime.get_instance(str(current))
        if not isinstance(other, dict) or str(other.get("agent_id") or "") != str(record.get("agent_id") or ""):
            raise MaintenanceGameUpdateError("maintenance affected instance ownership changed")
        other_directory = str(other.get("working_directory") or "").strip()
        if not other_directory or not Path(other_directory).is_absolute():
            raise MaintenanceGameUpdateError("maintenance affected instance installation is missing")
        try:
            other_target = Path(other_directory).resolve(strict=True)
        except OSError as exc:
            raise MaintenanceGameUpdateError("maintenance affected installation is unavailable") from exc
        if other_target != checkpoint_target:
            raise MaintenanceGameUpdateError("maintenance affected installation changed since prepare")
    return payload,path


def _prepare_locked(selection:dict[str,Any],target:Path,installer:Callable[[Path],None],steamcmd:str|None=None)->dict[str,Any]:
    instance_id,record,meta=_context(selection);config=_local_agent_config(record);game=str(record.get("game_id") or "");target=Path(target).resolve();affected=_affected(config,game,target,instance_id);require_admitted_instances(STATE_ROOT,affected);_all_stopped(config,affected);reject_prepared_dayz_transaction(target,transaction_root=TRANSACTION_ROOT) if game=="dayz" else None;before=detect_update(selection,target,steamcmd)
    if before.get("state")=="up_to_date":return {"changed":False,"transaction_id":None,"affected_instances":affected,"update_status_before":before,"update_status_after":before}
    require_content_replace_access(target, reject_pending_content=True)
    backup_enabled = game == "dayz" or bool(meta.get("backup_before_update", True))
    if backup_enabled:
        persist_update_storage_limits(config, affected, selection)
        for current in affected:
            preflight_create_lock(current)
            preflight_update_backup_storage(config, current)
    staging=None;previous=None;activated=False;provider_snapshot={};backups=[]
    try:
        _ensure_staging_space(target);provider_snapshot=_provider_metadata_snapshot(selection,target);staging=prepare_staging(target);installer(staging);staged=detect_update(selection,staging,steamcmd,force_refresh=True)
        if staged.get("detector_supported") and staged.get("state")!="up_to_date":raise MaintenanceGameUpdateError("staged server version validation failed")
        if backup_enabled:
            _all_stopped(config, affected)
            for current in affected:
                detail=create_backup(config,{"instance_id":current,"policy":{"mode":"full","compression":"gzip","retention_count":7,"consistency":"stopped"}});backups.append({"instance_id":current,"backup_id":detail.get("backup_id"),"sha256":detail.get("sha256"),"size_bytes":detail.get("size_bytes")})
        require_replacement_access(target, staging)
        _all_stopped(config, affected)
        if set(_affected(config,game,target,instance_id))!=set(affected):raise MaintenanceGameUpdateError("affected instance set changed before activation")
        require_admitted_instances(STATE_ROOT,affected)
        previous=activate(target,staging);staging=None;activated=True;after=detect_update(selection,target,steamcmd,force_refresh=True)
        if after.get("detector_supported") and after.get("state")!="up_to_date":raise MaintenanceGameUpdateError("activated server version validation failed")
        transaction_id="game-update-"+uuid.uuid4().hex;checkpoint={"schema_version":2,"kind":"CapivaraMaintenanceGameUpdateTransaction","transaction_id":transaction_id,"state":"prepared","instance_id":instance_id,"agent_id":str(record.get("agent_id") or ""),"game_id":game,"target":str(target),"previous":str(previous) if previous is not None else None,"provider_snapshot":_encode_snapshot(provider_snapshot),"affected_instances":affected};_write(_path(transaction_id),checkpoint)
        return {"changed":True,"transaction_id":transaction_id,"affected_instances":affected,"backups":backups,"checkpoint_retention_version":1,"update_status_before":before,"update_status_after":after,"rollback_supported":True}
    except Exception as original:
        # Fail closed: never report an original update error if rollback did
        # not restore the previous tree. Retain trees for manual recovery.
        if activated:
            try:
                if set(_affected(config,game,target,instance_id))!=set(affected):raise MaintenanceGameUpdateError("affected instance set changed before rollback")
                require_admitted_instances(STATE_ROOT,affected)
                restored = rollback(target,previous)
            except Exception as rollback_exc:
                raise MaintenanceGameUpdateError(
                    "maintenance rollback failed; game-data trees retained"
                ) from rollback_exc
            if not restored:
                raise MaintenanceGameUpdateError(
                    "maintenance rollback tree is unavailable; game-data trees retained"
                ) from original
        # Only clean staging after successful recovery of both content and
        # provider metadata. Do not suppress an unsuccessful metadata restore.
        try:
            restore_files(provider_snapshot)
        except Exception as metadata_exc:
            raise MaintenanceGameUpdateError(
                "maintenance provider metadata restore failed; staging retained"
            ) from metadata_exc
        cleanup_staging(staging)
        raise


def _finalize_locked(selection:dict[str,Any],transaction_id:str)->dict[str,Any]:
    checkpoint,path=_load(selection,transaction_id)
    if str(checkpoint.get("state") or "")!="prepared":raise MaintenanceGameUpdateError("maintenance transaction is not prepared")
    previous=Path(str(checkpoint["previous"])).resolve() if checkpoint.get("previous") else None;commit(previous);checkpoint["state"]="committed";_write(path,checkpoint);path.unlink(missing_ok=True);return {"transaction_id":transaction_id,"state":"committed","changed":True}


def _rollback_transaction_locked(selection:dict[str,Any],transaction_id:str)->dict[str,Any]:
    checkpoint,path=_load(selection,transaction_id)
    if str(checkpoint.get("state") or "")!="prepared":raise MaintenanceGameUpdateError("maintenance transaction is not prepared")
    instance_id,record,_=_context(selection);config=_local_agent_config(record);affected=[str(value) for value in checkpoint.get("affected_instances") or []];_all_stopped(config,affected);target=Path(str(checkpoint.get("target") or "")).resolve();previous=Path(str(checkpoint["previous"])).resolve() if checkpoint.get("previous") else None
    provider_snapshot = _decode_snapshot(checkpoint.get("provider_snapshot"))
    if set(_affected(config,str(record.get("game_id") or ""),target,instance_id))!=set(affected):raise MaintenanceGameUpdateError("affected instance set changed before rollback")
    require_admitted_instances(STATE_ROOT,affected)
    if not rollback(target,previous):raise MaintenanceGameUpdateError("maintenance rollback tree is unavailable")
    restore_files(provider_snapshot);checkpoint["state"]="rolled_back";_write(path,checkpoint);path.unlink(missing_ok=True);return {"transaction_id":transaction_id,"state":"rolled_back","changed":True,"instance_id":instance_id}


def prepare(selection:dict[str,Any],target:Path,installer:Callable[[Path],None],steamcmd:str|None=None)->dict[str,Any]:
 instance_id,record,_=_context(selection);config=_local_agent_config(record);game=str(record.get("game_id") or "")
 target=Path(target).resolve(strict=True);affected=_affected(config,game,target,instance_id)
 def run():
  with update_admission(STATE_ROOT,affected):
   if set(_affected(config,game,target,instance_id))!=set(affected):raise MaintenanceGameUpdateError("affected instance set changed during update admission")
   return _prepare_locked(selection,target,installer,steamcmd)
 if game!="dayz":return run()
 with game_data_update_lock(target,timeout=3):
  return run()


def finalize(selection:dict[str,Any],transaction_id:str)->dict[str,Any]:
 checkpoint,_=_load(selection,transaction_id)
 if checkpoint.get("state")!="prepared":raise MaintenanceGameUpdateError("maintenance transaction is not prepared")
 def run():
  with update_admission(STATE_ROOT,checkpoint["affected_instances"]):
   current,_=_load(selection,transaction_id)
   if current!=checkpoint:raise MaintenanceGameUpdateError("maintenance checkpoint changed during admission")
   return _finalize_locked(selection, transaction_id)
 if checkpoint.get("game_id")!="dayz":return run()
 with game_data_update_lock(Path(checkpoint["target"]), timeout=3):
  return run()


def rollback_transaction(selection:dict[str,Any],transaction_id:str)->dict[str,Any]:
 checkpoint,_=_load(selection,transaction_id)
 if checkpoint.get("state")!="prepared":raise MaintenanceGameUpdateError("maintenance transaction is not prepared")
 def run():
  with update_admission(STATE_ROOT,checkpoint["affected_instances"]):
   current,_=_load(selection,transaction_id)
   if current!=checkpoint:raise MaintenanceGameUpdateError("maintenance checkpoint changed during admission")
   return _rollback_transaction_locked(selection, transaction_id)
 if checkpoint.get("game_id")!="dayz":return run()
 with game_data_update_lock(Path(checkpoint["target"]), timeout=3):
  return run()


__all__=["MaintenanceGameUpdateError","finalize","prepare","rollback_transaction"]
