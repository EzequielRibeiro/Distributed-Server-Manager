#!/usr/bin/env python3
"""Transport-neutral Agent inventory/heartbeat service boundary."""
from __future__ import annotations
import json,re
from pathlib import Path
from typing import Any
from agent_instance_reconciliation_repository import AgentInstanceReconciliationRepository
from agent_instance_runtime_health_repository import AgentInstanceRuntimeHealthRepository
from agent_runtime_repository import AgentRuntimeRepository
from agent_uninstall_repository import AgentUninstallRepository
from yarax_admin_operation_repository import YaraXAdminOperationRepository
from artifact_transfer_repository import ArtifactTransferRepository
from agent_public_network import AgentPublicNetworkRepository
from agent_geolocation import sync_agent_reported_location, controller_location_for_agent
from automation_repository import AutomationRepository
from backup_repository import BackupRepository
from configuration_repository import ConfigurationRepository
from content_repository import ContentRepository
from customer_latency_probe import METADATA_KEY, configured_probes, record_probe
from native_restart_repository import NativeRestartRepository
from dayz_management_repository import DayZManagementRepository
from instance_file_repository import InstanceFileRepository
from instance_file_interactive_policy import pilot_agent, remote_pilot_agent
from instance_resource_repository import InstanceResourceRepository
from instance_storage_pool_migration_repository import InstanceStoragePoolMigrationRepository
from instance_workspace_repository import InstanceWorkspaceRepository
from observability_repository import ObservabilityRepository
from server_update_repository import ServerUpdateRepository
from universal_event_repository import UniversalEventRepository
from permission_reporting import normalize_permission_report, pending_permission_audit, record_permission_report
from alert_repository import AlertSession,dialect_for_backend

HOST_IDENTITY_METADATA_KEY = "capivara_host_identity_v1"


class AgentHostIdentityRequired(PermissionError):
    def __init__(self, agent_id):
        self.agent_id = str(agent_id)
        super().__init__(f"Agent {self.agent_id} must report host_identity")


class AgentHostIdentityCollision(PermissionError):
    def __init__(self, agent_id, expected, presented):
        self.agent_id = str(agent_id);self.expected = str(expected);self.presented = str(presented)
        super().__init__(f"Agent host identity collision: {self.agent_id}")


def _metadata_dict(raw):
    if raw is None:return {}
    if isinstance(raw,dict):return dict(raw)
    if isinstance(raw,(bytes,bytearray)):
        try:value=json.loads(raw.decode("utf-8"))
        except Exception:return {}
    else:
        try:value=json.loads(str(raw))
        except Exception:return {}
    return value if isinstance(value,dict) else {}


def _validate_host_identity(agent_id,body,*,backend):
    """Bind one physical host identity to one logical Agent."""
    presented=str(body.get("host_identity") or "").strip();dialect=dialect_for_backend(backend);ph=dialect.placeholder
    with backend.transaction() as connection:
        session=AlertSession(backend,connection)
        try:
            session.execute(f"UPDATE agents SET metadata_json=metadata_json WHERE id={ph}",(agent_id,))
            row=session.execute(f"SELECT metadata_json FROM agents WHERE id={ph}",(agent_id,)).fetchone()
            if row is None:raise LookupError(f"Agent not found: {agent_id}")
            metadata=_metadata_dict(row["metadata_json"]);expected=str(metadata.get(HOST_IDENTITY_METADATA_KEY) or "").strip()
            if expected:
                if not presented:raise AgentHostIdentityRequired(agent_id)
                if presented!=expected:raise AgentHostIdentityCollision(agent_id,expected,presented)
                return {"status":"matched","host_identity":expected}
            if not presented:return {"status":"legacy-unbound","host_identity":None}
            metadata[HOST_IDENTITY_METADATA_KEY]=presented
            session.execute(f"UPDATE agents SET metadata_json={ph} WHERE id={ph}",(json.dumps(metadata,sort_keys=True,separators=(",",":")),agent_id))
            return {"status":"bound","host_identity":presented}
        finally:session.close()


