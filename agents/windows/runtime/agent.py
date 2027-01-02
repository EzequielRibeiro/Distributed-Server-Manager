#!/usr/bin/env python3
"""Capivara Windows Agent using the same distributed Controller contract as Linux."""
from __future__ import annotations
import json,os,platform,shutil,socket,sys,time,urllib.error,urllib.request
from pathlib import Path
from typing import Any
RUNTIME_DIR=Path(__file__).resolve().parent
if str(RUNTIME_DIR) not in sys.path:sys.path.insert(0,str(RUNTIME_DIR))
from artifact_transfer_client import clear_result as clear_artifact_result
from artifact_transfer_client import handle_command as handle_artifact_command,read_result as read_artifact_result
from backup_client import apply_backup_commands,backup_state
from broadcast_client import apply_broadcast_commands,broadcast_state
# Shared modules are under agents/common in source and agent/common in packages.
for common_dir in (RUNTIME_DIR.parent / "common", RUNTIME_DIR.parent.parent / "common"):
    if common_dir.is_dir() and str(common_dir) not in sys.path:
        sys.path.append(str(common_dir))
from client_latency_probe import start_probe
from instance_file_interactive_scheduler import FileInteractiveScheduler

from capabilities import detect_capabilities
from configuration_client import apply_configuration_commands,configuration_state
from console_client import clear_result as clear_console_result
from console_client import console_state,handle_command as handle_console_command,read_result as read_console_result
from console_stream_client import start_console_stream
from content_client import apply_content_commands,content_state
from content_update_inventory import inventory as content_update_inventory,start_background as start_content_update_inventory
from dayz_operation_client import clear_result as clear_dayz_operation_result, handle_command as handle_dayz_operation_command, read_result as read_dayz_operation_result
from doctor_client import clear_result as clear_doctor_result,handle_command as handle_doctor_command,read_result as read_doctor_result
from native_restart_client import clear_result as clear_native_restart_result,handle_command as handle_native_restart_command,read_result as read_native_restart_result
from game_data_client import clear_game_data_result,read_game_data_result,stage_game_data_command
from game_data_state import summary as game_data_summary
from instance_files_client import clear_result as clear_file_result
from instance_files_client import handle_command as handle_file_command,read_result as read_file_result
from instance_runtime import clear_result as clear_instance_result
from instance_runtime import handle_command as handle_instance_command
from instance_runtime import inventory as instance_inventory
from instance_runtime import read_result as read_instance_result
from instance_telemetry import collect_instance_telemetry
from network_inventory import collect_network_inventory
from provisioning_client import clear_provisioning_result,read_provisioning_result,stage_provisioning_command
from resource_profile_client import apply as apply_resource_profile
from resource_profile_client import clear_result as clear_resource_result,read_result as read_resource_result
from runtime_events import acknowledge_runtime_events,read_runtime_events
from runtime_health import health_inventory
from runtime_metrics import snapshot as runtime_metrics_snapshot
from runtime_operations import recover_interrupted_operations
from runtime_reconciler import reconcile_all,reconciliation_inventory
from storage_pool_migration_client import clear_storage_pool_migration_result,read_storage_pool_migration_result,stage_storage_pool_migration
from update_client import clear_update_result,read_update_result,stage_update_request
from yarax_admin_client import clear_result as clear_yarax_admin_result,handle_command as handle_yarax_admin_command,read_result as read_yarax_admin_result
PROGRAM_DATA=Path(os.environ.get("PROGRAMDATA",r"C:\ProgramData"));STATE_DIR=Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR",PROGRAM_DATA/"CapivaraAgent"/"state"));CONFIG_PATH=Path(os.environ.get("CAPIVARA_AGENT_CONFIG",PROGRAM_DATA/"CapivaraAgent"/"agent.json"));GUI_SNAPSHOT_PATH=STATE_DIR/"gui"/"snapshot.json";DEFAULT_HEARTBEAT_SECONDS=30;DEFAULT_RECONCILE_SECONDS=15
def _load_config()->dict[str,Any]:return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
def _write_config(config):
 CONFIG_PATH.parent.mkdir(parents=True,exist_ok=True);temp=CONFIG_PATH.with_suffix(".tmp");temp.write_text(json.dumps(config,indent=2,sort_keys=True)+"\n",encoding="utf-8");temp.replace(CONFIG_PATH)
