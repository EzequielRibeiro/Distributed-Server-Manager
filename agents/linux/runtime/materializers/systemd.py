#!/usr/bin/env python3
"""Materialize Capivara-owned systemd units from validated local runtime specs."""
from __future__ import annotations
import hashlib, json, os, pwd, re, stat, subprocess
from pathlib import Path
from typing import Any,Callable
from adapters.systemd import unit_for_instance
from runtime_content_projection import ProjectionUnavailable, mount_entries
from runtime_secret_store import RuntimeSecretError,credential_path
from .base import InstanceRuntimeMaterializer,MaterializerError
from .instance_state_access import reconcile_instance_root_traversal
Runner=Callable[[list[str],int],tuple[int,str,str]];_GENERATED_BY="capivara-instance-runtime-v1";_RUNTIME_ACCOUNT_HOME="/var/lib/capivara-agent/runtime-home"
def _default_runner(command,timeout):
 try:cp=subprocess.run(command,capture_output=True,text=True,check=False,timeout=timeout)
 except (OSError,subprocess.SubprocessError) as exc:return 127,"",str(exc)
 return cp.returncode,cp.stdout.strip(),cp.stderr.strip()
def _quote(value):return '"'+value.replace("\\","\\\\").replace('"','\\"')+'"'
def _working_directory(value):
 path=str(value or "").strip()
 if not path.startswith("/"):
  raise MaterializerError("systemd WorkingDirectory must be an absolute path")
 if any(c in path for c in ("\x00","\n","\r")):
  raise MaterializerError("systemd WorkingDirectory contains invalid characters")
 return path
def _bind_path(source,target):
 source_path=str(source or "").strip();target_path=str(target or "").strip()
 for label,path in (("source",source_path),("target",target_path)):
  if not path.startswith("/") or any(c in path for c in (":"," ","\t","\x00","\n","\r")):raise MaterializerError(f"systemd BindPaths {label} contains unsupported characters")
 return f"{source_path}:{target_path}"
def _instance_state(instance_id):
 token=str(instance_id or "").strip()
 if not token or any(c in token for c in ("/","\\","\x00","\n","\r")):raise MaterializerError("invalid systemd instance state directory")
 relative=f"capivara-instances/{token}";return relative,f"/var/lib/{relative}"
def _private_state(spec):
 state_directory,default_path=_instance_state(spec["instance_id"])
 configured=str(spec.get("instance_state_root") or default_path).strip()
 if not configured.startswith("/") or any(c in configured for c in (" ","\t","\x00","\n","\r",":")):
  raise MaterializerError("invalid instance_state_root for systemd")
 return state_directory,default_path,str(Path(configured))
def _unit_dir():return Path(os.environ.get("CAPIVARA_INSTANCE_SYSTEMD_DIR","/etc/systemd/system"))
def unit_path_for_spec(spec):return _unit_dir()/unit_for_instance(spec)
def _resource_lines(spec):
 lines=[];memory=spec.get("memory_limit_bytes")
 if memory is not None:
  try:memory=int(memory)
  except (TypeError,ValueError) as exc:raise MaterializerError("invalid memory_limit_bytes") from exc
  if memory<64*1024*1024:raise MaterializerError("memory limit is below safe minimum")
  lines.append(f"MemoryMax={memory}")
 cpu=spec.get("cpu_limit_cores")
 if cpu is not None:
  try:cpu=float(cpu)
  except (TypeError,ValueError) as exc:raise MaterializerError("invalid cpu_limit_cores") from exc
  if cpu<=0:raise MaterializerError("CPU limit must be positive")
  quota=f"{cpu*100:.2f}".rstrip("0").rstrip(".")
  lines.append(f"CPUQuota={quota}%")
 pids=spec.get("pids_limit")
 if pids is not None:
  try:pids=int(pids)
  except (TypeError,ValueError) as exc:raise MaterializerError("invalid pids_limit") from exc
  if pids<16:raise MaterializerError("TasksMax is below safe minimum")
  lines.append(f"TasksMax={pids}")
 return lines
def _credential_lines(spec):
 lines=[];instance_id=str(spec["instance_id"])
 for item in spec.get("secret_refs",[]):
  try:path=credential_path(item["ref"],expected_instance_id=instance_id,require_present=True)
  except RuntimeSecretError as exc:raise MaterializerError(str(exc)) from exc
  lines.append(f"LoadCredential={item['name']}:{path}")
 return lines