def _metric_token(value:Any)->str:
 text=re.sub(r"[^a-z0-9.]+",".",str(value or "").strip().lower().replace("_","."));return text.strip(".") or "unknown"
def _telemetry_from_heartbeat(body):
 direct=body.get("telemetry")
 if isinstance(direct,dict):return direct
 runtime=body.get("instance_runtime_metrics")
 if isinstance(runtime,dict) and isinstance(runtime.get("telemetry"),dict):return dict(runtime["telemetry"])
 return None
def _store_agent_metadata(agent_id,body,*,backend,permissions_reported=None):
 logs=body.get("agent_logs");safe_logs=[str(x).replace("\x00","")[:2000] for x in logs[-200:] if isinstance(x,str)] if isinstance(logs,list) else None;telemetry=_telemetry_from_heartbeat(body);instance_telemetry=body.get("instance_telemetry") if isinstance(body.get("instance_telemetry"),list) else None;console_state=body.get("instance_console_state") if isinstance(body.get("instance_console_state"),list) else None
 if safe_logs is None and telemetry is None and instance_telemetry is None and console_state is None and permissions_reported is None and METADATA_KEY not in body:return
 dialect=dialect_for_backend(backend);ph=dialect.placeholder
 with backend.transaction() as c:
  s=AlertSession(backend,c)
  try:
   row=s.execute(f"SELECT metadata_json FROM agents WHERE id={ph}",(agent_id,)).fetchone();raw=row["metadata_json"] if row else None
   if raw is None:metadata={}
   elif isinstance(raw,dict):metadata=dict(raw)
   elif isinstance(raw,(bytes,bytearray)):
    try:metadata=json.loads(raw.decode("utf-8"))
    except Exception:metadata={}
   else:
    try:metadata=json.loads(str(raw))
    except Exception:metadata={}
   if not isinstance(metadata,dict):metadata={}
   if permissions_reported is not None:
    metadata["permission_reporting_supported"]=permissions_reported
   if METADATA_KEY in body:record_probe(agent_id,metadata,body[METADATA_KEY])
   if safe_logs is not None:metadata["recent_logs"]=safe_logs
   if telemetry is not None:metadata["telemetry"]=telemetry
   if instance_telemetry is not None:metadata["instance_telemetry"]=[dict(x) for x in instance_telemetry[-500:] if isinstance(x,dict)]
   if console_state is not None:
    safe=[]
    for item in console_state[-200:]:
     if not isinstance(item,dict):continue
     value={k:item.get(k) for k in ("instance_id","supported","transport")};output=item.get("output")
     if isinstance(output,list):value["output"]=[str(line).replace("\x00","")[:2000] for line in output[-200:]]
     safe.append(value)
    metadata["instance_console_state"]=safe
   s.execute(f"UPDATE agents SET metadata_json={ph} WHERE id={ph}",(json.dumps(metadata,separators=(",",":")),agent_id))
  finally:s.close()