def _atomic_json(path:Path,payload:dict[str,Any]):
 path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_name(f".{path.name}.{os.getpid()}.tmp");temp.write_text(json.dumps(payload,indent=2,sort_keys=True,default=str)+"\n",encoding="utf-8");os.replace(temp,path)
def _publish_gui_snapshot(config:dict[str,Any],inventory:dict[str,Any],controller_result:dict[str,Any]|None=None):
 health=inventory.get("instance_runtime_health") if isinstance(inventory.get("instance_runtime_health"),list) else [];task_health=str((controller_result or {}).get("health_status") or "unknown").lower();bad=any(str(item.get("status") or item.get("health") or "").lower() in {"critical","failed","unhealthy"} for item in health if isinstance(item,dict));overall="healthy" if task_health not in {"critical","failed","offline"} and not bad else "degraded"
 metrics=inventory.get("instance_runtime_metrics") if isinstance(inventory.get("instance_runtime_metrics"),dict) else {}
 payload={"schema_version":1,"kind":"CapivaraWindowsAgentGuiSnapshot","generated_at":time.time(),"overall_health":overall,"agent":{"agent_id":config.get("agent_id"),"node_id":config.get("node_id"),"hostname":inventory.get("hostname"),"controller_url":config.get("controller_url"),"version":inventory.get("capivara_version"),"controller_health":task_health},"task":{"state":"running","task_name":os.environ.get("CAPIVARA_AGENT_TASK_NAME","CapivaraAgent")},"capabilities":inventory.get("capabilities"),"network":inventory.get("network"),"instances":inventory.get("instances",[]),"instance_health":health,"reconciliation":inventory.get("instance_reconciliation",[]),"metrics":metrics,"storage_pools":metrics.get("storage_pools",[]),"configuration_state":inventory.get("configuration_state",[]),"content_state":inventory.get("content_state",[]),"content_update_inventory":inventory.get("content_update_inventory",{}),"backup_state":inventory.get("backup_state",[]),"broadcast_state":inventory.get("broadcast_state",[]),"game_data":inventory.get("game_data",{})}
 try:_atomic_json(GUI_SNAPSHOT_PATH,payload)
 except OSError:pass
def _post(url,payload,headers=None):
 body=json.dumps(payload,separators=(",",":")).encode("utf-8");request_headers={"Content-Type":"application/json","Accept":"application/json"};request_headers.update(headers or {});request=urllib.request.Request(url,data=body,headers=request_headers,method="POST")
 try:
  with urllib.request.urlopen(request,timeout=20) as response:return json.loads(response.read().decode("utf-8"))
 except urllib.error.HTTPError as exc:detail=exc.read().decode("utf-8",errors="replace");raise RuntimeError(f"Controller rejected request ({exc.code}): {detail}") from exc
 except urllib.error.URLError as exc:raise RuntimeError(f"Controller unavailable: {exc.reason}") from exc
def _memory_total_bytes():
 try:
  import ctypes
  class MEMORYSTATUSEX(ctypes.Structure):_fields_=[("dwLength",ctypes.c_ulong),("dwMemoryLoad",ctypes.c_ulong),("ullTotalPhys",ctypes.c_ulonglong),("ullAvailPhys",ctypes.c_ulonglong),("ullTotalPageFile",ctypes.c_ulonglong),("ullAvailPageFile",ctypes.c_ulonglong),("ullTotalVirtual",ctypes.c_ulonglong),("ullAvailVirtual",ctypes.c_ulonglong),("ullAvailExtendedVirtual",ctypes.c_ulonglong)]
  state=MEMORYSTATUSEX();state.dwLength=ctypes.sizeof(MEMORYSTATUSEX)
  if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(state)):return int(state.ullTotalPhys)
 except Exception:pass
 return None
