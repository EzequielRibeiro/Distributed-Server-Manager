#!/usr/bin/env python3
"""Service layer for Customer Instance Workspace v2."""
from __future__ import annotations
import json
from pathlib import Path, PurePosixPath
from typing import Any
from customer_latency_probe import approved_probe
from alert_repository import AlertSession,dialect_for_backend
from agent_instance_provisioning_repository import AgentInstanceProvisioningRepository
from agent_instance_runtime_health_repository import AgentInstanceRuntimeHealthRepository
from agent_runtime_repository import AgentRuntimeRepository
from instance_provisioning_projection import dashboard_provision_state
from minecraft_recovery_assessment import recovery_assessment
from minecraft_current_neoforge_assessment import current_neoforge_assessment
from minecraft_recovery_customer_projection import visible_provision_after_recovery
from backup_repository import BackupRepository
from backup_history_projection import annotate_backup_jobs
from catalog_resource_profiles_http import catalog_resource_profiles
from core.workspace_resource_policy import resolve_workspace_resource_policy
from instance_file_repository import InstanceFileRepository
from configuration_repository import ConfigurationRepository
from runtime_secret_repository import RuntimeSecretOutbox
from instance_workspace_policy import INSTANCE_PERMISSIONS,content_ui_sections,effective_content_policy,enforce_managed_content_mutation,require_permission,validate_server_settings,validate_startup_values
from instance_activity_repository import InstanceActivityRepository
from instance_workspace_repository import InstanceWorkspaceRepository
from runtime_instance_projection import project_runtime_state
from runtime_workspace_catalog import allowed_runtimes,contract_entitlements,runtime_workspace_capabilities

def confirm_customer_risk(backend, user, context, instance_id, payload, action, target=None):
    if payload.get("confirm_risk") is not True:
        raise ValueError("Confirme a responsabilidade pelo backup antes de prosseguir.")
    InstanceActivityRepository(backend).record(
        instance_id=instance_id, customer_id=context.get("customer_id"),
        username=str(user.get("username") or user.get("id") or ""),
        role=str(user.get("role") or ""), activity="BACKUP_RESPONSIBILITY_CONFIRMED",
        category="operation", result="confirmed", target_type=action, target_name=target,
        details={"summary": f"{user.get('username') or 'Usuário'} confirmou a responsabilidade pelo backup para {action}.",
                 "changes": {"operation": action, "backup_responsibility_confirmed": True}},
    )


def _json(value,default):
 if isinstance(value,(dict,list)):return value
 try:result=json.loads(str(value))
 except (TypeError,ValueError):return default
 return result if isinstance(result,type(default)) else default