def _observability_from_heartbeat(agent_id,body):
 result=[];runtime=body.get("instance_runtime_metrics")
 if isinstance(runtime,dict):
  for item in runtime.get("observability_samples") or []:
   if isinstance(item,dict):value=dict(item);value.pop("agent_id",None);result.append(value)
  for name,value in (runtime.get("counters") or {}).items():
   if isinstance(value,(int,float)) and not isinstance(value,bool):result.append({"metric_name":"capivara.runtime.counter."+_metric_token(name),"metric_type":"counter","value":value,"unit":"1","scope_type":"agent"})
  for name,value in (runtime.get("queue_depth") or {}).items():
   if isinstance(value,(int,float)) and not isinstance(value,bool):result.append({"metric_name":"capivara.runtime.queue."+_metric_token(name),"metric_type":"gauge","value":value,"unit":"items","scope_type":"agent"})
  for name,stats in (runtime.get("durations_ms") or {}).items():
   if not isinstance(stats,dict):continue
   for field in ("count","total","max"):
    value=stats.get(field)
    if isinstance(value,(int,float)) and not isinstance(value,bool):result.append({"metric_name":f"capivara.runtime.duration.{_metric_token(name)}.{field}","metric_type":"counter" if field in {"count","total"} else "gauge","value":value,"unit":"1" if field=="count" else "milliseconds","scope_type":"agent"})
 telemetry=_telemetry_from_heartbeat(body)
 if isinstance(telemetry,dict):
  host=telemetry.get("host") if isinstance(telemetry.get("host"),dict) else {};memory=host.get("memory") if isinstance(host.get("memory"),dict) else {};disk=host.get("disk") if isinstance(host.get("disk"),dict) else {};network=host.get("network") if isinstance(host.get("network"),dict) else {};load=host.get("load_average") if isinstance(host.get("load_average"),dict) else {};process=telemetry.get("agent") if isinstance(telemetry.get("agent"),dict) else {}
  values={"capivara.host.cpu.usage_pct":(host.get("cpu_usage_pct"),"percent"),"capivara.host.memory.usage_pct":(memory.get("usage_pct"),"percent"),"capivara.host.memory.used_bytes":(memory.get("used_bytes"),"bytes"),"capivara.host.memory.total_bytes":(memory.get("total_bytes"),"bytes"),"capivara.host.disk.usage_pct":(disk.get("usage_pct"),"percent"),"capivara.host.disk.used_bytes":(disk.get("used_bytes"),"bytes"),"capivara.host.disk.total_bytes":(disk.get("total_bytes"),"bytes"),"capivara.agent.storage.free_bytes":(disk.get("free_bytes"),"bytes"),"capivara.host.disk.read_bytes_per_second":(disk.get("read_bytes_per_second"),"bytes_per_second"),"capivara.host.disk.write_bytes_per_second":(disk.get("write_bytes_per_second"),"bytes_per_second"),"capivara.host.disk.read_iops":(disk.get("read_iops"),"operations_per_second"),"capivara.host.disk.write_iops":(disk.get("write_iops"),"operations_per_second"),"capivara.host.load.1m":(load.get("1m"),"load"),"capivara.host.load.5m":(load.get("5m"),"load"),"capivara.host.load.15m":(load.get("15m"),"load"),"capivara.host.uptime_seconds":(host.get("uptime_seconds"),"seconds"),"capivara.host.network.rx_bytes":(network.get("rx_bytes"),"bytes"),"capivara.host.network.tx_bytes":(network.get("tx_bytes"),"bytes"),"capivara.host.network.rx_bytes_per_second":(network.get("rx_bytes_per_second"),"bytes_per_second"),"capivara.host.network.tx_bytes_per_second":(network.get("tx_bytes_per_second"),"bytes_per_second"),"capivara.host.temperature_c":(host.get("temperature_c"),"celsius"),"capivara.agent.cpu.usage_pct":(process.get("cpu_usage_pct"),"percent"),"capivara.agent.memory.rss_bytes":(process.get("memory_rss_bytes"),"bytes"),"capivara.agent.threads":(process.get("threads"),"threads"),"capivara.agent.pid":(process.get("pid"),"pid")}
  for name,(value,unit) in values.items():
   if isinstance(value,(int,float)) and not isinstance(value,bool):result.append({"metric_name":name,"metric_type":"gauge","value":value,"unit":unit,"scope_type":"agent"})
 samples=body.get("instance_telemetry")
 if isinstance(samples,list):
  players_online=0;players_capacity=0;instances_reporting=0;instances_running=0;storage_used=0;players_seen=False;capacity_seen=False;storage_seen=False
  for item in samples[:500]:
   if not isinstance(item,dict):continue
   instances_reporting+=1;health=str(item.get("health") or "").lower()
   if health=="healthy":instances_running+=1
   value=item.get("players_online")
   if isinstance(value,(int,float)) and not isinstance(value,bool):players_online+=max(0,value);players_seen=True
   value=item.get("players_max")
   if isinstance(value,(int,float)) and not isinstance(value,bool):players_capacity+=max(0,value);capacity_seen=True
   value=item.get("storage_used_bytes")
   if isinstance(value,(int,float)) and not isinstance(value,bool):storage_used+=max(0,value);storage_seen=True
  aggregates=[("capivara.agent.instances.total",instances_reporting,"instances"),("capivara.agent.instances.running",instances_running,"instances")]
  if players_seen:aggregates.append(("capivara.agent.players.online",players_online,"players"))
  if capacity_seen:aggregates.append(("capivara.agent.players.capacity",players_capacity,"players"))
  if storage_seen:aggregates.append(("capivara.agent.instances.storage_used_bytes",storage_used,"bytes"))
  for name,value,unit in aggregates:result.append({"metric_name":name,"metric_type":"gauge","value":value,"unit":unit,"scope_type":"agent"})
 health_map={"healthy":1.0,"transitioning":.5,"unknown":-1.0,"degraded":0.0}
 for item in body.get("instance_runtime_health") or []:
  if not isinstance(item,dict) or not item.get("instance_id"):continue
  health=str(item.get("health") or "unknown").lower();result.append({"metric_name":"instance.health","metric_type":"gauge","scope_type":"instance","instance_id":str(item["instance_id"]),"value":health_map.get(health,-1.0),"unit":"state","collected_at":item.get("generated_at"),"dimensions":{"health":health,"desired_state":str(item.get("desired_state") or "unknown"),"observed_state":str(item.get("observed_state") or "unknown")}})
 return result[:2000]