def _queue_depth():
 def count(path:Path,pattern:str)->int:
  try:return sum(1 for _ in path.glob(pattern))
  except OSError:return 0
 return {"instance_results":count(STATE_DIR/"instance-results","*.json"),"console_results":count(STATE_DIR/"console-results","*.json"),"file_results":count(STATE_DIR/"file-results","*.json"),"resource_results":count(STATE_DIR/"resource-results","*.json"),"artifact_results":count(STATE_DIR/"artifact-results","*.json"),"provisioning":count(STATE_DIR/"instance-provisioning","*.request.json"),"storage_pool_migrations":count(STATE_DIR/"storage-pool-migrations","*.request.json"),"game_data":count(STATE_DIR/"game-data-jobs","*.json"),"backup_results":count(STATE_DIR/"backup-results","*.json"),"broadcast_state":count(STATE_DIR/"broadcast-state","*.json"),"runtime_events":len(read_runtime_events(STATE_DIR,limit=1000))}
def _inventory(config):
 root=Path(os.environ.get("SystemDrive","C:")+"\\");disk=shutil.disk_usage(root);version_path=Path(__file__).resolve().parents[1]/"VERSION"
 try:version=version_path.read_text(encoding="utf-8").strip()
 except OSError:version=str(config.get("capivara_version","unknown"))
 payload={"agent_id":config["agent_id"],"hostname":socket.gethostname(),"os":"windows","architecture":platform.machine(),"capivara_version":version,"address":config.get("advertise_address"),"fingerprint":config["fingerprint"],"capabilities":detect_capabilities(),"cpu":{"logical_cores":os.cpu_count(),"machine":platform.machine()},"ram_total_bytes":_memory_total_bytes(),"storage":{"root_total_bytes":disk.total,"root_free_bytes":disk.free},"network":collect_network_inventory(),"instances":instance_inventory(config),"instance_reconciliation":reconciliation_inventory(config),"instance_runtime_health":health_inventory(config),"instance_telemetry":collect_instance_telemetry(config),"instance_console_state":console_state(config),"instance_runtime_metrics":runtime_metrics_snapshot(queue_depth=_queue_depth()),"runtime_events":read_runtime_events(STATE_DIR,limit=int(config.get("event_batch_size",200))),"configuration_state":configuration_state(),"content_state":content_state(),"content_update_inventory":content_update_inventory(),"backup_state":backup_state(),"broadcast_state":broadcast_state(),"game_data":game_data_summary(),"heartbeat_interval_seconds":int(config.get("heartbeat_interval_seconds",DEFAULT_HEARTBEAT_SECONDS)),"degraded_after_seconds":int(config.get("degraded_after_seconds",60)),"offline_after_seconds":int(config.get("offline_after_seconds",120))}
 for key,reader in (("update_result",read_update_result),("provisioning_result",read_provisioning_result),("storage_pool_migration_result",read_storage_pool_migration_result),("game_data_result",read_game_data_result),("instance_result",read_instance_result),("native_restart_result",read_native_restart_result),("dayz_operation_result",read_dayz_operation_result),("console_result",read_console_result),("file_result",read_file_result),("resource_result",read_resource_result),("artifact_result",read_artifact_result),("doctor_result",read_doctor_result),("yarax_admin_result",read_yarax_admin_result)):
  value=reader()
  if value:payload[key]=value
 if client_latency_probe is not None:
     payload["client_latency_probe_v1"] = client_latency_probe.url
 if config.get("interactive_file_exchange") is True:payload["file_interactive_version"]=1
 return payload
