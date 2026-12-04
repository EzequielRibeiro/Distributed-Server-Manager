#!/usr/bin/env python3
"""Apply activation snapshots to Agent runtime specs with rollback/readiness."""
from __future__ import annotations
from typing import Any
import instance_runtime
import privileged_materialization
from dayz_mod_projection import workshop_aliases
from materializers import resolve_materializer
from content_activation_runtime import materialize_content_activation,project_runtime_spec
from content_activation_projection import runtime_projection_inputs

def _materialize(config:dict[str,Any],spec:dict[str,Any])->None:
 materialize_content_activation(spec)
 privileged_materialization.materialize(config,spec)

class ContentActivationApplyError(RuntimeError):pass
class ContentActivationRollbackError(ContentActivationApplyError):pass

def _ready(config:dict[str,Any],instance_id:str)->bool:
 return bool(instance_runtime.doctor(config,instance_id).get("ready"))

def _materializable(record:dict[str,Any])->bool:
 return bool(str(record.get("executable") or "").strip() and str(record.get("working_directory") or record.get("path") or "").strip())

_METADATA_ONLY_FIELDS={"content_activation_checksum","content_dayz_community_missions"}

def _runtime_effective_spec(spec:dict[str,Any])->dict[str,Any]:
 return {key:value for key,value in spec.items() if key not in _METADATA_ONLY_FIELDS}

def apply_activation_snapshots(config:dict[str,Any],snapshots:list[dict[str,Any]])->list[dict[str,Any]]:
 results=[]
 for snapshot in snapshots:
  iid=str(snapshot.get("instance_id") or "").strip()
  if not iid:continue
  previous=instance_runtime._owned(config,iid);new_checksum=str(snapshot.get("checksum") or "")
  if not _materializable(previous):
   results.append({"instance_id":iid,"changed":False,"skipped":True,"reason":"runtime_not_materialized","checksum":new_checksum});continue
  previous,snapshot=runtime_projection_inputs(iid,previous,snapshot)
  projected=project_runtime_spec(previous,snapshot);old_checksum=str(previous.get("content_activation_checksum") or "");new_checksum=str(projected.get("content_activation_checksum") or "")
  if old_checksum==new_checksum:
   if workshop_aliases(projected) and not resolve_materializer(projected).inspect(projected).get("matches"):
    if instance_runtime.status(config,iid).get("observed_state") not in {"stopped","failed"}:
     results.append({"instance_id":iid,"changed":False,"checksum":new_checksum,"deferred":True,"reason":"dayz_projection_requires_stop"});continue
    _materialize(config,projected)
    results.append({"instance_id":iid,"changed":True,"checksum":new_checksum,"restarted":False});continue
   results.append({"instance_id":iid,"changed":False,"checksum":new_checksum});continue
  if _runtime_effective_spec(previous)==_runtime_effective_spec(projected):
   instance_runtime.register_instance(projected)
   results.append({"instance_id":iid,"changed":True,"checksum":new_checksum,"restarted":False,"metadata_only":True});continue
  was_running=instance_runtime.status(config,iid).get("observed_state")=="running"
  try:
   if was_running:instance_runtime.lifecycle(config,iid,"stop")
   instance_runtime.register_instance(projected);_materialize(config,projected)
   if was_running:
    instance_runtime.lifecycle(config,iid,"start")
    if not _ready(config,iid):raise ContentActivationApplyError("content activation failed readiness validation")
   results.append({"instance_id":iid,"changed":True,"checksum":new_checksum,"restarted":was_running})
  except Exception as exc:
   try:
    if was_running:
     try:instance_runtime.lifecycle(config,iid,"stop")
     except Exception:pass
    instance_runtime.register_instance(previous);_materialize(config,previous)
    if was_running:
     instance_runtime.lifecycle(config,iid,"start")
     if not _ready(config,iid):raise ContentActivationApplyError("content activation rollback failed readiness validation")
   except Exception as rollback_exc:raise ContentActivationRollbackError(f"activation failed and rollback failed: {rollback_exc}") from exc
   raise ContentActivationApplyError(str(exc)) from exc
 return results

__all__=["ContentActivationApplyError","ContentActivationRollbackError","apply_activation_snapshots"]