def _store_instance_telemetry(agent_id,body,*,backend):
 samples=body.get("instance_telemetry")
 if not isinstance(samples,list):return 0
 repo=InstanceWorkspaceRepository(backend);repo.initialize();accepted=0
 for sample in samples[:500]:
  if not isinstance(sample,dict):continue
  iid=str(sample.get("instance_id") or "").strip()
  if not iid:continue
  try:
   context=repo.instance_context(iid)
   if str(context.get("agent_id") or "")!=agent_id:continue
   repo.record_telemetry(iid,sample);accepted+=1
  except (KeyError,ValueError,PermissionError):continue
 return accepted
def _console_exchange(agent_id,body,*,backend,deliver_commands=True):
 repo=InstanceWorkspaceRepository(backend);repo.initialize();state=None;reported=body.get("console_result")
 if isinstance(reported,dict):state=repo.apply_console_result(agent_id,reported)
 cmd=repo.command_for_agent(agent_id) if deliver_commands else None
 if cmd is not None:repo.mark_console_delivered(str(cmd["command_id"]))
 return cmd,state
def _file_exchange(agent_id,body,*,backend,deliver_commands=True):
 repo=InstanceFileRepository(backend);repo.initialize();state=None;reported=body.get("file_result")
 if isinstance(reported,dict):state=repo.apply_result(agent_id,reported)
 # The allowlist selects one serialized queue for BOTH paths; even a legacy
 # Agent heartbeat or failed fast transport must not use a different selector.
 if deliver_commands and pilot_agent(agent_id):
  return repo.command_for_interactive_agent(agent_id,reads_only=False),state
 return (repo.command_for_agent(agent_id) if deliver_commands else None),state
def _resource_exchange(agent_id,body,*,backend,deliver_commands=True):
 repo=InstanceResourceRepository(backend);repo.initialize();state=None;reported=body.get("resource_result")
 if isinstance(reported,dict):state=repo.apply_result(agent_id,reported)
 return (repo.command_for_agent(agent_id) if deliver_commands else None),state
def _artifact_exchange(agent_id,body,*,backend,root=None,deliver_commands=True):
 repo=ArtifactTransferRepository(backend,Path(root or "."));repo.initialize();state=None;reported=body.get("artifact_result")
 if isinstance(reported,dict):state=repo.apply_agent_result(agent_id,reported)
 return (repo.command_for_agent(agent_id) if deliver_commands else None),state