def enroll(config):
 token=str(config.get("pairing_token","")).strip()
 if not token:raise RuntimeError("Agent has no permanent credential and no pairing token")
 base=str(config["controller_url"]).rstrip("/");result=_post(base+"/api/agent/enroll",{"pairing_token":token,"agent_id":config["agent_id"],"node_id":config["node_id"],"name":config.get("name") or socket.gethostname(),"fingerprint":config["fingerprint"],"hostname":socket.gethostname(),"os":"windows","architecture":platform.machine(),"capivara_version":config.get("capivara_version"),"address":config.get("advertise_address")});config.update({"controller_id":result["controller_id"],"credential_id":result["credential_id"],"credential_secret":result["credential_secret"],"credential_type":result.get("credential_type","opaque-v1")});config.pop("pairing_token",None);_write_config(config);return config
def heartbeat(config):
 base=str(config["controller_url"]).rstrip("/");inventory=_inventory(config);result=_post(base+"/api/agent/heartbeat",inventory,headers={"X-Capivara-Agent-Credential":str(config["credential_id"]),"X-Capivara-Agent-Secret":str(config["credential_secret"]),"X-Capivara-Agent-Fingerprint":str(config["fingerprint"])});_publish_gui_snapshot(config,inventory,result)
 ids=result.get("accepted_event_ids")
 if isinstance(ids,list):acknowledge_runtime_events(STATE_DIR,ids)
 commands=result.get("configuration_commands")
 if isinstance(commands,list):
  apply_configuration_commands([x for x in commands if isinstance(x,dict)])
  try:config.clear();config.update(_load_config())
  except Exception:pass
 for key,handler in (("content_commands",lambda values:apply_content_commands(config,values)),("backup_commands",lambda values:apply_backup_commands(config,values)),("broadcast_commands",lambda values:apply_broadcast_commands(config,values))):
  commands=result.get(key)
  if isinstance(commands,list):handler([x for x in commands if isinstance(x,dict)])
 yarax_command=result.get("yarax_admin_command")
 if isinstance(yarax_command,dict):report=handle_yarax_admin_command(yarax_command);print(f"yarax operation={report.get('operation_id')} action={report.get('action')} status={report.get('status')}",flush=True)
 yarax_state=result.get("yarax_admin_state") if isinstance(result.get("yarax_admin_state"),dict) else {}
 if str(yarax_state.get("status") or "").lower() in {"completed","failed"} and yarax_state.get("operation_id"):clear_yarax_admin_result(str(yarax_state["operation_id"]))
 doctor_command=result.get("doctor_command")
 if isinstance(doctor_command,dict):report=handle_doctor_command(config,doctor_command);print(f"doctor request={report.get('request_id')} status={report.get('status')}",flush=True)
 doctor_state=result.get("doctor_state") if isinstance(result.get("doctor_state"),dict) else {}
 if str(doctor_state.get("status") or "").lower() in {"completed","failed"} and doctor_state.get("request_id"):clear_doctor_result(str(doctor_state["request_id"]))
 if result.get("update") and stage_update_request(dict(result["update"])):print(f"update staged version={result['update'].get('desired_version')}",flush=True);raise SystemExit(0)
 if result.get("update_state",{}).get("update_status")=="completed":clear_update_result()
 provisioning_command=result.get("provisioning_command")
 if isinstance(provisioning_command,dict):stage_provisioning_command(provisioning_command,config_path=CONFIG_PATH)
 provisioning_state=result.get("provisioning_state") if isinstance(result.get("provisioning_state"),dict) else {}
 if str(provisioning_state.get("status") or "").lower() in {"completed","failed"} and provisioning_state.get("provisioning_id"):clear_provisioning_result(str(provisioning_state["provisioning_id"]))
 migration_command=result.get("storage_pool_migration_command")
 if isinstance(migration_command,dict):stage_storage_pool_migration(migration_command,config_path=CONFIG_PATH)
 migration_state=result.get("storage_pool_migration_state") if isinstance(result.get("storage_pool_migration_state"),dict) else {}
 if str(migration_state.get("status") or "").lower() in {"completed","failed"}:
  mid=migration_state.get("migration_id") or migration_state.get("cleanup_id")
  if mid:clear_storage_pool_migration_result(str(mid))
 game_command=result.get("game_data_command")
 if isinstance(game_command,dict):stage_game_data_command(game_command)
 game_state=result.get("game_data_state") if isinstance(result.get("game_data_state"),dict) else {}
 if str(game_state.get("status") or "").lower() in {"completed","failed"} and game_state.get("job_id"):clear_game_data_result(str(game_state["job_id"]))
 contracts=(("dayz_operation_command","dayz_operation_state",handle_dayz_operation_command,clear_dayz_operation_result,"operation_id","dayz-operation"),("native_restart_command","native_restart_state",handle_native_restart_command,clear_native_restart_result,"command_id","native-restart"),("instance_command","instance_state",handle_instance_command,clear_instance_result,"command_id","instance"),("console_command","console_state",handle_console_command,clear_console_result,"command_id","console"),("file_command","file_state",handle_file_command,clear_file_result,"command_id","file"),("resource_command","resource_state",apply_resource_profile,clear_resource_result,"command_id","resource"),("artifact_command","artifact_state",handle_artifact_command,clear_artifact_result,"transfer_id","artifact"))
 for command_key,state_key,handler,clear,id_key,label in contracts:
  command=result.get(command_key)
  if command_key=="native_restart_command" and not isinstance(command,dict):command=result.get("dayz_native_restart_command")
  if isinstance(command,dict):report=handler(config,command);print(f"{label} command instance={report.get('instance_id')} status={report.get('status')}",flush=True)
  state=result.get(state_key) if isinstance(result.get(state_key),dict) else {}
  if state_key=="native_restart_state" and not state:state=result.get("dayz_native_restart_state") if isinstance(result.get("dayz_native_restart_state"),dict) else {}
  if str(state.get("status") or "").lower() in {"completed","failed"} and state.get(id_key):clear(str(state[id_key]))
 return result