def _success_exit_status_lines(spec):
 statuses=spec.get("success_exit_statuses",[])
 return ["SuccessExitStatus="+" ".join(str(value) for value in statuses)] if statuses else []
def _stop_signal(spec):
 signal=str(spec.get("stop_signal") or "SIGTERM").strip().upper()
 if signal not in {"SIGTERM","SIGINT"}:raise MaterializerError("unsupported systemd stop signal")
 return signal

def _stop_timeout(spec):
 try: seconds=int(spec.get("stop_timeout_seconds") or 60)
 except (ValueError,TypeError) as exc:raise MaterializerError("invalid systemd stop timeout") from exc
 if not 30<=seconds<=600:raise MaterializerError("invalid systemd stop timeout")
 return seconds
def _preview_readable_by_service_user(path, user):
 """Check POSIX owner/group/mode for every ancestor and the pinned file.

 This is a static preview, not a promise that Linux namespaces/ACLs will
 behave identically; actual non-root systemd startup must still be exercised.
 """
 if not isinstance(user,str) or not user:
  raise MaterializerError("invalid pinned supervisor service user")
 try:
  identity=pwd.getpwnam(user)
  groups=set(os.getgrouplist(user,identity.pw_gid))
 except (KeyError,OSError,ValueError) as exc:
  raise MaterializerError("unknown pinned supervisor service user") from exc
 def allowed(info, permission):
  if identity.pw_uid==0:
   return True
  shift=6 if info.st_uid==identity.pw_uid else 3 if info.st_gid in groups else 0
  return bool(info.st_mode & (permission<<shift))
 for directory in (path.parent,*path.parent.parents):
  try:
   info=directory.lstat()
  except OSError as exc:
   raise MaterializerError("unreadable pinned supervisor ancestor") from exc
  if not stat.S_ISDIR(info.st_mode) or not allowed(info,1):
   raise MaterializerError("pinned supervisor not traversable by service user")
 if not allowed(path.stat(),4):
  raise MaterializerError("pinned supervisor not readable by service user")


def _validated_preview_supervisor_path(pin, *, service_user, trusted_owner=None):
 """Validate a staged content-addressed path solely for offline unit rendering.

 Never accept this value from an instance spec or daemon config. A caller must
 deliberately pass it as a keyword argument to render_unit() in a fixture.
 """
 if not isinstance(pin, dict) or set(pin) != {"path", "sha256"}:
  raise MaterializerError("supervisor preview requires exact pinned path and SHA-256")
 digest=pin.get("sha256")
 raw=pin.get("path")
 if not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{64}",digest):
  raise MaterializerError("invalid pinned supervisor SHA-256")
 if not isinstance(raw,str) or not raw.startswith("/") or any(c in raw for c in ("\x00","\r","\n"," ","\t",'"',";")):
  raise MaterializerError("invalid pinned supervisor path")
 path=Path(raw)
 if str(path)!=raw or ".." in path.parts or path.name!="console-supervisor-"+digest+".py":
  raise MaterializerError("pinned supervisor filename or canonical path mismatch")
 if raw.startswith(("/opt/dsm/","/opt/capivara-agent/")):
  raise MaterializerError("pinned supervisor must be outside replaceable DSM trees")
 try:
  parent=path.parent
  if parent.is_symlink() or not parent.is_dir() or parent.stat().st_mode & 0o022:
   raise MaterializerError("unsafe pinned supervisor directory")
  if parent.stat().st_uid != (os.geteuid() if trusted_owner is None else trusted_owner):
   raise MaterializerError("pinned supervisor directory owner mismatch")
  if path.is_symlink() or not path.is_file():
   raise MaterializerError("pinned supervisor missing or symlinked")
  info=path.stat()
  if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
      or info.st_size>1024*1024 or info.st_size==0
      or info.st_mode & 0o222
      or (trusted_owner is not None and info.st_uid != trusted_owner)):
   raise MaterializerError("pinned supervisor must be non-writable single-link regular file")
  if hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
   raise MaterializerError("pinned supervisor digest mismatch")
 except OSError as exc:
  raise MaterializerError("unable to inspect pinned supervisor") from exc
 _preview_readable_by_service_user(path,service_user)
 return path