def _native_restart_exchange(agent_id,body,*,backend,deliver_commands=True):
 repo=NativeRestartRepository(backend);repo.initialize();state=None
 reported=body.get("native_restart_result")
 if not isinstance(reported,dict):reported=body.get("dayz_native_restart_result")
 if isinstance(reported,dict):state=repo.apply_result(agent_id,reported)
 cmd=repo.command_for_agent(agent_id) if deliver_commands else None
 if cmd is not None:repo.mark_delivered(str(cmd["command_id"]))
 return cmd,state

def _dayz_operation_exchange(agent_id,body,*,backend,deliver_commands=True):
 repo=DayZManagementRepository(backend);repo.initialize();state=None;reported=body.get("dayz_operation_result")
 if isinstance(reported,dict):state=repo.apply_result(agent_id,reported)
 cmd=repo.command_for_agent(agent_id,capabilities=body.get("capabilities")) if deliver_commands else None
 if cmd is not None:
  delivered=repo.mark_delivered(str(cmd["operation_id"]))
  if cmd.get("action") in {"log_policy_show","log_policy_save","log_policy_audit_show"} and (not isinstance(delivered,dict) or delivered.get("status")!="delivered"):cmd=None
 return cmd,state

def _storage_pool_migration_exchange(agent_id,body,*,backend):
 repo=InstanceStoragePoolMigrationRepository(backend);repo.initialize();state=None;reported=body.get("storage_pool_migration_result")
 if isinstance(reported,dict):state=repo.apply_result(agent_id,reported)
 cmd=repo.command_for_agent(agent_id)
 if cmd is not None:repo.mark_delivered(str(cmd["migration_id"]))
 return cmd,state
def _yarax_admin_exchange(agent_id,body,*,backend,deliver_commands=True):
 repo=YaraXAdminOperationRepository(backend);repo.initialize();state=None;reported=body.get("yarax_admin_result")
 if isinstance(reported,dict):state=repo.apply_result(agent_id,reported)
 return (repo.command_for_agent(agent_id) if deliver_commands else None),state

def _uninstall_exchange(agent_id,body,*,backend):
 repo=AgentUninstallRepository(backend);repo.initialize();state=None;reported=body.get("uninstall_result")
 if isinstance(reported,dict):state=repo.apply_result(agent_id,reported)
 return repo.command_for_agent(agent_id),state