client_latency_probe = None


def run_forever():
 global client_latency_probe
 config=_load_config()
 if not config.get("credential_id") or not config.get("credential_secret"):config=enroll(config)
 client_latency_probe = start_probe(config.get("client_latency_probe"))
 recover_interrupted_operations(config);start_console_stream(config);start_content_update_inventory(config,logger=lambda message:print(message,file=sys.stderr,flush=True));heartbeat_interval=max(10,int(config.get("heartbeat_interval_seconds",DEFAULT_HEARTBEAT_SECONDS)));reconcile_interval=max(5,int(config.get("reconcile_interval_seconds",DEFAULT_RECONCILE_SECONDS)));next_hb=next_rec=0.0
 file_scheduler=FileInteractiveScheduler()
 while True:
  now=time.monotonic()
  if now>=next_rec:
   try:reconcile_all(config)
   except Exception as exc:print(f"reconcile loop failed: {exc}",file=sys.stderr,flush=True)
   next_rec=now+reconcile_interval
  if now>=next_hb:
   try:
    result=heartbeat(config);print(f"heartbeat ok agent={result.get('agent_id')} health={result.get('health_status')} status={result.get('status')}",flush=True)
    file_scheduler.configure(config,result.get("file_interactive_version"))
   except SystemExit:raise
   except Exception as exc:
    file_scheduler.configure(None,None)
    try:_publish_gui_snapshot(config,_inventory(config),{"health_status":"offline"})
    except Exception:pass
    print(f"heartbeat failed: {exc}",file=sys.stderr,flush=True)
   next_hb=now+heartbeat_interval
  try:file_scheduler.process_ready(config=config,handle_command=handle_file_command,read_result=read_file_result,clear_result=clear_file_result)
  except Exception as exc:print("interactive file exchange failed: "+type(exc).__name__,file=sys.stderr,flush=True)
  file_scheduler.wait(min(max(.25,min(next_rec,next_hb)-time.monotonic()),1.0))
if __name__=="__main__":run_forever()