# Optional, explicitly provisioned host policy. Neither an instance spec nor
# an environment override may choose production executable code.
_PIN_DIRECTORY=Path("/var/lib/capivara-dsm-928/supervisor-versions")


def _installed_supervisor_pin(service_user):
 path=_PIN_DIRECTORY/"active-pin.json"
 if not os.path.lexists(path):
  return None
 try:
  for parent in (_PIN_DIRECTORY,*_PIN_DIRECTORY.parents):
   info=parent.lstat()
   if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode & 0o022:
    raise MaterializerError("untrusted installed supervisor policy directory")
  fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK)
  try:
   before=os.fstat(fd)
   def identity(s):
    return (s.st_dev,s.st_ino,s.st_uid,s.st_mode,s.st_nlink,s.st_size,
            s.st_mtime_ns,s.st_ctime_ns)
   if (not stat.S_ISREG(before.st_mode) or before.st_uid!=0
       or before.st_nlink!=1 or before.st_mode & 0o022
       or not 0<before.st_size<=1024
       or identity(path.lstat())!=identity(before)):
    raise MaterializerError("untrusted installed supervisor policy")
   with os.fdopen(os.dup(fd),"rb") as stream:
    raw=stream.read(1025)
   if (len(raw)!=before.st_size or identity(os.fstat(fd))!=identity(before)
       or identity(path.lstat())!=identity(before)):
    raise MaterializerError("installed supervisor policy changed")
  finally:
   os.close(fd)
  pin=json.loads(raw)
  if (type(pin) is not dict or set(pin)!={"sha256"}
      or type(pin["sha256"]) is not str
      or not re.fullmatch(r"[a-f0-9]{64}",pin["sha256"])):
   raise MaterializerError("invalid installed supervisor policy")
  digest=pin["sha256"]
  return _validated_preview_supervisor_path(
      {"path":str(_PIN_DIRECTORY/("console-supervisor-"+digest+".py")),
       "sha256":digest},service_user=service_user,trusted_owner=0)
 except (OSError,ValueError,TypeError) as exc:
  raise MaterializerError("installed supervisor policy unreadable") from exc