def record_agent_heartbeat(authenticated_agent_id,payload,*,backend,root=None):
 agent_id=str(authenticated_agent_id or "").strip()
 if not agent_id:raise PermissionError("authenticated Agent identity required")
 body=payload if isinstance(payload,dict) else {};claimed=str(body.get("agent_id") or agent_id).strip()
 if claimed!=agent_id:raise PermissionError("Agent identity mismatch")
 _validate_host_identity(agent_id,body,backend=backend)
 # A result-only flush is not a fresh probe announcement. Preserve the
 # previous timestamp (and its expiry) unless the Agent explicitly reports
 # a new value. A full heartbeat without a configured probe claim revokes it.
 metadata_body={METADATA_KEY:None,**body} if not body.get("result_flush") and agent_id in configured_probes() else body
 permission_report=normalize_permission_report(body.get("permission_integrity"))
 _store_agent_metadata(agent_id,metadata_body,backend=backend,
                       permissions_reported=None if body.get("result_flush") else permission_report is not None)
 if permission_report is not None:
  record_permission_report(backend,agent_id,body["permission_integrity"],command_id=body.get("permission_audit_id"))
 network=body.get("network") if isinstance(body.get("network"),dict) else {}
 observation=network.get("public_ipv4_observation") if isinstance(network.get("public_ipv4_observation"),dict) else {}
 if str(observation.get("status") or "")=="observed" and observation.get("public_ipv4"):
  AgentPublicNetworkRepository(backend).sync_observed_ipv4(agent_id,observation.get("public_ipv4"),source=observation.get("source"))
 # The authenticated Agent owns its geography. Controller geography is separate.
 sync_agent_reported_location(agent_id, network, backend=backend)
 repository=AgentRuntimeRepository(backend);repository.initialize();inventory_fields={"hostname":body.get("hostname"),"os_name":body.get("os") or body.get("os_name"),"architecture":body.get("architecture"),"capivara_version":body.get("capivara_version"),"address":body.get("address"),"fingerprint":body.get("fingerprint"),"capabilities":body.get("capabilities"),"cpu":body.get("cpu"),"ram_total_bytes":body.get("ram_total_bytes"),"storage":body.get("storage"),"network":body.get("network"),"heartbeat_interval_seconds":int(body.get("heartbeat_interval_seconds",30)),"degraded_after_seconds":int(body.get("degraded_after_seconds",60)),"offline_after_seconds":int(body.get("offline_after_seconds",120))}
 if any(inventory_fields[n] is not None for n in ("hostname","os_name","architecture","capivara_version","address","fingerprint","capabilities","cpu","ram_total_bytes","storage","network")):repository.upsert_inventory(agent_id=agent_id,**inventory_fields)
 reconciliation=body.get("instance_reconciliation")
 if isinstance(reconciliation,list):repo=AgentInstanceReconciliationRepository(backend);repo.initialize();repo.apply_inventory(agent_id,reconciliation)
 runtime_health=body.get("instance_runtime_health")
 if isinstance(runtime_health,list):health_repo=AgentInstanceRuntimeHealthRepository(backend);health_repo.initialize();health_repo.apply_inventory(agent_id,runtime_health)
 telemetry_count=_store_instance_telemetry(agent_id,body,backend=backend);event_result={"accepted_event_ids":[],"accepted":0,"created":0,"rejected":0};runtime_events=body.get("runtime_events")
 if isinstance(runtime_events,list):events=UniversalEventRepository(backend);events.initialize();event_result=events.ingest_agent_events(agent_id,runtime_events)
 from minecraft_serverpack_observation_events import record_authenticated_serverpack_observations
 remote_serverpack_observations=record_authenticated_serverpack_observations(
  backend,agent_id=agent_id,payload=body.get("minecraft_serverpack_observations"))
 metrics=ObservabilityRepository(backend);metrics.initialize();metric_result=metrics.ingest_agent_samples(agent_id,_observability_from_heartbeat(agent_id,body));configurations=ConfigurationRepository(backend);configurations.initialize();configuration_state=body.get("configuration_state")
 if isinstance(configuration_state,list):configurations.record_agent_state(agent_id,configuration_state)
 desired_configuration=configurations.desired_for_agent(agent_id);contents=ContentRepository(backend);contents.initialize();reported_content=body.get("content_state")
 if isinstance(reported_content,list):contents.record_agent_state(agent_id,reported_content)
 desired_content=contents.desired_for_agent(agent_id)
 from minecraft_serverpack_observation_requests import requests_for_agent
 serverpack_observation_requests=requests_for_agent(backend,agent_id=agent_id)
 updates=ServerUpdateRepository(backend);updates.initialize();reported_updates=body.get("content_update_inventory");update_inventory_result={"accepted":0,"rejected":0}
 if isinstance(reported_updates,dict):update_inventory_result=updates.record_content_update_inventory(agent_id,reported_updates)
 backups=BackupRepository(backend);backups.initialize();reported_backups=body.get("backup_state")
 if isinstance(reported_backups,list):backups.record_agent_state(agent_id,reported_backups)
 checkpoint_version=body.get("backup_checkpoint_retention_version")
 checkpoint_support={"checkpoint_retention_supported":True} if type(checkpoint_version) is int and checkpoint_version==1 else {}
 backup_commands=backups.commands_for_agent(agent_id,root=root,**checkpoint_support);automations=AutomationRepository(backend);automations.initialize();reported_broadcasts=body.get("broadcast_state")
 if isinstance(reported_broadcasts,list):automations.record_broadcast_state(agent_id,reported_broadcasts)
 broadcast_commands=automations.desired_for_agent(agent_id)
 for command in broadcast_commands:command["agent_id"]=agent_id
 deliver_commands=not bool(body.get("result_flush"));yarax_admin_command,yarax_admin_state=_yarax_admin_exchange(agent_id,body,backend=backend,deliver_commands=deliver_commands);console_command,console_state=_console_exchange(agent_id,body,backend=backend,deliver_commands=deliver_commands);file_command,file_state=_file_exchange(agent_id,body,backend=backend,deliver_commands=deliver_commands);resource_command,resource_state=_resource_exchange(agent_id,body,backend=backend,deliver_commands=deliver_commands);artifact_command,artifact_state=_artifact_exchange(agent_id,body,backend=backend,root=root,deliver_commands=deliver_commands);native_restart_command,native_restart_state=_native_restart_exchange(agent_id,body,backend=backend,deliver_commands=deliver_commands);dayz_operation_command,dayz_operation_state=_dayz_operation_exchange(agent_id,body,backend=backend,deliver_commands=deliver_commands);storage_pool_migration_command,storage_pool_migration_state=_storage_pool_migration_exchange(agent_id,body,backend=backend);uninstall_command,uninstall_state=_uninstall_exchange(agent_id,body,backend=backend);last_seen=repository.heartbeat(agent_id)
 controller_location=controller_location_for_agent(agent_id,backend=backend)
 return {"permission_audit":pending_permission_audit(backend,agent_id) if deliver_commands and permission_report else None,"controller_location":controller_location,"agent_id":agent_id,"health_status":"online","last_seen":last_seen,"accepted_event_ids":event_result["accepted_event_ids"],"events_accepted":event_result["accepted"],"events_created":event_result["created"],"events_rejected":event_result["rejected"],"serverpack_observation_requests":serverpack_observation_requests,"serverpack_observations_accepted":remote_serverpack_observations["accepted"],"serverpack_observations_created":remote_serverpack_observations["created"],"metrics_accepted":metric_result["accepted"],"metrics_created":metric_result["created"],"metrics_rejected":metric_result["rejected"],"instance_telemetry_accepted":telemetry_count,"configuration_commands":desired_configuration,"configuration_count":len(desired_configuration),"content_commands":desired_content,"content_count":len(desired_content),"content_updates_accepted":update_inventory_result["accepted"],"content_updates_rejected":update_inventory_result["rejected"],"backup_commands":backup_commands,"backup_count":len(backup_commands),"broadcast_commands":broadcast_commands,"broadcast_count":len(broadcast_commands),"console_command":console_command,"console_state":console_state,"file_command":file_command,"file_state":file_state,**({"file_interactive_version":1} if type(body.get("file_interactive_version")) is int and body["file_interactive_version"]==1 and remote_pilot_agent(agent_id) else {}),"resource_command":resource_command,"resource_state":resource_state,"artifact_command":artifact_command,"artifact_state":artifact_state,"native_restart_command":native_restart_command,"native_restart_state":native_restart_state,"dayz_native_restart_command":native_restart_command if isinstance(native_restart_command,dict) and str(native_restart_command.get("game_id") or "").lower()=="dayz" else None,"dayz_native_restart_state":native_restart_state if isinstance(native_restart_state,dict) and str(native_restart_state.get("game_id") or "").lower()=="dayz" else None,"dayz_operation_command":dayz_operation_command,"dayz_operation_state":dayz_operation_state,"storage_pool_migration_command":storage_pool_migration_command,"storage_pool_migration_state":storage_pool_migration_state,"uninstall_command":uninstall_command,"uninstall_state":uninstall_state,"yarax_admin_command":yarax_admin_command,"yarax_admin_state":yarax_admin_state}
