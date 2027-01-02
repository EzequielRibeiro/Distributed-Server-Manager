#!/usr/bin/env python3
"""Capivara Linux Agent runtime: enroll once, then heartbeat permanently."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

RUNTIME_DIR = Path(__file__).resolve().parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))
COMPAT_COMMON_DIR = RUNTIME_DIR / "compat_common"
if COMPAT_COMMON_DIR.is_dir() and str(COMPAT_COMMON_DIR) not in sys.path:
    sys.path.append(str(COMPAT_COMMON_DIR))

from artifact_transfer_client import clear_result as clear_artifact_result, handle_command as handle_artifact_command, read_result as read_artifact_result
import backup_client as _backup_runtime
from backup_client import apply_backup_commands, backup_state
from broadcast_client import apply_broadcast_commands, broadcast_state
# Shared modules are under agents/common in source and agent/common in packages.
for common_dir in (RUNTIME_DIR.parent / "common", RUNTIME_DIR.parent.parent / "common"):
    if common_dir.is_dir() and str(common_dir) not in sys.path:
        sys.path.append(str(common_dir))
from client_latency_probe import start_probe
from instance_file_interactive_scheduler import FileInteractiveScheduler

from capabilities import detect_capabilities
from configuration_client import apply_configuration_commands, configuration_state
from console_client import clear_result as clear_console_result
from console_client import console_state, handle_command as handle_console_command, read_result as read_console_result
from console_stream_client import start_console_stream
from content_client import apply_content_commands, content_state
from content_cache_inventory import snapshot as content_cache_inventory
from content_update_inventory import inventory as content_update_inventory, start_background as start_content_update_inventory
from dayz_operation_client import clear_result as clear_dayz_operation_result, handle_command as handle_dayz_operation_command, read_result as read_dayz_operation_result
from doctor_client import clear_result as clear_doctor_result, handle_command as handle_doctor_command, read_result as read_doctor_result
from native_restart_client import clear_result as clear_native_restart_result, handle_command as handle_native_restart_command, read_result as read_native_restart_result
from game_data_client import clear_game_data_result, read_game_data_result, stage_game_data_command
from instance_files_client import clear_result as clear_file_result
from instance_files_client import handle_command as handle_file_command, read_result as read_file_result
from instance_runtime import _owned
from instance_runtime import clear_result as clear_instance_result
from instance_runtime import handle_command as handle_instance_command
from instance_runtime import inventory as instance_inventory
from instance_runtime import read_result as read_instance_result
from instance_runtime import get_instance as get_registered_instance
from instance_telemetry import collect_instance_telemetry
from network_inventory import collect_network_inventory
from public_ip import observe_public_ipv4
from host_geolocation import observe_host_geolocation
from provisioning_client import clear_provisioning_result, read_provisioning_result, stage_provisioning_command
from resource_profile_client import apply as apply_resource_profile
from resource_profile_client import clear_result as clear_resource_result, read_result as read_resource_result
from permission_policy import execute_permission_command, periodic_permission_report
from runtime_events import acknowledge_runtime_events, read_runtime_events
from runtime_health import health_inventory
from runtime_metrics import increment, snapshot as runtime_metrics_snapshot
from runtime_operations import recover_interrupted_operations, read_operation, read_recovered_migration
from minecraft_serverpack_finalization_scheduler import scan_pending_finalizations
from minecraft_serverpack_finalization_supervisor import FinalizationWorkerSupervisor
from runtime_lock import instance_lock
from minecraft_recovery_heartbeat_collector import collect_recovery_observations
from minecraft_serverpack_recovery_probe_collector import latest_serverpack_recovery_probe
from minecraft_serverpack_report_outbox import (
    read_serverpack_report_delivery, acknowledge_serverpack_report_delivery,
)
from minecraft_current_neoforge_collector import collect_current_neoforge_attestations
from game_uptime_agent_wire import build_probe as build_no_drain_probe, verify_offer as verify_no_drain_offer
from game_uptime_maintenance_hold import observe as observe_no_drain_hold
from game_uptime_agent_fence_evidence import build_fence_evidence, verify_fence_receipt
from game_uptime_finalization_flock import tracked_agent_operation
from minecraft_serverpack_remote_observer import observe_remote_requests
from runtime_reconciler import reconcile_all, reconciliation_inventory
from storage_pool_migration_client import clear_storage_pool_migration_result, read_storage_pool_migration_result, stage_storage_pool_migration
from uninstall_client import clear_result as clear_uninstall_result, handle_command as handle_uninstall_command, read_result as read_uninstall_result
from update_client import clear_update_result, read_update_result, stage_update_request
from yarax_admin_client import clear_result as clear_yarax_admin_result, handle_command as handle_yarax_admin_command, read_result as read_yarax_admin_result

CONFIG_PATH = Path(os.environ.get("CAPIVARA_AGENT_CONFIG", "/etc/capivara-agent/agent.json"))
DEFAULT_HEARTBEAT_SECONDS = 30
DEFAULT_RECONCILE_SECONDS = 15
STATE_DIR = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent"))
HOST_IDENTITY_PATH = Path(os.environ.get("CAPIVARA_AGENT_HOST_IDENTITY", str(STATE_DIR / "host-identity")))
_SERVERPACK_OBSERVATION_PENDING: dict[str,object] | None = None
_SERVERPACK_LAST_SCANNED = 0.0
AGENT_LOG = STATE_DIR / "agent-runtime.log"


def _log(message, error=False):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {'ERROR' if error else 'INFO'} {message}"
    print(message, file=sys.stderr if error else sys.stdout, flush=True)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if AGENT_LOG.exists() and AGENT_LOG.stat().st_size > 262144:
            AGENT_LOG.replace(AGENT_LOG.with_suffix(".log.1"))
        with AGENT_LOG.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def _recent_logs(limit=200):
    try:return AGENT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:return []


def _load_config():return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

def _write_config(config):
    temp=CONFIG_PATH.with_suffix(".tmp");temp.write_text(json.dumps(config,indent=2,sort_keys=True)+"\n",encoding="utf-8");os.chmod(temp,0o600);temp.replace(CONFIG_PATH);os.chmod(CONFIG_PATH,0o600)


def _post(url,payload,headers=None):
    body=json.dumps(payload,separators=(",",":")).encode();request_headers={"Content-Type":"application/json","Accept":"application/json"};request_headers.update(headers or {});request=urllib.request.Request(url,data=body,headers=request_headers,method="POST")
    try:
        with urllib.request.urlopen(request,timeout=20) as response:return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        detail=exc.read().decode("utf-8",errors="replace");raise RuntimeError(f"Controller rejected request ({exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:raise RuntimeError(f"Controller unavailable: {exc.reason}") from exc


def _read_text(path):
    try:return Path(path).read_text(encoding="utf-8").strip().lower()
    except OSError:return ""


def _host_identity():
    """Return the canonical, non-secret identity for the physical/virtual host."""
    canonical=_read_text(HOST_IDENTITY_PATH)
    if canonical:return canonical
    machine_id=_read_text("/etc/machine-id");product_uuid=_read_text("/sys/class/dmi/id/product_uuid");macs=[]
    try:interfaces=Path("/sys/class/net").iterdir()
    except OSError:interfaces=()
    for interface in interfaces:
        if interface.name=="lo":continue
        value=_read_text(interface/"address")
        if value and value!="00:00:00:00:00:00":macs.append(value)
    hardware_identity=product_uuid or "|".join(sorted(set(macs)));material="\n".join(["capivara-host-v1",machine_id,hardware_identity]).encode("utf-8")
    return "sha256:"+hashlib.sha256(material).hexdigest()


def _memory_total_bytes():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):return int(line.split()[1])*1024
    except (OSError,ValueError,IndexError):pass
    return None


def _queue_depth():
    def count(path):
        try:return sum(1 for _ in Path(path).parent.glob(Path(path).name))
        except OSError:return 0
    state=STATE_DIR
    return {"instance_results":count(state/"instance-results"/"*.json"),"console_results":count(state/"console-results"/"*.json"),"file_results":count(state/"file-results"/"*.json"),"resource_results":count(state/"resource-results"/"*.json"),"artifact_results":count(state/"artifact-results"/"*.json"),"provisioning":count(state/"instance-provisioning"/"*.request.json"),"storage_pool_migrations":count(state/"storage-pool-migrations"/"*.request.json"),"game_data":count(state/"game-data-jobs"/"*.json"),"backup_results":count(state/"backup-results"/"*.json"),"broadcast_state":count(state/"broadcast-state"/"*.json"),"runtime_events":len(read_runtime_events(state,limit=1000))}


def _inventory(config):
    disk=shutil.disk_usage("/");version_path=Path(__file__).resolve().parents[1]/"VERSION"
    try:installed_version=version_path.read_text().strip()
    except OSError:installed_version=str(config.get("capivara_version","unknown"))
    network=collect_network_inventory()
    public_ipv4_observation=observe_public_ipv4()
    network["public_ipv4_observation"]=public_ipv4_observation
    network["geo_location_observation"]=observe_host_geolocation(public_ipv4_observation)
    checkpoint_version=getattr(_backup_runtime,"CHECKPOINT_RETENTION_VERSION",0)
    checkpoint_version=checkpoint_version if type(checkpoint_version) is int else 0
    boot_observations=[]
    payload={"agent_id":config["agent_id"],"hostname":socket.gethostname(),"os":platform.system().lower(),"architecture":platform.machine(),"capivara_version":installed_version,"address":config.get("advertise_address"),"fingerprint":config["fingerprint"],"host_identity":_host_identity(),"capabilities":detect_capabilities(),"cpu":{"logical_cores":os.cpu_count(),"machine":platform.machine()},"ram_total_bytes":_memory_total_bytes(),"storage":{"root_total_bytes":disk.total,"root_free_bytes":disk.free},"network":network,"instances":instance_inventory(config,boot_observations=boot_observations),"instance_reconciliation":reconciliation_inventory(config),"instance_runtime_health":health_inventory(config),"instance_telemetry":collect_instance_telemetry(config),"instance_console_state":console_state(config),"instance_runtime_metrics":runtime_metrics_snapshot(queue_depth=_queue_depth()),"runtime_events":read_runtime_events(STATE_DIR,limit=int(config.get("event_batch_size",200))),"configuration_state":configuration_state(),"content_state":content_state(),"content_cache_inventory":content_cache_inventory(),"content_update_inventory":content_update_inventory(),"backup_state":backup_state(),"backup_checkpoint_retention_version":checkpoint_version,"broadcast_state":broadcast_state(),"heartbeat_interval_seconds":int(config.get("heartbeat_interval_seconds",DEFAULT_HEARTBEAT_SECONDS)),"degraded_after_seconds":int(config.get("degraded_after_seconds",60)),"offline_after_seconds":int(config.get("offline_after_seconds",120))}
    if boot_observations:
        payload["dayz_interval_boot_observations"]=boot_observations
    payload["permission_integrity"] = periodic_permission_report(
        str(config["agent_id"]), owned_instances=(
            item["instance_id"] for item in payload["instances"] if item.get("instance_id")
        ),
    )
    if os.environ.get("DSM928_COMPAT_DIAGNOSTIC") == "1":
        # Bounded optional, authenticated heartbeat metadata only.
        # The Controller might be older and safely ignore this field.
        try:
            payload["no_drain_compatibility_probe"] = build_no_drain_probe(
                str(config["agent_id"]))
        except (KeyError, ValueError, TypeError):
            pass
    if os.environ.get("DSM928_REMOTE_FENCE_DIAGNOSTIC") == "1":
        # Opt-in negative evidence only; a local root-owned marker is needed.
        # Neither an in-flight check nor a remote quiescence ACK is implied.
        try:
            evidence = build_fence_evidence(str(config["agent_id"]))
            if evidence is not None:
                payload["no_drain_fence_evidence"] = evidence
        except (OSError, TypeError, ValueError, RuntimeError):
            pass
    # Every inventory record is Agent-owned and supplies instance_id.
    # Keep malformed inventory entries fail-closed without blocking heartbeat.
    try:
        instances = payload.get("instances")
        ids = [entry["instance_id"] for entry in instances
               if isinstance(entry, dict) and isinstance(entry.get("instance_id"), str)
               and entry["instance_id"]]
        payload["minecraft_recovery_observations"] = collect_recovery_observations(
            ids, agent_id=str(config["agent_id"]), read_operation=read_recovered_migration,
            read_instance=get_registered_instance,
        )
    except (TypeError, ValueError, OSError):
        payload["minecraft_recovery_observations"] = []
    try:
        payload["minecraft_current_neoforge_attestations"] = collect_current_neoforge_attestations(
            ids, agent_id=str(config["agent_id"]), read_instance=get_registered_instance)
    except (TypeError, ValueError, OSError, NameError):
        payload["minecraft_current_neoforge_attestations"] = []
    if _SERVERPACK_OBSERVATION_PENDING is not None:
        payload["minecraft_serverpack_observations"] = _SERVERPACK_OBSERVATION_PENDING
    if os.environ.get("DSM_SERVERPACK_RECOVERY_PROBE_ENABLED") == "1":
        # Probe is strictly read-only. Sending does not authorize or execute
        # recovery and can be disabled without affecting Agent heartbeat.
        try:
            from provisioning_state import PROVISION_ROOT
            probe = latest_serverpack_recovery_probe(PROVISION_ROOT)
            if probe is not None:
                payload["serverpack_recovery_probe"] = probe
        except Exception:
            pass
    if os.environ.get("DSM_SERVERPACK_REPORT_DELIVERY_ENABLED") == "1":
        # Never generate a report from pending/staged files. The outbox
        # rechecks committed local activation before each delivery attempt.
        try:
            outbound = read_serverpack_report_delivery(STATE_DIR)
            if outbound is not None:
                payload["serverpack_report_delivery"] = outbound[0]
        except Exception:
            pass
    payload["agent_logs"]=_recent_logs()
    result_readers=(("update_result",read_update_result),("provisioning_result",read_provisioning_result),("storage_pool_migration_result",read_storage_pool_migration_result),("game_data_result",read_game_data_result),("instance_result",read_instance_result),("native_restart_result",read_native_restart_result),("dayz_operation_result",read_dayz_operation_result),("console_result",read_console_result),("file_result",read_file_result),("resource_result",read_resource_result),("artifact_result",read_artifact_result),("doctor_result",read_doctor_result),("yarax_admin_result",read_yarax_admin_result),("uninstall_result",read_uninstall_result))
    for key,reader in result_readers:
        value=reader()
        if value:payload[key]=value
    if client_latency_probe is not None:
        payload["client_latency_probe_v1"] = client_latency_probe.url
    if config.get("interactive_file_exchange") is True:
        payload["file_interactive_version"] = 1
    return payload


def enroll(config):
    token=str(config.get("pairing_token","")).strip()
    if not token:raise RuntimeError("Agent has no permanent credential and no pairing token")
    base=str(config["controller_url"]).rstrip("/")
    result=_post(base+"/api/agent/enroll",{"pairing_token":token,"agent_id":config["agent_id"],"node_id":config["node_id"],"name":config.get("name") or socket.gethostname(),"fingerprint":config["fingerprint"],"hostname":socket.gethostname(),"os":platform.system().lower(),"architecture":platform.machine(),"capivara_version":config.get("capivara_version"),"address":config.get("advertise_address")})
    config.update({"controller_id":result["controller_id"],"credential_id":result["credential_id"],"credential_secret":result["credential_secret"],"credential_type":result.get("credential_type","opaque-v1")});config.pop("pairing_token",None);_write_config(config);return config



def _flush_command_results(config):
    result_contracts = (
        ("instance_result", read_instance_result, "instance_state", clear_instance_result, "command_id"),
        ("native_restart_result", read_native_restart_result, "native_restart_state", clear_native_restart_result, "command_id"),
        ("dayz_operation_result", read_dayz_operation_result, "dayz_operation_state", clear_dayz_operation_result, "operation_id"),
        ("console_result", read_console_result, "console_state", clear_console_result, "command_id"),
        ("file_result", read_file_result, "file_state", clear_file_result, "command_id"),
        ("resource_result", read_resource_result, "resource_state", clear_resource_result, "command_id"),
        ("artifact_result", read_artifact_result, "artifact_state", clear_artifact_result, "transfer_id"),
        ("doctor_result", read_doctor_result, "doctor_state", clear_doctor_result, "request_id"),
        ("yarax_admin_result", read_yarax_admin_result, "yarax_admin_state", clear_yarax_admin_result, "operation_id"),
    )
    payload = {
        "agent_id": config["agent_id"],
        "host_identity": _host_identity(),
        "heartbeat_interval_seconds": int(config.get("heartbeat_interval_seconds", DEFAULT_HEARTBEAT_SECONDS)),
        "degraded_after_seconds": int(config.get("degraded_after_seconds", 60)),
        "offline_after_seconds": int(config.get("offline_after_seconds", 120)),
        "result_flush": True,
    }
    pending = False
    for result_key, reader, _state_key, _clear, _id_key in result_contracts:
        value = reader()
        if isinstance(value, dict) and str(value.get("status") or "").lower() in {"completed", "failed"}:
            payload[result_key] = value
            pending = True
    if not pending:
        return None
    base = str(config["controller_url"]).rstrip("/")
    response = _post(base + "/api/agent/heartbeat", payload, headers={
        "X-Capivara-Agent-Credential": str(config["credential_id"]),
        "X-Capivara-Agent-Secret": str(config["credential_secret"]),
        "X-Capivara-Agent-Fingerprint": str(config["fingerprint"]),
    })
    for _result_key, _reader, state_key, clear, id_key in result_contracts:
        state = response.get(state_key) if isinstance(response.get(state_key), dict) else {}
        if str(state.get("status") or "").lower() in {"completed", "failed"} and state.get(id_key):
            clear(str(state[id_key]))
    return response

def observe_remote_fence_readonly(config):
    """Only negative #928 wire evidence; never call mutating heartbeat.

    This function never calls _inventory(), _write_config(), reconcile_all(),
    processes command arrays or touches any game. The local marker is checked
    again when generating the request, and the reply is never an update ACK.
    """
    if os.environ.get("DSM928_REMOTE_FENCE_DIAGNOSTIC") != "1":
        return {"status": "disabled", "live_no_drain_authorized": False}
    evidence = build_fence_evidence(str(config["agent_id"]))
    if evidence is None:
        return {"status": "local_hold_unverified",
                "live_no_drain_authorized": False}
    base = str(config["controller_url"]).rstrip("/")
    response = _post(
        base + "/api/agent/no-drain/observe",
        {"no_drain_fence_evidence": evidence},
        headers={
            "X-Capivara-Agent-Credential": str(config["credential_id"]),
            "X-Capivara-Agent-Secret": str(config["credential_secret"]),
            "X-Capivara-Agent-Fingerprint": str(config["fingerprint"]),
        },
    )
    if not isinstance(response, dict):
        return {"status": "invalid_response",
                "live_no_drain_authorized": False}
    return verify_fence_receipt(evidence, response.get("no_drain_fence_receipt"))


# An acknowledged command can be replayed until the Controller commits its
# report. Keep the same observation for each resend.
_permission_audit_result = None


def heartbeat(config):
    global _SERVERPACK_OBSERVATION_PENDING, _SERVERPACK_LAST_SCANNED, _permission_audit_result
    base=str(config["controller_url"]).rstrip("/")
    payload=_inventory(config)
    if _permission_audit_result and _permission_audit_result[0] == config["agent_id"]:
        payload["permission_audit_id"] = _permission_audit_result[1]
        payload["permission_integrity"] = _permission_audit_result[2]
    result=_post(base+"/api/agent/heartbeat",payload,headers={"X-Capivara-Agent-Credential":str(config["credential_id"]),"X-Capivara-Agent-Secret":str(config["credential_secret"]),"X-Capivara-Agent-Fingerprint":str(config["fingerprint"])})
    audit = result.get("permission_audit")
    if (isinstance(audit, dict) and audit.get("action") in {"audit", "preview", "apply"}
            and audit.get("agent_id") == config["agent_id"]
            and isinstance(audit.get("id"), str) and len(audit["id"]) == 36):
        if not _permission_audit_result or _permission_audit_result[:2] != (config["agent_id"], audit["id"]):
            _permission_audit_result = (config["agent_id"], audit["id"], execute_permission_command(audit, lambda instance: _owned(config, instance)))
    else:
        _permission_audit_result = None
    if "no_drain_compatibility_probe" in payload:
        # Never start, stop, restart, drain or update games based on this result.
        result["no_drain_wire_diagnostic"] = verify_no_drain_offer(
            payload["no_drain_compatibility_probe"],
            result.get("no_drain_compatibility_offer"),
        )
    if "no_drain_fence_evidence" in payload:
        # Validate correlation only; never stop, start or drain games here.
        result["no_drain_fence_receipt_diagnostic"] = verify_fence_receipt(
            payload["no_drain_fence_evidence"],
            result.get("no_drain_fence_receipt"),
        )
    # Controller coordinates are received independently of the Agent's own GeoIP.
    received_controller_location=result.get("controller_location")
    if isinstance(received_controller_location,dict) and config.get("controller_location")!=received_controller_location:
        config["controller_location"]=dict(received_controller_location)
        _write_config(config)
    if "serverpack_report_delivery" in payload:
        try:
            sent=payload["serverpack_report_delivery"]
            acknowledge_serverpack_report_delivery(
                STATE_DIR,str(sent["provisioning_id"])+".json",
                sent,result.get("serverpack_report_delivery") or {},
            )
        except Exception:
            pass
    # The physical observation is advisory and independent of durable report ACK.
    _SERVERPACK_OBSERVATION_PENDING=None
    now=time.monotonic()
    if not _SERVERPACK_LAST_SCANNED or now-_SERVERPACK_LAST_SCANNED>=3600:
        requests=result.get('serverpack_observation_requests')
        if isinstance(requests,list) and requests:
            _SERVERPACK_LAST_SCANNED=now
            try:
                observed=observe_remote_requests(
                    requests,agent_id=str(config['agent_id']),
                    read_instance=get_registered_instance,limit=1)
                if observed['observations']:
                    _SERVERPACK_OBSERVATION_PENDING=observed
            except (OSError,ValueError,TypeError,KeyError):
                pass
    ids=result.get("accepted_event_ids")
    if isinstance(ids,list):acknowledge_runtime_events(STATE_DIR,ids)
    commands=result.get("configuration_commands")
    if isinstance(commands,list):apply_configuration_commands([item for item in commands if isinstance(item,dict)])
    commands=result.get("content_commands")
    if isinstance(commands,list):apply_content_commands(config,[item for item in commands if isinstance(item,dict)])
    commands=result.get("broadcast_commands")
    if isinstance(commands,list):apply_broadcast_commands(config,[item for item in commands if isinstance(item,dict)])
    synchronous_result_ready=False
    native_restart_command=result.get("native_restart_command")
    if not isinstance(native_restart_command,dict):
        native_restart_command=result.get("dayz_native_restart_command")
    if isinstance(native_restart_command,dict):
        native_result=handle_native_restart_command(config,native_restart_command)
        synchronous_result_ready=True
        _log(f"native restart game={native_restart_command.get('game_id')} command={native_result.get('command_id')} instance={native_result.get('instance_id')} status={native_result.get('status')}")
    native_restart_state=result.get("native_restart_state")
    if not isinstance(native_restart_state,dict):
        native_restart_state=result.get("dayz_native_restart_state")
    if not isinstance(native_restart_state,dict):
        native_restart_state={}
    if str(native_restart_state.get("status") or "").lower() in {"completed","failed"} and native_restart_state.get("command_id"):
        clear_native_restart_result(str(native_restart_state["command_id"]))
    dayz_operation_command=result.get("dayz_operation_command")
    if isinstance(dayz_operation_command,dict):
        dayz_result=handle_dayz_operation_command(config,dayz_operation_command);synchronous_result_ready=True
        _log(f"dayz operation={dayz_result.get('operation_id')} action={dayz_result.get('action')} status={dayz_result.get('status')}")
    dayz_operation_state=result.get("dayz_operation_state") if isinstance(result.get("dayz_operation_state"),dict) else {}
    if str(dayz_operation_state.get("status") or "").lower() in {"completed","failed"} and dayz_operation_state.get("operation_id"):
        clear_dayz_operation_result(str(dayz_operation_state["operation_id"]))
    yarax_command=result.get("yarax_admin_command")
    if isinstance(yarax_command,dict):
        yarax_report=handle_yarax_admin_command(yarax_command);synchronous_result_ready=True;_log(f"yarax operation={yarax_report.get('operation_id')} action={yarax_report.get('action')} status={yarax_report.get('status')}")
    yarax_state=result.get("yarax_admin_state") if isinstance(result.get("yarax_admin_state"),dict) else {}
    if str(yarax_state.get("status") or "").lower() in {"completed","failed"} and yarax_state.get("operation_id"):clear_yarax_admin_result(str(yarax_state["operation_id"]))
    doctor_command=result.get("doctor_command")
    if isinstance(doctor_command,dict):
        doctor_report=handle_doctor_command(config,doctor_command);synchronous_result_ready=True;_log(f"doctor request={doctor_report.get('request_id')} status={doctor_report.get('status')}")
    doctor_state=result.get("doctor_state") if isinstance(result.get("doctor_state"),dict) else {}
    if str(doctor_state.get("status") or "").lower() in {"completed","failed"} and doctor_state.get("request_id"):clear_doctor_result(str(doctor_state["request_id"]))
    if result.get("update") and stage_update_request(dict(result["update"])):print(f"update staged version={result['update'].get('desired_version')} rollout={result['update'].get('rollout_id')}",flush=True)
    if result.get("update_state",{}).get("update_status")=="completed":clear_update_result()
    provisioning_command=result.get("provisioning_command")
    if isinstance(provisioning_command,dict) and stage_provisioning_command(provisioning_command,config_path=CONFIG_PATH):print(f"provisioning staged id={provisioning_command.get('provisioning_id')} instance={provisioning_command.get('instance_id')}",flush=True)
    provisioning_state=result.get("provisioning_state") if isinstance(result.get("provisioning_state"),dict) else {}
    if str(provisioning_state.get("status") or "").lower() in {"completed","failed"} and provisioning_state.get("provisioning_id"):clear_provisioning_result(str(provisioning_state["provisioning_id"]))
    migration_command=result.get("storage_pool_migration_command")
    if isinstance(migration_command,dict) and stage_storage_pool_migration(migration_command,config_path=CONFIG_PATH):print(f"storage-pool migration staged id={migration_command.get('migration_id')} instance={migration_command.get('instance_id')} target={migration_command.get('target_storage_pool_id')}",flush=True)
    migration_state=result.get("storage_pool_migration_state") if isinstance(result.get("storage_pool_migration_state"),dict) else {}
    if str(migration_state.get("status") or "").lower() in {"completed","failed"} and migration_state.get("migration_id"):clear_storage_pool_migration_result(str(migration_state["migration_id"]))
    game_command=result.get("game_data_command")
    if isinstance(game_command,dict) and stage_game_data_command(game_command):print(f"game-data staged job={game_command.get('job_id')} environment={game_command.get('environment_id')}",flush=True)
    game_state=result.get("game_data_state") if isinstance(result.get("game_data_state"),dict) else {}
    if str(game_state.get("status") or "").lower() in {"completed","failed"} and game_state.get("job_id"):clear_game_data_result(str(game_state["job_id"]))
    command_contracts=(("instance_command","instance_state",handle_instance_command,clear_instance_result,"command_id","instance"),("console_command","console_state",handle_console_command,clear_console_result,"command_id","console"),("file_command","file_state",handle_file_command,clear_file_result,"command_id","file"),("resource_command","resource_state",apply_resource_profile,clear_resource_result,"command_id","resource"),("artifact_command","artifact_state",handle_artifact_command,clear_artifact_result,"transfer_id","artifact"))
    for command_key,state_key,handler,clear,id_key,label in command_contracts:
        command=result.get(command_key)
        if isinstance(command,dict):
            report=handler(config,command);synchronous_result_ready=True;print(f"{label} command instance={report.get('instance_id')} status={report.get('status')}",flush=True)
        state=result.get(state_key) if isinstance(result.get(state_key),dict) else {}
        if str(state.get("status") or "").lower() in {"completed","failed"} and state.get(id_key):clear(str(state[id_key]))
    uninstall_command=result.get("uninstall_command")
    if isinstance(uninstall_command,dict):
        report=handle_uninstall_command(config,uninstall_command,host_identity=_host_identity());_log(f"uninstall request={report.get('request_id')} phase={uninstall_command.get('phase')} status={report.get('status')}")
    uninstall_state=result.get("uninstall_state") if isinstance(result.get("uninstall_state"),dict) else {}
    if str(uninstall_state.get("status") or "").lower() in {"completed","failed","cancelled"} and uninstall_state.get("request_id"):clear_uninstall_result(str(uninstall_state["request_id"]))
    if synchronous_result_ready:
        flushed = _flush_command_results(config)
        if isinstance(flushed, dict):
            flushed_contracts = (
                ("instance_state", "instance_command", "command_id"),
                ("console_state", "console_command", "command_id"),
                ("file_state", "file_command", "command_id"),
                ("resource_state", "resource_command", "command_id"),
                ("artifact_state", "artifact_command", "transfer_id"),
                ("doctor_state", "doctor_command", "request_id"),
                ("yarax_admin_state", "yarax_admin_command", "operation_id"),
                ("dayz_operation_state", "dayz_operation_command", "operation_id"),
            )
            for state_key, command_key, id_key in flushed_contracts:
                state = flushed.get(state_key)
                if not isinstance(state, dict):
                    continue
                result[state_key] = state
                command = result.get(command_key)
                if (
                    isinstance(command, dict)
                    and state.get(id_key)
                    and str(command.get(id_key) or "") == str(state.get(id_key))
                    and str(state.get("status") or "").lower() in {"completed", "failed"}
                ):
                    result.pop(command_key, None)
    # An archive can take longer than a native maintenance window. Flush
    # lifecycle acknowledgements before starting synchronous backup work.
    commands=result.get("backup_commands")
    if isinstance(commands,list):apply_backup_commands(config,[item for item in commands if isinstance(item,dict)])
    return result


client_latency_probe = None


def run_forever():
    global client_latency_probe
    # A root-owned local transaction hold is checked before any startup hook.
    # Invalid/expired evidence also pauses the loop for explicit operator
    # recovery; nothing in this Agent authorizes a no-drain update.
    while True:
        with tracked_agent_operation() as admitted:
            # Preserve the Agent's explicit startup admission check while
            # retaining the shared inode across enrollment and recovery.
            if admitted and observe_no_drain_hold()["active"] is False:
                config=_load_config()
                if not config.get("credential_id") or not config.get("credential_secret"):config=enroll(config)
                interrupted=recover_interrupted_operations(config)
                if interrupted:increment("operations_interrupted",len(interrupted))
                start_console_stream(config)
                start_content_update_inventory(config,logger=lambda message:_log(message,True))
                client_latency_probe = start_probe(config.get("client_latency_probe"))
                break
        time.sleep(1)
    heartbeat_interval=max(10,int(config.get("heartbeat_interval_seconds",DEFAULT_HEARTBEAT_SECONDS)));reconcile_interval=max(5,int(config.get("reconcile_interval_seconds",DEFAULT_RECONCILE_SECONDS)));next_heartbeat=next_reconcile=0.0
    finalization_supervisor=FinalizationWorkerSupervisor()
    next_fence_observation=0.0
    file_scheduler=FileInteractiveScheduler()
    while True:
        if observe_no_drain_hold()["active"]:
            # No reconcile or Controller command processing while this local
            # host's hold exists. Background workers are NOT covered by this
            # boundary; full no-drain authorization remains unavailable.
            next_heartbeat=next_reconcile=0.0
            file_scheduler.configure(None,None)
            if os.environ.get("DSM928_REMOTE_FENCE_DIAGNOSTIC") == "1":
                observed_now = time.monotonic()
                if observed_now >= next_fence_observation:
                    next_fence_observation = observed_now + heartbeat_interval
                    try:
                        # Dedicated SELECT-only endpoint. This is NOT heartbeat.
                        observe_remote_fence_readonly(config)
                    except Exception as exc:
                        # Only the exception class, no credential or response.
                        print("fence observation unavailable: " +
                              type(exc).__name__, file=sys.stderr, flush=True)
            time.sleep(1)
            continue
        with tracked_agent_operation() as admitted:
            if admitted:
                now=time.monotonic()
                if now>=next_reconcile:
                    try:reconcile_all(config)
                    except Exception as exc:_log(f"reconcile loop failed: {exc}",True)
                    # Explicitly opt-in to *read-only* discovery. Mutating recovery
                    # requires a separate supervised gate; never dispatch from heartbeat.
                    audit=os.environ.get("CAPIVARA_SERVERPACK_FINALIZATION_AUDIT")=="1"
                    permitted_instance=os.environ.get("CAPIVARA_SERVERPACK_FINALIZATION_RECONCILE_INSTANCE","")
                    reconcile=(os.environ.get("CAPIVARA_SERVERPACK_FINALIZATION_RECONCILE")=="1"
                               and bool(permitted_instance))
                    recover=(os.environ.get("CAPIVARA_SERVERPACK_FINALIZATION_RECOVER")=="1"
                             and os.environ.get("CAPIVARA_SERVERPACK_FINALIZATION_RECOVER_ACK")=="AUTHORIZED"
                             and bool(permitted_instance))
                    if audit or reconcile or recover:
                        try:
                            def queue_finalization(outer, result):
                                if not (reconcile or recover) or outer.get("instance_id")!=permitted_instance:
                                    return False
                                if result.get("status")=="running" and not recover:
                                    return False
                                launched=finalization_supervisor.launch(
                                    instance_id=permitted_instance,
                                    config_path=CONFIG_PATH, state_dir=STATE_DIR)
                                return launched=="started"
                            observations=scan_pending_finalizations(
                                state_root=STATE_DIR,
                                agent_id=str(config["agent_id"]),
                                lock_instance=lambda iid:instance_lock(
                                    iid,"minecraft_serverpack_finalization_discovery",timeout_seconds=0.25),
                                read_operation=read_operation,
                                dispatch=queue_finalization if (reconcile or recover) else None,
                                enabled=reconcile or recover,
                                max_candidates=4,
                                target_instance_id=permitted_instance if (reconcile or recover) else None,
                            )
                            for observation in observations:
                                if observation.get("status") in {"pending","pending_journal_reconciliation","rejected","dispatched"}:
                                    _log("serverpack finalization observation: "+json.dumps(observation,sort_keys=True))
                        except Exception as exc:
                            _log(f"serverpack finalization discovery failed: {type(exc).__name__}",True)
                    next_reconcile=now+reconcile_interval
                if now>=next_heartbeat:
                    try:
                        result=heartbeat(config);_log(f"heartbeat ok agent={result.get('agent_id')} health={result.get('health_status')} status={result.get('status')}")
                        file_scheduler.configure(config,result.get("file_interactive_version"),host_identity=_host_identity())
                    except Exception as exc:
                        file_scheduler.configure(None,None)
                        _log(f"heartbeat failed: {exc}",True)
                    next_heartbeat=now+heartbeat_interval
                if observe_no_drain_hold()["active"] is False:
                    try:file_scheduler.process_ready(config=config,handle_command=handle_file_command,read_result=read_file_result,clear_result=clear_file_result)
                    except Exception as exc:_log("interactive file exchange failed: "+type(exc).__name__,True)
            else:
                file_scheduler.configure(None,None)
                next_heartbeat=next_reconcile=0.0
        file_scheduler.wait(min(max(0.25,min(next_reconcile,next_heartbeat)-time.monotonic()),1.0))


if __name__=="__main__":run_forever()