def render_unit(spec, *, pinned_supervisor_preview=None):
 instance_id=str(spec["instance_id"]);agent_id=str(spec["agent_id"]);runtime_id=str(spec["runtime_id"]);state_directory,default_state_path,private_state_path=_private_state(spec);argv=[str(spec["executable"]),*[str(x) for x in spec.get("arguments",[])]]
 game_id=str(spec.get("game_id") or "").strip().lower()
 environment_id=str(spec.get("environment_id") or "").strip().lower()
 native_console=(game_id=="minecraft" and environment_id.startswith("minecraft.java."))
 if pinned_supervisor_preview is not None and not native_console:
  raise MaterializerError("supervisor preview is only for Minecraft Java")
 dayz_prestart=None
 if game_id=="dayz":
  from dayz_prestart_installation import installed_client
  dayz_prestart=installed_client()
 if native_console:
  supervisor=(_validated_preview_supervisor_path(pinned_supervisor_preview, service_user=str(spec["user"]))
              if pinned_supervisor_preview is not None else
              (_installed_supervisor_pin(str(spec["user"])) or
               Path(__file__).resolve().parents[1]/"console_supervisor.py"))
  console_runtime=f"capivara-instance-console-{instance_id}"
  console_socket=f"/run/{console_runtime}/console.sock"
  argv=["/usr/bin/python3",str(supervisor),"--socket",console_socket,"--",*argv]
 lines=["[Unit]",f"Description=Capivara instance {instance_id}","After=network-online.target","Wants=network-online.target",f"X-Capivara-GeneratedBy={_GENERATED_BY}",f"X-Capivara-Instance={instance_id}",f"X-Capivara-Agent={agent_id}",f"X-Capivara-Runtime={runtime_id}","","[Service]","Type=simple",f"User={spec['user']}","IPAccounting=yes"]
 if dayz_prestart is not None:
  # Socket activation is independent of the game service's environment.
  lines[2:2]=["Wants=capivara-dayz-prestart.socket","After=capivara-dayz-prestart.socket"]
 if bool(spec.get("private_shared_memory")):lines.append("TemporaryFileSystem=/dev/shm:rw,nosuid,nodev,mode=1777")
 # The Agent needs group traversal for managed content; do not grant listing or writing.
 if private_state_path==default_state_path:lines.extend([f"StateDirectory={state_directory}","StateDirectoryMode=0710"])
 lines.append(f"BindPaths={_bind_path(private_state_path,_RUNTIME_ACCOUNT_HOME)}")
 runtime_directory=spec.get("runtime_directory")
 if runtime_directory:lines.extend([f"RuntimeDirectory={runtime_directory}","RuntimeDirectoryMode=0700"])
 if native_console:
  lines.extend([
   f"RuntimeDirectory={console_runtime}",
   "RuntimeDirectoryMode=0700",
  ])
 for binding in spec.get("bind_paths",[]):lines.append(f"BindPaths={_bind_path(binding['source'],binding['target'])}")
 for binding in spec.get("runtime_bind_paths",[]):lines.append(f"BindPaths={_bind_path(binding['source'],binding['target'])}")
 entries=mount_entries(spec)
 if entries:
  account=pwd.getpwnam(str(spec["user"]))
  for target,children in entries:
   options=f"rw,nosuid,nodev,noexec,mode=0700,uid={account.pw_uid},gid={account.pw_gid},size=4M"
   lines.append(f"TemporaryFileSystem={_quote(f'{target}:{options}')}")
   for source,destination in children:
    lines.append(f"BindReadOnlyPaths={_quote(f'{source}:{destination}')}")
 for hidden in spec.get("inaccessible_content_paths", []):
  root=Path(_working_directory(spec["working_directory"]))
  candidate=Path(_working_directory(hidden))
  if any(ch in str(candidate) for ch in (":"," ","\t")) or ".." in candidate.parts:
   raise MaterializerError("invalid inaccessible content path")
  if candidate == root or root not in candidate.parents:
   raise MaterializerError("inaccessible content path must be a child of working directory")
  # Do not allow a symlink to redirect the mount outside the game's content root.
  if root.exists() and candidate.exists():
   try:
    candidate.resolve(strict=True).relative_to(root.resolve(strict=True))
   except (ValueError,OSError,RuntimeError) as exc:
    raise MaterializerError("inaccessible content path escapes working directory") from exc
  # Optional DLC roots may be absent after a game-data update.
  # The systemd '-' prefix ignores missing paths rather than failing startup.
  lines.append(f"InaccessiblePaths=-{candidate}")
 lines.extend([f"WorkingDirectory={_working_directory(spec['working_directory'])}",f"Environment={_quote(f'HOME={_RUNTIME_ACCOUNT_HOME}')}",f"Environment={_quote(f'XDG_DATA_HOME={_RUNTIME_ACCOUNT_HOME}/.local/share')}",f"Environment={_quote(f'XDG_CACHE_HOME={_RUNTIME_ACCOUNT_HOME}/.cache')}",f"Environment={_quote(f'XDG_CONFIG_HOME={_RUNTIME_ACCOUNT_HOME}/.config')}"])
 lines.extend(_credential_lines(spec));lines.append("LimitCORE=0");lines.extend(_resource_lines(spec))
 for item in spec.get("pre_start",[]):
  pre_argv=[str(item["executable"]),*[str(x) for x in item.get("arguments",[])]];lines.append("ExecStartPre="+" ".join(_quote(x) for x in pre_argv))
 if dayz_prestart is not None:
  # Run under the normal game User; failure yields no attestation, not downtime.
  lines.append("ExecStartPre=-"+" ".join(_quote(x) for x in ("/usr/bin/python3","-I",str(dayz_prestart),instance_id)))
 lines.append("ExecStart="+" ".join(_quote(x) for x in argv));lines.extend(_success_exit_status_lines(spec));lines.extend(["Restart=no",f"KillSignal={_stop_signal(spec)}",f"TimeoutStopSec={_stop_timeout(spec)}"])
 for key,value in sorted(dict(spec.get("environment",{})).items()):lines.append(f"Environment={_quote(f'{key}={value}')}")
 lines.extend(["","[Install]","WantedBy=multi-user.target",""]);return "\n".join(lines)