class CustomerInstanceWorkspaceService:
 def __init__(self,backend,root:Path):self.backend=backend;self.root=Path(root);self.repo=InstanceWorkspaceRepository(backend);self.provisioning=AgentInstanceProvisioningRepository(backend);self.files=InstanceFileRepository(backend);self.backups=BackupRepository(backend);self.runtime_health=AgentInstanceRuntimeHealthRepository(backend);self.agent_runtime=AgentRuntimeRepository(backend);self.dialect=dialect_for_backend(backend)
 def _session(self,c):return AlertSession(self.backend,c)
 def permissions(self,user:dict[str,Any],instance_id:str)->set[str]:
  role=str((user or {}).get("role") or "").lower()
  if role in {"admin","controller"}:return set(INSTANCE_PERMISSIONS)
  if role!="customer":return set()
  return self.repo.effective_permissions_for(str(user.get("username") or ""),instance_id)
 def require(self,user,instance_id,permission):require_permission(self.permissions(user,instance_id),permission);return self.repo.instance_context(instance_id)
 def _ports(self,instance_id):
  ph=self.dialect.placeholder
  with self.backend.connect() as c:
   s=self._session(c)
   try:rows=s.execute(f"SELECT name,protocol,port,bind_address FROM instance_ports WHERE instance_id={ph} ORDER BY port,name",(instance_id,)).fetchall()
   finally:s.close()
  return [dict(x) for x in rows]
 def _location(self,agent_id):
  ph=self.dialect.placeholder
  with self.backend.connect() as c:
   s=self._session(c)
   try:row=s.execute("SELECT a.name AS agent_name,a.status AS agent_status,a.metadata_json,l.public_host,l.latitude,l.longitude,d.id AS datacenter_id,d.name AS datacenter_name,d.city,d.country_code,r.id AS region_id,r.name AS region_name,r.country_code AS region_country_code FROM agents a LEFT JOIN agent_locations l ON l.agent_id=a.id LEFT JOIN datacenters d ON d.id=l.datacenter_id LEFT JOIN regions r ON r.id=d.region_id "+f"WHERE a.id={ph}",(agent_id,)).fetchone()
   finally:s.close()
  if row is None:return {}
  value=dict(row);value["agent_metadata"]=_json(value.pop("metadata_json",None),{});return value
 def _customer_storage_summary(self,user,context):
  """Only account owners see the combined tenant usage, not invited teammates."""
  customer_id=context.get("customer_id")
  if customer_id is None:return None
  role=str((user or {}).get("role") or "").lower()
  if role not in {"admin","controller","customer"}:return None
  ph=self.dialect.placeholder
  with self.backend.connect() as c:
   session=self._session(c)
   try:
    if role=="customer":
     allowed=session.execute(
      f"SELECT 1 FROM customer_account_members WHERE customer_id={ph} AND username={ph} AND account_role='owner'",
      (customer_id,str((user or {}).get("username") or "").lower()),
     ).fetchone()
     if allowed is None:return None
    instances=[dict(row) for row in session.execute(
     f"SELECT id,agent_id FROM instances WHERE customer_id={ph} ORDER BY id",(customer_id,)
    ).fetchall()]
    agent_ids=sorted({str(i.get("agent_id") or "") for i in instances if i.get("agent_id")})
    agents={}
    if agent_ids:
     rows=session.execute(
      f"SELECT id,metadata_json FROM agents WHERE id IN ({self.dialect.parameters(len(agent_ids))})",
      tuple(agent_ids),
     ).fetchall()
     agents={str(row["id"]):_json(row["metadata_json"],{}) for row in rows}
   finally:session.close()
  instance_total=backup_total=physical_total=0
  complete=True
  for item in instances:
   metadata=agents.get(str(item.get("agent_id") or ""),{})
   matches=[entry for entry in metadata.get("instance_telemetry") or []
            if isinstance(entry,dict) and str(entry.get("instance_id") or "")==str(item["id"])]
   sample=matches[-1] if matches else {}
   instance_value=sample.get("instance_storage_used_bytes")
   backup_value=sample.get("backup_storage_used_bytes")
   if (sample.get("backup_inventory_status")!="ok"
       or type(instance_value) is not int or instance_value<0
       or type(backup_value) is not int or backup_value<0):
    complete=False
    continue
   physical=sample.get("storage_used_bytes")
   if type(physical) is not int or physical<instance_value+backup_value:
    if any(sample.get(key) is not None for key in ("managed_staging_bytes","temporary_recovery_bytes")):
     complete=False
     continue
    physical=instance_value+backup_value
   instance_total+=instance_value
   backup_total+=backup_value
   physical_total+=physical
  return {
   "status":"ok" if complete else "incomplete",
   "instance_count":len(instances),
   "instance_used_bytes":instance_total if complete else None,
   "backup_used_bytes":backup_total if complete else None,
   "total_used_bytes":physical_total if complete else None,
  }

 def _runtime_projection(self,context):
  agent_id=str(context.get("agent_id") or "").strip();instance_id=str(context.get("id") or context.get("instance_id") or "").strip();observation=None;agent_health="unknown"
  if agent_id:
   try:
    values=self.runtime_health.list_for_agent(agent_id);observation=next((dict(item) for item in values if str(item.get("instance_id") or "")==instance_id),None)
   except Exception:observation=None
   try:agent_health=str(self.agent_runtime.snapshot(agent_id).get("health_status") or "unknown")
   except Exception:agent_health="unknown"
  return project_runtime_state(record=context,runtime_health=observation,agent_health=agent_health,fallback_state=context.get("status") or "unknown",fallback_health="unknown")
 def _contract_policy(self,context,policy):
  game_id=str(context.get("game_id") or "").strip().lower();runtime_id=str(context.get("runtime_id") or "").strip().lower()
  metadata=context.get("contract_metadata") or {};capabilities=runtime_workspace_capabilities(self.root,game_id,runtime_id) if runtime_id else {};entitlements=contract_entitlements(metadata)
  # DayZ's native mod/Workshop access is a game feature, not a paid product tier.
  # Historical standard contracts and their persisted instance policy contain
  # false values written by the former product gate; do not treat those legacy
  # snapshots as an ongoing restriction on DayZ stable. Runtime capability and
  # user permissions are still independently enforced for every operation.
  dayz_native_content=game_id=="dayz" and runtime_id=="dayz.stable"
  if dayz_native_content:
   entitlements["mods"]=True;entitlements["workshop"]=True
  for key,column in (("mods","mods_allowed"),("plugins","plugins_allowed"),("workshop","workshop_allowed"),("external_upload","external_upload_allowed"),("custom_runtime","custom_runtime_allowed")):
   if dayz_native_content and key in {"mods","workshop"}:continue
   if column in policy:entitlements[key]=bool(entitlements.get(key)) and bool(policy.get(column))
  if "mods_allowed" in policy and not bool(policy.get("mods_allowed")) and not dayz_native_content:
   entitlements["modpacks"]=False;entitlements["datapacks"]=False
  return capabilities,effective_content_policy(entitlements,capabilities)
 def _resolved_resource_policy(self,context,policy):
  return resolve_workspace_resource_policy(self.root,context,policy)
 def overview(self,user,instance_id):
  context=self.require(user,instance_id,"instance.view");runtime=self._runtime_projection(context);policy=self._resolved_resource_policy(context,self.repo.workspace_policy(instance_id));permissions=self.permissions(user,instance_id);telemetry=(self.repo.telemetry(instance_id,1) or [{}])[-1];location=self._location(str(context.get("agent_id") or ""));capabilities,content=self._contract_policy(context,policy);agent_meta=location.get("agent_metadata") if isinstance(location.get("agent_metadata"),dict) else {};latest={}
  for item in agent_meta.get("instance_telemetry") or []:
   if isinstance(item,dict) and str(item.get("instance_id"))==instance_id:latest=item
  telemetry={**latest,**telemetry};storage_limit=policy.get("storage_limit_bytes");used=latest.get("instance_storage_used_bytes");used=used if type(used) is int and used>=0 else None;storage_pct=(float(used)/float(storage_limit)*100) if used is not None and storage_limit else None;inventory_ok=telemetry.get("backup_inventory_status")=="ok" and isinstance(telemetry.get("backup_storage_used_bytes"),int);customer_storage=self._customer_storage_summary(user,context) if context.get("customer_id") is not None else None;metadata=context.get("instance_metadata") if isinstance(context.get("instance_metadata"),dict) else {};legacy_provision=metadata.get("provision") if isinstance(metadata,dict) else None;distributed_provision=self.provisioning.latest_for_instance(instance_id);provision=dashboard_provision_state(distributed_provision) if distributed_provision is not None else legacy_provision
  if isinstance(provision,dict) and str(provision.get("stage") or "").lower()=="completed" and int(provision.get("progress") or 0)>=100:provision=None
  recovery=None
  if (str(context.get("game_id") or "").lower()=="minecraft"
      and isinstance(distributed_provision,dict)
      and distributed_provision.get("status")=="failed"
      and context.get("agent_id")):
   try:
    recovery=recovery_assessment(self.backend,instance_id=instance_id,agent_id=str(context["agent_id"]))
   except Exception:
    recovery={"status":"unavailable","allow_clear_previous_failure":False}
   # Independent present-state verification is exposed for diagnosis only.
   # It cannot impersonate a recovered migration or hide provisioning history.
   try:
    current_neoforge=current_neoforge_assessment(
     self.backend,instance_id=instance_id,agent_id=str(context["agent_id"]))
   except Exception:
    current_neoforge={"status":"unavailable","allow_clear_previous_failure":False}
   if isinstance(recovery,dict):
    recovery["current_neoforge"]=current_neoforge
   provision=visible_provision_after_recovery(provision,recovery)
  instance={k:context.get(k) for k in ("id","name","node_id","game_id","edition","runtime_id","variant","game_version","status","agent_id","contract_id")};instance["persisted_status"]=context.get("status");instance["status"]=runtime.get("state") or "unknown"
  probe_url=None
  if str((user or {}).get("role") or "").lower()=="customer" and location.get("agent_status")=="active":
   probe_url=approved_probe(str(context.get("agent_id") or ""),agent_meta)
  return {"instance":instance,"runtime":runtime,"client_latency_probe_url":probe_url,"permissions":sorted(permissions),"policy":policy,"content_policy":content.as_dict(),"content_sections":content_ui_sections(content),"runtime_capabilities":capabilities,"ports":self._ports(instance_id),"location":{k:location.get(k) for k in ("public_host","datacenter_id","datacenter_name","city","country_code","region_id","region_name","region_country_code","agent_name")},"telemetry":telemetry, "storage":{"used_bytes":used,"limit_bytes":storage_limit,"percent":storage_pct,"accounting_status":"ok" if inventory_ok else "incomplete","instance_used_bytes":used,"backup_used_bytes":telemetry.get("backup_storage_used_bytes") if inventory_ok else None,"backup_files":telemetry.get("backup_storage_file_count") if inventory_ok else None,"manifest_only_files":telemetry.get("backup_manifest_only_count") if inventory_ok else None,"invalid_files":telemetry.get("backup_invalid_count") if inventory_ok else None},"customer_storage":customer_storage,"provision":provision,"recovery":recovery,"console":{"read":"console.read" in permissions,"execute":"console.execute" in permissions,"supported":bool((capabilities.get("console") or {}).get("supported"))},"upgrade":{"allowed":"contract.upgrade" in permissions,"current_profile_id":policy.get("resource_profile_id")}}
 def telemetry(self,user,instance_id,limit=240):self.require(user,instance_id,"instance.view");return self.repo.telemetry(instance_id,limit)
 def console_output(self,user,instance_id,limit=300):self.require(user,instance_id,"console.read");return self.repo.console_output(instance_id,limit)
 def console_command_status(self,user,instance_id,command_id):
  self.require(user,instance_id,"console.read");item=self.repo.console_command(str(command_id or "").strip())
  if str(item.get("instance_id") or "")!=str(instance_id):raise PermissionError("console command belongs to another instance")
  result=item.get("result") if isinstance(item.get("result"),dict) else {}
  return {"command_id":item.get("command_id"),"instance_id":item.get("instance_id"),"status":item.get("status"),"last_error":item.get("last_error"),"completed_at":item.get("completed_at"),"result":result}
 def agent_console_output(self,user,instance_id,limit=300):
  context=self.require(user,instance_id,"console.read");agent_id=str(context.get("agent_id") or "").strip();limit=max(1,min(int(limit),1000));location=self._location(agent_id) if agent_id else {};metadata=location.get("agent_metadata") if isinstance(location.get("agent_metadata"),dict) else {};state={}
  for item in metadata.get("instance_console_state") or []:
   if isinstance(item,dict) and str(item.get("instance_id") or "")==str(instance_id):state=item;break
  output=state.get("output") if isinstance(state.get("output"),list) else [];runtime={}
  if agent_id:
   try:runtime=self.agent_runtime.snapshot(agent_id,refresh_health=False)
   except Exception:runtime={}
  return {"lines":[str(line).replace("\x00","")[:2000] for line in output[-limit:]],"transport":state.get("transport"),"supported":bool(state.get("supported")),"agent_health":str(runtime.get("health_status") or "unknown"),"last_seen":runtime.get("last_seen")}
 def send_console(self,user,instance_id,command):
  context=self.require(user,instance_id,"console.execute");caps=runtime_workspace_capabilities(self.root,str(context.get("game_id") or ""),str(context.get("runtime_id") or ""))
  if not bool((caps.get("console") or {}).get("supported")):raise PermissionError("runtime game console is not available")
  text=str(command or "").strip();token=text.lstrip("/").split(None,1)[0].lower() if text else ""
  if str(context.get("game_id") or "").lower()=="palworld" and token=="adminpassword":raise PermissionError("/AdminPassword não pode ser enviado pelo Console do Capivara porque credenciais não podem entrar no histórico de comandos.")
  return self.repo.enqueue_console(agent_id=str(context.get("agent_id") or ""),instance_id=instance_id,command_text=text,requested_by=str(user.get("username") or ""))
 def startup(self,user,instance_id):
  context=self.require(user,instance_id,"startup.read");policy=self._resolved_resource_policy(context,self.repo.workspace_policy(instance_id));caps=runtime_workspace_capabilities(self.root,str(context.get("game_id") or ""),str(context.get("runtime_id") or ""));declaration=caps.get("startup_parameters") or {};stored=dict(policy.get("startup") or {});values={key:stored.get(key,spec.get("default","")) for key,spec in declaration.items() if isinstance(spec,dict)};return {"values":values,"declaration":declaration,"resource_limits":{k:policy.get(k) for k in ("cpu_limit_cores","memory_limit_bytes","storage_limit_bytes","player_limit")}}
 def save_startup(self,user,instance_id,values):
  context=self.require(user,instance_id,"startup.write");policy=self._resolved_resource_policy(context,self.repo.workspace_policy(instance_id));caps=runtime_workspace_capabilities(self.root,str(context.get("game_id") or ""),str(context.get("runtime_id") or ""));policy["startup"]=validate_startup_values(values,caps.get("startup_parameters") or {});return self.repo.save_workspace_policy(instance_id,policy)
 def _server_settings_value(self,stored):
  raw=dict((stored or {}).get("value") or {})
  nested=raw.get("settings")
  return dict(nested) if isinstance(nested,dict) else {str(k):v for k,v in raw.items() if k not in {"declaration","runtime_id","dynamic_values","player_limit"}}
 def _server_settings_dynamic_value(self,stored):
  raw=dict((stored or {}).get("value") or {});nested=raw.get("dynamic_values")
  return dict(nested) if isinstance(nested,dict) else {}
 def server_settings(self,user,instance_id):
  context=self.require(user,instance_id,"settings.read");policy=self._resolved_resource_policy(context,self.repo.workspace_policy(instance_id));caps=runtime_workspace_capabilities(self.root,str(context.get("game_id") or ""),str(context.get("runtime_id") or ""));declaration=dict(caps.get("server_settings") or {});repo=ConfigurationRepository(self.backend);repo.initialize();stored=repo.get(scope_type="instance",scope_id=instance_id,namespace="capivara.instance.server-settings");values=self._server_settings_value(stored);return {"values":values,"declaration":declaration,"revision":(stored or {}).get("revision"),"checksum":(stored or {}).get("checksum"),"restart_required":bool(declaration.get("restart_required",True)),"resource_limits":{"player_limit":policy.get("player_limit")}}
 def queue_server_settings_surface(self,user,instance_id):
  context=self.require(user,instance_id,"settings.read");actor=str((user or {}).get("username") or (user or {}).get("id") or "settings-reader");caps=runtime_workspace_capabilities(self.root,str(context.get("game_id") or ""),str(context.get("runtime_id") or ""));declaration=dict(caps.get("server_settings") or {})
  return self.files.enqueue(agent_id=str(context.get("agent_id") or ""),instance_id=instance_id,action="settings_surface",requested_by=actor,payload={"declaration":declaration},policy={})
 def server_settings_surface_status(self,user,instance_id,command_id):
  self.require(user,instance_id,"settings.read");state=self.files.snapshot(str(command_id or ""))
  if str(state.get("instance_id") or "")!=str(instance_id):raise PermissionError("server settings read belongs to another instance")
  if str(state.get("action") or "")!="settings_surface":raise PermissionError("invalid server settings read command")
  return state
 def _surface_value(self,field,raw,player_limit=None):
  kind=str((field or {}).get("type") or "string").lower()
  if kind=="string_list":
   if not isinstance(raw,list):raise ValueError("server setting must be a string list")
   maximum_items=int((field or {}).get("max_items") or 128);maximum_length=int((field or {}).get("max_length") or 8192)
   if len(raw)>maximum_items:raise ValueError("too many server setting list items")
   value=[]
   for item in raw:
    text=str(item)
    if any(ch in text for ch in ("\x00","\r","\n")) or len(text)>maximum_length:raise ValueError("invalid server setting list item")
    value.append(text)
  elif kind=="boolean":
   if not isinstance(raw,bool):raise ValueError("server setting must be boolean")
   value=raw
  elif kind=="integer":
   if isinstance(raw,bool):raise ValueError("server setting must be integer")
   value=int(raw)
  elif kind=="number":
   if isinstance(raw,bool):raise ValueError("server setting must be numeric")
   value=float(raw)
  else:
   value=str(raw)
   if any(ch in value for ch in ("\x00","\r","\n")):raise ValueError("invalid server setting text")
   if len(value)>int((field or {}).get("max_length") or 8192):raise ValueError("server setting is too long")
  if (field or {}).get("min") is not None and isinstance(value,(int,float)) and float(value)<float(field["min"]):raise ValueError("server setting below minimum")
  maximum=(field or {}).get("max")
  if str((field or {}).get("logical_id") or "")=="max_players" and player_limit is not None:maximum=min(float(maximum),float(player_limit)) if maximum is not None else float(player_limit)
  if maximum is not None and isinstance(value,(int,float)) and float(value)>float(maximum):raise ValueError("server setting above maximum")
  allowed=(field or {}).get("allowed")
  if isinstance(allowed,list) and allowed and value not in allowed:raise ValueError("invalid server setting value")
  if bool((field or {}).get("safe_relative_path")):
   candidate=PurePosixPath(str(value).replace("\\","/"))
   if candidate.is_absolute() or ".." in candidate.parts:raise ValueError("server setting path must stay relative")
  return value
 def _enforce_dayz_surface_constraint(self,context,field,value):
  if str(context.get("game_id") or "").lower()!="dayz" or str(field.get("path") or "")!="serverDZ.cfg":return
  key=str(field.get("key") or "")
  allowed={"thirdPersonView":(0,1,2),"verifySignatures":(0,1,2)}
  minimum={"vonCodecQuality":0,"loginQueueConcurrentPlayers":1,"loginQueueMaxPlayers":1,"instanceId":1}
  if key=="guaranteedUpdates":raise ValueError("guaranteedUpdates is fixed and cannot be edited")
  if key not in allowed and key not in minimum:return
  if isinstance(value,bool) or not isinstance(value,int):raise ValueError("DayZ setting must be an integer: "+key)
  if key in allowed and value not in allowed[key]:raise ValueError("invalid DayZ setting value: "+key)
  if key in minimum and value<minimum[key]:raise ValueError("DayZ setting below minimum: "+key)
  if key=="vonCodecQuality" and value>30:raise ValueError("DayZ setting above maximum: "+key)
 def _validate_server_setting_relationships(self,fields,dynamic):
  by_key={}
  for field_id,value in (dynamic or {}).items():
   field=(fields or {}).get(str(field_id))
   if isinstance(field,dict):by_key[str(field.get("key") or "").lower()]=value
  warning=by_key.get("pingwarning");critical=by_key.get("pingcritical");maximum=by_key.get("maxping")
  if warning is not None and critical is not None and float(warning)>float(critical):raise ValueError("pingWarning must be less than or equal to pingCritical")
  if critical is not None and maximum is not None and float(critical)>float(maximum):raise ValueError("pingCritical must be less than or equal to MaxPing")
 def save_server_settings(self,user,instance_id,values,surface_command_id=None,secret_actions=None):
  cleared_protected_fields=[]
  context=self.require(user,instance_id,"settings.write");policy=self._resolved_resource_policy(context,self.repo.workspace_policy(instance_id));caps=runtime_workspace_capabilities(self.root,str(context.get("game_id") or ""),str(context.get("runtime_id") or ""));declaration=dict(caps.get("server_settings") or {});repo=ConfigurationRepository(self.backend);repo.initialize();current=repo.get(scope_type="instance",scope_id=instance_id,namespace="capivara.instance.server-settings");player_limit=policy.get("player_limit");dynamic_patch={};fields={}
  if surface_command_id:
   state=self.server_settings_surface_status(user,instance_id,surface_command_id)
   if str(state.get("status") or "")!="completed":raise RuntimeError("server settings surface is not ready")
   surface=state.get("result") if isinstance(state.get("result"),dict) else {};fields={str(item.get("id") or ""):item for item in surface.get("fields") or [] if isinstance(item,dict) and item.get("id")};logical={}
   protected_refs={}
   secret_actions=secret_actions if isinstance(secret_actions,dict) else {}
   for field_id,action in secret_actions.items():
    field=fields.get(str(field_id))
    if not field:raise PermissionError("unknown server setting")
    if not bool(field.get("editable")) or not bool(field.get("secret")):raise PermissionError("server setting secret action is not allowed")
    if str(action or "").strip().lower()!="remove":raise ValueError("invalid server setting secret action")
    logical_id=str(field.get("logical_id") or "").strip()
    if not logical_id:raise PermissionError("dynamic secret server settings require a catalog declaration")
    name=("SERVER_SETTING_"+logical_id).upper().replace("-","_")
    RuntimeSecretOutbox(self.backend).enqueue(instance_id=instance_id,name=name,action="revoke",requested_by=str((user or {}).get("username") or (user or {}).get("id") or "customer"))
    protected_refs[logical_id+"_ref"]=None
    cleared_protected_fields.append(logical_id)
   for field_id,raw in (values or {}).items():
    field=fields.get(str(field_id))
    if not field:raise PermissionError("unknown server setting")
    if not bool(field.get("editable")):raise PermissionError("server setting is managed by Capivara")
    if bool(field.get("secret")) and raw in {None,""}:continue
    if str(context.get("game_id") or "").lower()=="dayz" and str(field.get("path") or "")=="serverDZ.cfg" and str(field.get("key") or "") in {"thirdPersonView","verifySignatures","vonCodecQuality","loginQueueConcurrentPlayers","loginQueueMaxPlayers","instanceId"}:
     if type(raw) is not int:raise ValueError("DayZ setting must be a strict integer: "+str(field.get("key")))
    value=self._surface_value(field,raw,player_limit)
    self._enforce_dayz_surface_constraint(context,field,value)
    logical_id=str(field.get("logical_id") or "").strip()
    if bool(field.get("secret")):
     if not logical_id:raise PermissionError("dynamic secret server settings require a catalog declaration")
     name=("SERVER_SETTING_"+logical_id).upper().replace("-","_")
     job=RuntimeSecretOutbox(self.backend).enqueue(instance_id=instance_id,name=name,action="put",value=value,requested_by=str((user or {}).get("username") or (user or {}).get("id") or "customer"))
     protected_refs[logical_id+"_ref"]=job["ref"]
    elif logical_id:logical[logical_id]=value
    else:dynamic_patch[str(field_id)]=value
   partial=validate_server_settings(logical,declaration,player_limit=player_limit)
  else:partial=validate_server_settings(values,declaration,player_limit=player_limit)
  merged={**self._server_settings_value(current),**partial};merged=validate_server_settings(merged,declaration,player_limit=player_limit);dynamic={**self._server_settings_dynamic_value(current),**dynamic_patch};self._validate_server_setting_relationships(fields,dynamic);actor=str((user or {}).get("username") or (user or {}).get("id") or "customer");runtime_id=str(context.get("runtime_id") or "").strip();existing_raw=dict((current or {}).get("value") or {});cleared_protected_fields=list(existing_raw.get("cleared_protected_fields") or [])+cleared_protected_fields;protected={**(existing_raw.get("protected_refs") if isinstance(existing_raw.get("protected_refs"),dict) else {})};
  if surface_command_id:
   for key,ref in protected_refs.items():
    if ref is None:protected.pop(key,None)
    else:
     protected[key]=ref
     logical_key=key[:-4] if key.endswith("_ref") else key
     cleared_protected_fields=[item for item in cleared_protected_fields if item!=logical_key]
  payload={"runtime_id":runtime_id,"settings":merged,"dynamic_values":dynamic,"protected_refs":protected,"cleared_protected_fields":sorted(set(cleared_protected_fields)),"player_limit":player_limit,"declaration":declaration};stored=repo.put({"scope_type":"instance","scope_id":instance_id,"namespace":"capivara.instance.server-settings","value":payload},updated_by=actor);row=stored.get("configuration") or {};return {"values":merged,"dynamic_values":dynamic,"declaration":declaration,"revision":row.get("revision"),"checksum":row.get("checksum"),"changed":bool(stored.get("changed")),"restart_required":bool(declaration.get("restart_required",True))}
 def _file_command_policy(self,context,policy):
  caps,content=self._contract_policy(context,policy);return {"storage_limit_bytes":policy.get("storage_limit_bytes"),"content_policy":content.as_dict(),"file_policy":dict(caps.get("file_policy") or {})}
 def queue_file(self,user,instance_id,action,*,path=None,target_path=None,payload=None):
  action=str(action or "").strip().lower();required={"list":"files.read","usage":"files.read","read_text":"files.read","download":"files.download","write_text":"files.edit","upload":"files.upload","mkdir":"files.upload","delete":"files.delete","rename":"files.move","move":"files.move","extract":"files.extract"}.get(action)
  if required is None:raise ValueError("invalid file action")
  context=self.require(user,instance_id,required);policy=self._resolved_resource_policy(context,self.repo.workspace_policy(instance_id));command_policy=self._file_command_policy(context,policy);file_policy=command_policy.get("file_policy") or {}
  mutation_paths=[]
  if action in {"write_text","upload","mkdir","delete"}:mutation_paths.append(path)
  elif action in {"rename","move"}:mutation_paths.extend((path,target_path))
  elif action=="extract":
   if target_path:mutation_paths.append(target_path)
   else:
    source=PurePosixPath(str(path or "").replace("\\","/"));mutation_paths.append(source.parent.as_posix() if source.parts else ".")
  for candidate in mutation_paths:enforce_managed_content_mutation(str(candidate or "."),runtime_rules=file_policy)
  return self.files.enqueue(agent_id=str(context.get("agent_id") or ""),instance_id=instance_id,action=action,requested_by=str(user.get("username") or ""),path=path,target_path=target_path,payload=payload if isinstance(payload,dict) else {},policy=command_policy)
 def file_status(self,user,instance_id,command_id):
  self.require(user,instance_id,"files.read");state=self.files.snapshot(str(command_id or ""))
  if str(state.get("instance_id") or "")!=str(instance_id):raise PermissionError("file command belongs to another instance")
  return state
 def backup_policy(self,user,instance_id):
  self.require(user,instance_id,"backup.read")
  policy=self.repo.backup_policy(instance_id)
  return {**policy,"retention_status":self.backups.retention_status(instance_id,policy.get("retention_mode"))}
 def save_backup_policy(self,user,instance_id,body):self.require(user,instance_id,"backup.create");return self.repo.save_backup_policy(instance_id,enabled=bool(body.get("enabled",True)),schedule_time=body.get("schedule_time") or "04:00",schedule_timezone=body.get("schedule_timezone") or "UTC",healthy_only=True,retention_mode=body.get("retention_mode"))
 def backup_jobs(self,user,instance_id):self.require(user,instance_id,"backup.read");self.backups.initialize();return annotate_backup_jobs(self.backups.list_effective_jobs(instance_id=instance_id,limit=100))
 def backup_catalog(self,user,instance_id):
  """Per-instance physical inventory from the authenticated owning Agent.

  Inventory is observational; an archive may be invalid or unrestorable.
  It is not a successful create job, nor an automatic deletion permission.
  """
  context=self.require(user,instance_id,"backup.read")
  agent_id=str(context.get("agent_id") or "")
  metadata=self._location(agent_id).get("agent_metadata") or {}
  if not isinstance(metadata,dict):metadata={}
  samples=metadata.get("instance_telemetry") or []
  sample=next((item for item in reversed(samples) if isinstance(item,dict)
               and str(item.get("instance_id") or "")==str(instance_id)),{})
  inventory=sample.get("backup_physical_catalog") if isinstance(sample,dict) else None
  if not isinstance(inventory,dict) or inventory.get("status")!="ok" or str(inventory.get("instance_id") or "")!=str(instance_id):
   return {"status":"unavailable","files":[],"total_files":None,"total_bytes":None}
  files=[]
  for row in (inventory.get("files") or [])[:1024]:
   if not isinstance(row,dict):continue
   bid=row.get("backup_id");filename=row.get("filename")
   if not isinstance(filename,str) or len(filename)>255:continue
   if bid is not None and (not isinstance(bid,str) or len(bid)>191):continue
   size=row.get("size_bytes")
   if type(size) is not int or size<0:continue
   files.append({"filename":filename,"backup_id":bid,"size_bytes":size,
                 "kind":"archive_unverified" if row.get("kind")=="archive_unverified" and bid else "other_file",
                 "modified_at":row.get("modified_at"),"physical_verification":"not_checked"})
  return {"status":"ok","instance_id":instance_id,"files":files,
          "total_files":inventory.get("total_files"),
          "total_bytes":inventory.get("total_bytes"),
          "checked_at":inventory.get("checked_at"),
          "truncated":bool(inventory.get("truncated"))}
 def request_backup(self,user,instance_id,action,backup_id=None,*,confirm_risk=False):
  action=str(action or "").lower();required={"create":"backup.create","restore":"backup.restore","delete":"backup.delete"}.get(action)
  if required is None:raise ValueError("invalid backup action")
  self.require(user,instance_id,required)
  if action in {"delete","restore"} and confirm_risk is not True:
   raise ValueError("explicit backup responsibility confirmation required")
  self.backups.initialize()
  if action=="delete":
   target=str(backup_id or "").strip()
   if not target:raise ValueError("backup ID required for customer deletion")
   catalog=self.backup_catalog(user,instance_id)
   if catalog.get("status")=="ok":
    # A customer may remove a physical historical/imported archive, but
    # cannot submit a guessed filename or a non-TAR result/partial file.
    matches=[item for item in catalog.get("files",[])
             if item.get("backup_id")==target and item.get("kind")=="archive_unverified"]
    if len(matches)!=1:raise ValueError("backup file is not uniquely present in physical inventory")
    from datetime import datetime,timezone
    checked=str(catalog.get("checked_at") or "").replace("Z","+00:00")
    try:age=abs((datetime.now(timezone.utc)-datetime.fromisoformat(checked)).total_seconds())
    except (ValueError,TypeError):age=float("inf")
    if age>300:raise ValueError("backup inventory is stale: refresh Agent before deleting")
   else:
    # Compatibility with legacy Agents: preserve deletion of records that
    # the Controller has actually acknowledged, never accept guessed IDs.
    jobs=self.backups.list_effective_jobs(instance_id=instance_id,limit=500)
    if not any(job.get("action")=="create" and job.get("status")=="completed"
               and str(job.get("backup_id"))==target for job in jobs):
     raise ValueError("physical backup inventory is unavailable")
  return self.backups.request(instance_id,action=action,backup_id=backup_id,reason="customer",requested_by=str(user.get("username") or "customer"))
 def upgrade_options(self,user,instance_id):
  context=self.require(user,instance_id,"contract.read");current=self._resolved_resource_policy(context,self.repo.workspace_policy(instance_id));catalog=catalog_resource_profiles(self.root,str(context.get("game_id") or ""));current_id=current.get("resource_profile_id");profiles=[]
  for item in catalog.get("profiles") or []:
   if not isinstance(item,dict):continue
   profile=dict(item);profile["current"]=str(profile.get("id"))==str(current_id);profile["upgrade"]=(not profile["current"] and (current.get("memory_limit_bytes") is None or int(profile.get("memory_mb") or 0)*1024*1024>=int(current.get("memory_limit_bytes") or 0)) and (current.get("storage_limit_bytes") is None or int(profile.get("storage_mb") or 0)*1024*1024>=int(current.get("storage_limit_bytes") or 0)));profiles.append(profile)
  return {"current_profile_id":current_id,"profiles":profiles,"billing_required":True}
 def request_upgrade(self,user,instance_id,profile_id):
  self.require(user,instance_id,"contract.upgrade");options=self.upgrade_options(user,instance_id);target=next((p for p in options["profiles"] if str(p.get("id"))==str(profile_id)),None)
  if target is None or not target.get("upgrade"):raise ValueError("requested resource profile is not an eligible upgrade")
  request=self.repo.create_contract_change(instance_id,str(profile_id),str(user.get("username") or ""));return self.repo.set_contract_change_status(str(request["request_id"]),"pending_billing")
 def runtime_options(self,user,instance_id):
  context=self.require(user,instance_id,"startup.read");return allowed_runtimes(self.root,str(context.get("game_id") or ""),context.get("contract_metadata") or {})

__all__=["CustomerInstanceWorkspaceService"]
