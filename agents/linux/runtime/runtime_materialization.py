#!/usr/bin/env python3
"""Game-agnostic materialization and desired/observed reconciliation for Agent instances."""
from __future__ import annotations
from pathlib import Path
from typing import Any
import instance_runtime
import privileged_materialization
from adapters import resolve_adapter
from content_activation_projection import activation_snapshot,runtime_projection_inputs
from content_activation_runtime import materialize_content_activation,project_runtime_spec
from runtime_content_projection import requires_privileged_runtime_projection,runtime_projection_requires_inactive
from materializers import resolve_materializer
from runtime_events import emit_runtime_event
from runtime_spec import validate_runtime_spec
from profiles.registry import automatic_start_hold_reason

def _state_dir()->Path:return Path(instance_runtime.STATE_DIR)
def _project(spec:dict[str,Any])->dict[str,Any]:
 iid=str(spec.get("instance_id") or "").strip()

 if not iid:return dict(spec)
 prepared,snapshot=runtime_projection_inputs(iid,spec,activation_snapshot(iid))
 return project_runtime_spec(prepared,snapshot)

def materialize(config:dict[str,Any],spec:dict[str,Any])->dict[str,Any]:
 agent_id=str(config.get("agent_id") or "").strip();projected=_project(spec);normalized=validate_runtime_spec(projected,expected_agent_id=agent_id);emit_runtime_event(_state_dir(),"INSTANCE_RUNTIME_MATERIALIZING",instance_id=normalized["instance_id"],agent_id=agent_id);materializer=resolve_materializer(normalized)
 try:
  content_files=materialize_content_activation(normalized);operation=(privileged_materialization.materialize(config,normalized)["operation"] if runtime_projection_requires_inactive(normalized) else materializer.apply(normalized));record=instance_runtime.register_instance({**normalized,"observed_state":"unknown","materialized":True});event=emit_runtime_event(_state_dir(),"INSTANCE_RUNTIME_READY",instance_id=normalized["instance_id"],agent_id=agent_id,data={"adapter":normalized["adapter"],"changed":bool(operation.get("changed")),"content_files":content_files});return {"spec":normalized,"instance":record,"operation":operation,"content_files":content_files,"event":event}
 except Exception as exc:
  emit_runtime_event(_state_dir(),"INSTANCE_RUNTIME_FAILED",instance_id=normalized["instance_id"],agent_id=agent_id,data={"phase":"materialize","error":str(exc)[:2000]});raise

def reconcile(config:dict[str,Any],instance_id:str)->dict[str,Any]:
 record=instance_runtime._owned(config,instance_id)
 reason=automatic_start_hold_reason(_state_dir(),record) if record.get("desired_state")=="running" else None
 if reason:
  observed=instance_runtime._observed_state(instance_runtime._adapter_state(record),"unknown")
  if observed!="running":
   updated=instance_runtime.register_instance({**record,"observed_state":observed})
   return {"instance_id":instance_id,"desired_state":"running","observed_state":observed,"changed":False,"deferred":True,"start_held":True,"reason":reason,"instance":updated}
 projected=_project(record)
 if projected!=record:record=instance_runtime.register_instance(projected)
 normalized=validate_runtime_spec(record,expected_agent_id=str(config.get("agent_id") or ""));materializer=resolve_materializer(normalized);materialized=materializer.inspect(normalized)
 if not materialized.get("exists") or not materialized.get("owned"):raise RuntimeError("instance runtime is not safely materialized")
 private_content=("content_projection" in normalized)
 if not materialized.get("matches"):
  if runtime_projection_requires_inactive(normalized):
   state=resolve_adapter(normalized).status(normalized)
   if state.get("running") and normalized["desired_state"]=="stopped":
    resolve_adapter(normalized).stop(normalized)
   elif state.get("active_state") not in {"inactive","failed"} or state.get("main_pid"):
    return {"instance_id":instance_id,"desired_state":normalized["desired_state"],"observed_state":instance_runtime._observed_state(state,record.get("observed_state")),"changed":False,"deferred":True,"reason":"content_projection_requires_stop","instance":record}
  if private_content or requires_privileged_runtime_projection(normalized):privileged_materialization.materialize(config,normalized)
  else:materializer.apply(normalized)
 content_files=(privileged_materialization.sync_private_content(config,normalized) if private_content else materialize_content_activation(normalized))
 adapter=resolve_adapter(normalized);before=adapter.status(normalized);desired=normalized["desired_state"];running=bool(before.get("running"));operation=None
 if desired=="running" and not running:
  reason=automatic_start_hold_reason(_state_dir(),record)
  if reason:
   observed=instance_runtime._observed_state(before,"unknown")
   updated=instance_runtime.register_instance({**record,"observed_state":observed})
   return {"instance_id":instance_id,"desired_state":desired,"observed_state":observed,"changed":False,"deferred":True,"start_held":True,"reason":reason,"instance":updated}
  operation=adapter.start(normalized)
 elif desired=="stopped" and running:operation=adapter.stop(normalized)
 after=adapter.status(normalized);observed=instance_runtime._observed_state(after,record.get("observed_state"));updated=instance_runtime.register_instance({**record,"observed_state":observed});event=emit_runtime_event(_state_dir(),"INSTANCE_RUNTIME_RECONCILED",instance_id=normalized["instance_id"],agent_id=normalized["agent_id"],data={"desired_state":desired,"observed_state":observed,"changed":True,"content_files":content_files}) if operation else None;return {"instance_id":normalized["instance_id"],"desired_state":desired,"observed_state":observed,"changed":operation is not None,"operation":operation,"content_files":content_files,"instance":updated,"event":event}

def remove(config:dict[str,Any],instance_id:str)->dict[str,Any]:
 record=instance_runtime._owned(config,instance_id);normalized=validate_runtime_spec(record,expected_agent_id=str(config.get("agent_id") or ""));adapter=resolve_adapter(normalized);state=adapter.status(normalized);stopped=None
 if bool(state.get("running")):stopped=adapter.stop(normalized)
 operation=resolve_materializer(normalized).remove(normalized)
 try:instance_runtime._instance_path(instance_id).unlink()
 except FileNotFoundError:pass
 event=emit_runtime_event(_state_dir(),"INSTANCE_RUNTIME_REMOVED",instance_id=normalized["instance_id"],agent_id=normalized["agent_id"],data={"changed":bool(operation.get("changed"))});return {"instance_id":normalized["instance_id"],"stop":stopped,"operation":operation,"event":event}
__all__=["materialize","reconcile","remove"]