def _owned_content(content,spec):
 required={f"X-Capivara-GeneratedBy={_GENERATED_BY}",f"X-Capivara-Instance={spec['instance_id']}",f"X-Capivara-Agent={spec['agent_id']}"};lines={line.strip() for line in content.splitlines()};return required.issubset(lines)
class SystemdMaterializer(InstanceRuntimeMaterializer):
 name="systemd"
 def __init__(self,runner=None):self.runner=runner or _default_runner
 def plan_pinned_transition(self, spec, *, pinned_supervisor_preview,
                            expected_installed_sha256):
  """Read-only owned-unit transition plan with stale-unit rollback protection.

  No daemon-reload, no disk writes and no opt-in for live materialization.
  Original unit bytes must be captured and preserved outside this method
  before a future privileged updater could ever implement atomic switching.
  """
  if not isinstance(expected_installed_sha256,str) or not re.fullmatch(r"[a-f0-9]{64}",expected_installed_sha256):
   raise MaterializerError("expected installed systemd unit digest required")
  path=unit_path_for_spec(spec)
  if path.is_symlink() or not path.is_file():
   raise MaterializerError("installed systemd unit missing or unsafe")
  try:
   before_stat=path.lstat()
   if (not stat.S_ISREG(before_stat.st_mode) or before_stat.st_nlink!=1 or
       before_stat.st_size==0 or before_stat.st_size>65536):
    raise MaterializerError("installed systemd unit is not a safe regular file")
   original=path.read_bytes()
   after_stat=path.lstat()
   if (before_stat.st_dev!=after_stat.st_dev or before_stat.st_ino!=after_stat.st_ino or
       before_stat.st_size!=after_stat.st_size or before_stat.st_mtime_ns!=after_stat.st_mtime_ns or
       before_stat.st_ctime_ns!=after_stat.st_ctime_ns):
    raise MaterializerError("installed systemd unit changed during inspection")
   old_digest=hashlib.sha256(original).hexdigest()
   if old_digest!=expected_installed_sha256:
    raise MaterializerError("installed systemd unit changed since baseline")
   text=original.decode("utf-8")
  except (OSError,UnicodeError) as exc:
   raise MaterializerError("cannot read installed unit for transition plan") from exc
  if not _owned_content(text,spec):
   raise MaterializerError("unowned systemd unit cannot be transitioned")
  # Validation of service user access, SHA, and path is delegated to
  # the already fail-closed offline renderer.
  candidate=render_unit(spec,pinned_supervisor_preview=pinned_supervisor_preview)
  legacy=render_unit(spec)
  # An ownership marker alone cannot authorize replacing a drifted service.
  # The baseline must match a known generated unit, not merely carry labels.
  if text not in (legacy,candidate):
   raise MaterializerError("installed unit differs from known generated baseline")
  return {"kind":"Capivara928PinnedUnitTransitionPlan",
          "unit":path.name,"installed_unit_sha256":old_digest,
          "candidate_unit_sha256":hashlib.sha256(candidate.encode("utf-8")).hexdigest(),
          "change_proposed":text!=candidate,
          "old_unit_snapshot_required":True,
          "retain_all_earlier_supervisor_versions":True,
          "reinspect_active_process_identity_before_and_after":True,
          "mode":"read_only","unit_write_permitted":False,
          "live_no_drain_authorized":False}
 def apply_pinned_transition_disposable(self, spec, *, pinned_supervisor_preview,
                                    expected_installed_sha256, process_identity_observer=None):
  """Atomic fixture-only unit switch; never authorized for production."""
  directory=_unit_dir()
  if (not os.environ.get("CAPIVARA_INSTANCE_SYSTEMD_DIR") or not directory.is_absolute() or
      directory.is_symlink() or not directory.is_dir() or
      not directory.resolve().is_relative_to(Path("/tmp"))):
   raise MaterializerError("pinned transition requires explicit disposable systemd directory")
  if process_identity_observer is None or not callable(process_identity_observer):
   raise MaterializerError("disposable transition requires process identity observer")
  identity_before=process_identity_observer()
  if not identity_before:
   raise MaterializerError("active process identity unavailable")
  plan=self.plan_pinned_transition(spec,pinned_supervisor_preview=pinned_supervisor_preview,
                                   expected_installed_sha256=expected_installed_sha256)
  path=unit_path_for_spec(spec)
  old=path.read_bytes()
  candidate=render_unit(spec,pinned_supervisor_preview=pinned_supervisor_preview).encode("utf-8")
  if not plan["change_proposed"]:
   if process_identity_observer()!=identity_before:
    raise MaterializerError("active process identity changed during no-op transition")
   return {"changed":False,"live_no_drain_authorized":False,"active_process_identity_verified":True}
  def replace(content):
   import tempfile
   fd,tmp=tempfile.mkstemp(prefix=".capivara-unit-",dir=directory)
   try:
    with os.fdopen(fd,"wb") as writer:
     writer.write(content);writer.flush();os.fsync(writer.fileno())
    os.chmod(tmp,0o644)
    os.replace(tmp,path)
   finally:
    if os.path.exists(tmp):os.unlink(tmp)
  if (path.is_symlink() or not path.is_file() or path.stat().st_nlink!=1 or
      hashlib.sha256(old).hexdigest()!=expected_installed_sha256 or
      path.read_bytes()!=old):
   raise MaterializerError("installed systemd unit changed before replacement")
  try:
   replace(candidate)
   self._reload()
   if process_identity_observer()!=identity_before:
    raise MaterializerError("active process identity changed during pinned transition")
  except Exception as exc:
   try:
    replace(old)
    self._reload()
   except Exception as rollback_exc:
    raise MaterializerError("pinned transition failed and rollback failed") from rollback_exc
   raise MaterializerError("pinned transition failed; previous unit restored") from exc
  return {"changed":True,"live_no_drain_authorized":False,
          "active_process_identity_verified":True}
 def inspect(self,spec):
  path=unit_path_for_spec(spec)
  try:content=path.read_text(encoding="utf-8")
  except FileNotFoundError:return {"materializer":self.name,"unit":path.name,"path":str(path),"exists":False,"owned":False,"matches":False}
  except OSError as exc:raise MaterializerError(str(exc)) from exc
  try:expected=render_unit(spec)
  except ProjectionUnavailable:expected=None
  return {"materializer":self.name,"unit":path.name,"path":str(path),"exists":True,"owned":_owned_content(content,spec),"matches":content==expected}
 def _reload(self):
  code,stdout,stderr=self.runner(["systemctl","daemon-reload"],30)
  if code!=0:raise MaterializerError((stderr or stdout or "systemctl daemon-reload failed")[:2000])
 def apply(self,spec):
  path=unit_path_for_spec(spec);before=self.inspect(spec)
  if before["exists"] and not before["owned"]:raise MaterializerError(f"refusing to replace non-Capivara unit: {path.name}")
  content=render_unit(spec)
  # Fail closed on unexpected identity/group before replacing an owned unit.
  reconcile_instance_root_traversal(spec)
  if before["matches"]:
   reconcile_instance_root_traversal(spec,apply=True)
   return {"action":"materialize","changed":False,"idempotent":True,"state":before}
  path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_name(f".{path.name}.{os.getpid()}.tmp")
  try:
   temp.write_text(content,encoding="utf-8");os.chmod(temp,0o644);os.replace(temp,path);self._reload()
   # Existing roots can be corrected without stopping an already-running game.
   reconcile_instance_root_traversal(spec,apply=True)
  except Exception:
   try:temp.unlink()
   except FileNotFoundError:pass
   raise
  after=self.inspect(spec)
  if not after["owned"] or not after["matches"]:raise MaterializerError("materialized unit failed ownership validation")
  return {"action":"materialize","changed":True,"idempotent":False,"state":after}
 def remove(self,spec):
  path=unit_path_for_spec(spec);before=self.inspect(spec)
  if not before["exists"]:return {"action":"remove","changed":False,"idempotent":True,"state":before}
  if not before["owned"]:raise MaterializerError(f"refusing to remove non-Capivara unit: {path.name}")
  try:path.unlink()
  except OSError as exc:raise MaterializerError(str(exc)) from exc
  self._reload();return {"action":"remove","changed":True,"idempotent":False,"state":self.inspect(spec)}
__all__=["SystemdMaterializer","render_unit","unit_path_for_spec"]
