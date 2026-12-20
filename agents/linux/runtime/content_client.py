#!/usr/bin/env python3
"""Safe desired-state content reconciler for the Linux Agent."""
from __future__ import annotations
import errno,hashlib,json,os,shutil,stat,tarfile,tempfile,time,zipfile
from pathlib import Path
from typing import Any
import instance_runtime
from backup_storage_accounting import source_size
from permission_policy import require_content_replace_access, require_replacement_access
from content_provider import resolve_source
import content_provider_steam_workshop
from dayz_workshop_payload import is_dayz_workshop, protected_payload_current, runtime_group, stage_protected_payload
from content_activation_projection import synchronize_activation_state
from content_activation_apply import ContentActivationApplyError,ContentActivationRollbackError,apply_activation_snapshots
from content_security import ContentSecurityRejected,require_clean
from content_semantic_validation import validate_external_content_payload
import sys
_AGENT_COMMON=Path(__file__).resolve().parents[2]/"common"
if str(_AGENT_COMMON) not in sys.path:sys.path.insert(0,str(_AGENT_COMMON))
from minecraft_serverpack_agent import prepare_serverpack_payload,verify_installed_neoforge
STATE_ROOT=Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR","/var/lib/capivara-agent"));CONTENT_STATE=STATE_ROOT/"managed-content";GAME_DATA_ROOT=Path(os.environ.get("CAPIVARA_GAME_DATA_ROOT",str(STATE_ROOT/"game-data"))).resolve()
try:SECURITY_RETRY_SECONDS=max(30,min(int(os.environ.get("CAPIVARA_CONTENT_SECURITY_RETRY_SECONDS","300")),3600))
except (TypeError,ValueError):SECURITY_RETRY_SECONDS=300
try:OPERATIONAL_RETRY_SECONDS=max(60,min(int(os.environ.get("CAPIVARA_CONTENT_OPERATIONAL_RETRY_SECONDS","900")),3600))
except (TypeError,ValueError):OPERATIONAL_RETRY_SECONDS=900
try:ENOSPC_RETRY_SECONDS=max(OPERATIONAL_RETRY_SECONDS,min(int(os.environ.get("CAPIVARA_CONTENT_ENOSPC_RETRY_SECONDS","3600")),21600))
except (TypeError,ValueError):ENOSPC_RETRY_SECONDS=max(OPERATIONAL_RETRY_SECONDS,3600)
def _operational_retry_seconds(exc):
 return ENOSPC_RETRY_SECONDS if isinstance(exc,OSError) and getattr(exc,"errno",None)==28 else OPERATIONAL_RETRY_SECONDS
class ContentActivationError(RuntimeError):pass
class ContentRollbackError(ContentActivationError):pass
class ContentPermissionPreflightError(PermissionError):pass
def _write(path:Path,payload:dict[str,Any]):
 path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_name(f".{path.name}.{os.getpid()}.tmp");tmp.write_text(json.dumps(payload,indent=2,sort_keys=True)+"\n",encoding="utf-8");os.chmod(tmp,0o600);os.replace(tmp,path)
def _safe_component(v):
 s=str(v or "").strip()
 if not s or "/" in s or "\\" in s or s in {".",".."}:raise ValueError("unsafe content identifier")
 return s
def _state_path(i,c):return CONTENT_STATE/_safe_component(i)/f"{_safe_component(c)}.json"
def _safe_target(root:Path,target:str)->Path:
 rel=Path(str(target or "").replace("\\","/"))
 if rel.is_absolute() or not rel.parts or any(p in {"",".",".."} for p in rel.parts):raise ValueError("unsafe content target")
 base=(root/"content").resolve();candidate=(base/rel).resolve()
 try:candidate.relative_to(base)
 except ValueError as exc:raise ValueError("content target escapes instance") from exc
 return candidate
def _owned(config,cmd):
 iid=str(cmd.get("instance_id") or "").strip();rec=instance_runtime.get_instance(iid)
 if not rec:raise LookupError("instance not found")
 if str(rec.get("agent_id") or "")!=str(config.get("agent_id") or ""):raise PermissionError("instance belongs to another Agent")
 game_id=str(cmd.get("game_id") or rec.get("game_id") or "").strip().lower();preferred=rec.get("instance_state_root") if game_id=="dayz" else rec.get("path");path=Path(str(preferred or rec.get("path") or "")).resolve()
 if not path.is_dir():raise FileNotFoundError("instance path missing")
 return rec,path
def _managed_path_current(config,cmd,value):
 try:
  _,instance=_owned(config,cmd);base=(instance/"content").resolve();path=Path(str(value or "")).resolve();path.relative_to(base);return path.exists()
 except (LookupError,PermissionError,FileNotFoundError,ValueError,OSError):return False
def _verify_artifact(path,artifact):
 if path.is_dir():return
 expected_size=artifact.get("size_bytes")
 if expected_size is not None:
  try:size=int(expected_size)
  except (TypeError,ValueError) as exc:raise ValueError("invalid artifact size") from exc
  if size<0 or path.stat().st_size!=size:raise ValueError("artifact size mismatch")
 specs=(("sha512",hashlib.sha512,128),("sha256",hashlib.sha256,64),("sha1",hashlib.sha1,40));hashers={}
 for key,factory,length in specs:
  value=str(artifact.get(key) or "").strip().lower()
  if not value:continue
  if len(value)!=length:
   raise ValueError(f"invalid artifact {key}")
  try:int(value,16)
  except ValueError as exc:raise ValueError(f"invalid artifact {key}") from exc
  hashers[key]=(factory(),value)
 if not hashers:return
 with path.open("rb") as f:
  for chunk in iter(lambda:f.read(1024*1024),b""):
   for hasher,_ in hashers.values():hasher.update(chunk)
 for key,(hasher,expected) in hashers.items():
  if hasher.hexdigest().lower()!=expected:raise ValueError(f"artifact {key} mismatch")

def _extract(archive,dest):
 dest.mkdir(parents=True,exist_ok=True);max_entries=100000;max_expanded=128*1024*1024*1024
 def safe(name):
  text=str(name or "").replace("\\","/");rel=Path(text)
  if not text or text.startswith("/") or rel.is_absolute() or any(part==".." for part in rel.parts):raise ValueError("archive path traversal")
  p=(dest/rel).resolve()
  try:p.relative_to(dest.resolve())
  except ValueError as exc:raise ValueError("archive path traversal") from exc
 if zipfile.is_zipfile(archive):
  with zipfile.ZipFile(archive) as z:
   entries=z.infolist();total=0
   if len(entries)>max_entries:raise ValueError("archive has too many entries")
   for i in entries:
    safe(i.filename);total+=max(0,int(i.file_size or 0));mode=(i.external_attr>>16)&0xFFFF
    if stat.S_ISLNK(mode):raise ValueError("unsafe archive member")
    if total>max_expanded:raise ValueError("archive expands beyond safety limit")
   z.extractall(dest);return
 if tarfile.is_tarfile(archive):
  with tarfile.open(archive) as t:
   members=t.getmembers();total=0
   if len(members)>max_entries:raise ValueError("archive has too many entries")
   for m in members:
    safe(m.name);total+=max(0,int(m.size or 0))
    if not (m.isfile() or m.isdir()) or m.issym() or m.islnk():raise ValueError("unsafe archive member")
    if total>max_expanded:raise ValueError("archive expands beyond safety limit")
   t.extractall(dest,members=members,filter="data");return
 raise ValueError("unsupported archive format")
def _source(provider,artifact,stage,config=None,cmd=None):
 # Server Pack children read their previously scanned parent directory; no
 # third-party downloads, temp quarantine dependency, or executable scripts.
 if artifact.get("serverpack_child_v1") is True:
  if provider!="local" or not isinstance(cmd,dict) or config is None:raise ValueError("invalid Server Pack child request")
  iid=_safe_component(cmd.get("instance_id"));parent_id=_safe_component(artifact.get("bundle_parent_content_id"))
  member=str(artifact.get("bundle_member") or "").replace("\\","/")
  if (not member.startswith("mods/") or member.count("/")!=1 or not member.lower().endswith(".jar")
      or any(token in {"",".",".."} for token in member.split("/"))):raise ValueError("unsafe Server Pack mod member")
  state=_dependency_state(iid,parent_id)
  if state.get("status")!="applied" or state.get("security_state")!="clean":
   raise ValueError("Server Pack parent must be installed and scanned first")
  _,instance=_owned(config,cmd)
  root=_safe_target(instance,f"modpacks/{parent_id}")
  actual=Path(str(state.get("managed_path") or ""))
  if not root.is_dir() or root.is_symlink() or actual!=root:
   raise ValueError("Server Pack parent managed path is invalid")
  candidate=root/member
  if candidate.is_symlink() or not candidate.is_file():
   raise ValueError("Server Pack mod is missing or unsafe")
  candidate.resolve(strict=True).relative_to(root.resolve(strict=True))
  return candidate
 return resolve_source(provider,artifact,stage,GAME_DATA_ROOT)
def _dependency_state(instance_id,content_id):
 p=_state_path(instance_id,content_id)
 try:return json.loads(p.read_text()) if p.exists() else {}
 except Exception:return {}
def _validate_relations(cmd):
 iid=str(cmd.get("instance_id") or "");cid=str(cmd.get("content_id") or "")
 for dep in cmd.get("dependencies") or []:
  state=_dependency_state(iid,str(dep))
  if state.get("status")!="applied" or not state.get("installed_version"):raise RuntimeError(f"content dependency is not installed: {dep}")
 for conflict in cmd.get("conflicts") or []:
  state=_dependency_state(iid,str(conflict))
  if state.get("status")=="applied" and state.get("installed_version"):raise RuntimeError(f"conflicting content is installed: {conflict}")
 if cid in (cmd.get("dependencies") or []) or cid in (cmd.get("conflicts") or []):raise ValueError("content cannot depend/conflict with itself")
def _remove_path(path:Path):
 if not path.exists():return
 shutil.rmtree(path) if path.is_dir() else path.unlink()
def _runtime_ready(config:dict[str,Any],iid:str)->bool:return bool(instance_runtime.doctor(config,iid).get("ready"))
def _activate_target(config:dict[str,Any],iid:str,target:Path,payload:Path|None,*,restart_runtime:bool=True)->None:
 backup=target.with_name(target.name+".c4-old")
 if backup.exists() or backup.is_symlink():
  raise ContentPermissionPreflightError("unfinished content transaction detected (.c4-old)")
 try:
  if payload is None:
   require_content_replace_access(target)
  else:
   require_replacement_access(target,payload)
 except OSError as exc:
  raise ContentPermissionPreflightError(str(exc)) from exc
 was_running=restart_runtime and instance_runtime.status(config,iid).get("observed_state")=="running";previous_exists=target.exists();activated=False
 try:
  if was_running:instance_runtime.lifecycle(config,iid,"stop")
  if previous_exists:os.replace(target,backup)
  if payload is not None:os.replace(payload,target)
  activated=True
  if was_running:
   instance_runtime.lifecycle(config,iid,"start")
   if not _runtime_ready(config,iid):raise ContentActivationError("content activation failed readiness validation")
  _remove_path(backup)
 except Exception as exc:
  try:
   if was_running:
    try:instance_runtime.lifecycle(config,iid,"stop")
    except Exception:pass
   if activated and target.exists():_remove_path(target)
   if backup.exists():os.replace(backup,target)
   if was_running:
    instance_runtime.lifecycle(config,iid,"start")
    if not _runtime_ready(config,iid):raise ContentRollbackError("content rollback failed readiness validation")
  except Exception as rollback_exc:raise ContentRollbackError(f"content activation failed and rollback failed: {rollback_exc}") from exc
  raise
def _security_context(config,cmd):
 artifact=cmd.get("artifact") if isinstance(cmd.get("artifact"),dict) else {}
 return {
  "agent_id":str(config.get("agent_id") or ""),
  "instance_id":str(cmd.get("instance_id") or ""),
  "content_id":str(cmd.get("content_id") or ""),
  "provider":str(cmd.get("provider") or artifact.get("provider") or ""),
  "game_id":str(cmd.get("game_id") or ""),
 }

def _same_filesystem(a:Path,b:Path)->bool:
 return a.stat().st_dev==b.stat().st_dev

def _copy_workshop_tree_with_reserve(source:Path,payload:Path)->None:
  """Copy only when a hardlink is impossible, reserving disk space first."""
  total=0
  for item in source.rglob("*"):
   if item.is_symlink():raise ValueError("Steam Workshop source contains a symlink")
   if item.is_file():total+=item.stat().st_size
  reserve=2*1024**3
  if shutil.disk_usage(payload).free<total+reserve:
   raise ValueError("Espaço insuficiente no Agent para materializar o conteúdo Steam Workshop com reserva de segurança.")
  shutil.copytree(source,payload,dirs_exist_ok=True)


def _materialize_workshop_tree(source:Path,payload:Path)->None:
  # Freeze a per-instance tree using hardlinks whenever supported. On Linux,
  # bind/overlay mount boundaries can reject hardlinks with EXDEV even when
  # source and destination report the same st_dev. Permit a guarded copy only
  # for that precise failure; other errors fail closed.
  original=source
  if original.is_symlink():raise ValueError("Steam Workshop source must be a real directory")
  source=original.resolve(strict=True)
  if not source.is_dir():raise ValueError("Steam Workshop source must be a real directory")
  for item in source.rglob("*"):
   if item.is_symlink():raise ValueError("Steam Workshop source contains a symlink")
  source_size([source],source,verify_read=True)
  try:same_device=_same_filesystem(source,payload)
  except OSError as exc:raise ValueError(f"Cannot inspect Steam Workshop storage: {exc}") from exc
  if same_device:
   hardlink_errors=[]
   def _hardlink(src,dst):
    try:os.link(src,dst)
    except OSError as exc:
     hardlink_errors.append(exc.errno)
     raise
   try:shutil.copytree(source,payload,dirs_exist_ok=True,copy_function=_hardlink)
   except OSError as exc:
    # Never leave partially hardlinked files in the instance staging tree.
    for child in list(payload.iterdir()):_remove_path(child)
    if hardlink_errors and all(code==errno.EXDEV for code in hardlink_errors):
     _copy_workshop_tree_with_reserve(source,payload)
     return
    raise ValueError(f"Cannot materialize Steam Workshop content with hardlinks: {exc}") from exc
   return
  _copy_workshop_tree_with_reserve(source,payload)

def _serverpack_disk_preflight(source:Path,stage:Path):
 # Extraction is performed on the Agent's game-data volume, NOT in the ZIP's
 # original quarantine folder. Keep enough free disk for the OS and rollback.
 if not source.is_file() or source.is_symlink():raise ValueError("Server Pack source must be a regular ZIP file")
 if source.stat().st_size>4*1024**3:raise ValueError("Server Pack ZIP exceeds 4 GiB")
 with zipfile.ZipFile(source) as archive:
  entries=archive.infolist()
  if not entries or len(entries)>12000:raise ValueError("Server Pack ZIP has an invalid number of entries")
  expanded=sum(x.file_size for x in entries)
  if expanded<=0 or expanded>8*1024**3:raise ValueError("Server Pack ZIP exceeds 8 GiB expanded")
 disk=shutil.disk_usage(stage)
 reserve=max(2*1024**3,min(5*1024**3,disk.total//20))
 if disk.free<expanded+reserve:
  raise ValueError("Espaço insuficiente no Agent para extrair o Server Pack com reserva de segurança; libere espaço antes de continuar.")
 return expanded

def _install(config,cmd):
 _validate_relations(cmd);record,instance=_owned(config,cmd);iid=str(cmd.get("instance_id") or "");target=_safe_target(instance,str(cmd.get("target") or "assets"));artifact=dict(cmd.get("artifact") or {});provider=str(cmd.get("provider") or artifact.get("provider") or "");parent=target.parent
 protected_dayz=is_dayz_workshop(record.get("game_id") or cmd.get("game_id"),provider,cmd.get("target"))
 if protected_dayz and target!=instance/"content"/str(cmd["target"]):
  raise ValueError("DayZ Workshop target is not canonical")
 parent.mkdir(parents=True,exist_ok=True)
 if protected_dayz:
  for directory in (instance/"content",parent):
   info=directory.lstat()
   if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o022:
    raise ContentPermissionPreflightError("DayZ Workshop parent is not protected Agent content")
 stage=Path(tempfile.mkdtemp(prefix=f".{target.name}.c4-",dir=str(parent)));security_context=_security_context(config,cmd)
 try:
  if artifact.get("serverpack_v1") is True or artifact.get("serverpack_child_v1") is True:
   if str(artifact.get("serverpack_loader") or "")!="neoforge":raise ValueError("Unsupported Server Pack loader")
   verify_installed_neoforge(instance,str(artifact.get("serverpack_loader_version") or ""))
   state=str(instance_runtime.status(config,iid).get("observed_state") or "").lower()
   if state!="stopped":raise ValueError("Pare a instância Minecraft antes de aplicar o Server Pack. A instalação em execução foi recusada.")
  payload=stage/"payload";payload.mkdir();archive=provider=="http-archive" or bool(artifact.get("archive"));expanded_scan=None
  def materialize(source):
   nonlocal expanded_scan
   if protected_dayz and (archive or source.is_symlink() or not source.is_dir()):
    raise ValueError("DayZ Workshop requires a real provider directory")
   _verify_artifact(source,artifact)
   if artifact.get("serverpack_v1") is True:_serverpack_disk_preflight(source,stage)
   source_scan=require_clean(source,context=security_context)
   if archive:
    _extract(source,payload)
    if artifact.get("serverpack_v1") is True:prepare_serverpack_payload(payload,artifact)
    expanded_scan=require_clean(payload,context=security_context)
   elif source.is_dir():
    if protected_dayz:
     stage_protected_payload(source,payload,gid=runtime_group())
     expanded_scan=require_clean(payload,context=security_context)
    elif provider in {"steam","steam-workshop"}:
     _materialize_workshop_tree(source,payload)
    else:
     shutil.copytree(source,payload,dirs_exist_ok=True)
   else:shutil.copy2(source,payload/(str(artifact.get("filename") or source.name or "content.bin")))
   return source_scan
  if provider in {"steam","steam-workshop"}:
   source_scan=content_provider_steam_workshop.materialize_steam_workshop(artifact,GAME_DATA_ROOT,materialize)
  else:
   source=_source(provider,artifact,stage,config,cmd);source_scan=materialize(source)
  validate_external_content_payload(payload,cmd)
  _activate_target(config,iid,target,payload,restart_runtime=str(cmd.get("activation_state") or "enabled").strip().lower()=="enabled")
 finally:shutil.rmtree(stage,ignore_errors=True)
 return str(target),expanded_scan or source_scan
def _remove(config,cmd):
 artifact=cmd.get("artifact") if isinstance(cmd.get("artifact"),dict) else {}
 if artifact.get("serverpack_v1") is True or artifact.get("serverpack_child_v1") is True:
  # The native runtime and its mod set are owned by the transactional
  # Server Pack migration.  A granular Universal Content deletion has no
  # attestation that the corresponding server runtime was also rolled back.
  # In particular, old child deletions from a superseded bundle must never
  # restart the instance or remove a jar installed by a committed migration.
  raise ContentActivationError("Server Pack removal requires a verified runtime migration")
 _,instance=_owned(config,cmd);iid=str(cmd.get("instance_id") or "");target=_safe_target(instance,str(cmd.get("target") or "assets"));_activate_target(config,iid,target,None);return str(target)
def _source_metadata(cmd:dict[str,Any])->dict[str,Any]:
 artifact=cmd.get("artifact") if isinstance(cmd.get("artifact"),dict) else {};package=str(artifact.get("package_id") or cmd.get("package_id") or "").strip();filename=str(artifact.get("filename") or "").strip()
 meta={"provider":str(cmd.get("provider") or artifact.get("provider") or "").strip().lower(),"content_type":str(cmd.get("content_type") or "other").strip().lower(),"package_id":package or None,"game_id":str(cmd.get("game_id") or "").strip().lower() or None,"target":str(cmd.get("target") or "").strip() or None,"artifact_filename":filename or None}
 if meta["game_id"]=="dayz" and meta["content_type"]=="map":
  metadata=cmd.get("metadata") if isinstance(cmd.get("metadata"),dict) else {}
  community=metadata.get("community_map") if isinstance(metadata.get("community_map"),dict) else {}
  meta["community_map"]={key:str(community.get(key) or "").strip() for key in ("name","mission_path") if str(community.get(key) or "").strip()}
  raw_dependencies=cmd.get("dependencies") if isinstance(cmd.get("dependencies"),list) else []
  meta["dependencies"]=list(dict.fromkeys(str(value).strip() for value in raw_dependencies if str(value or "").strip()))
 if artifact.get("serverpack_v1") is True or artifact.get("serverpack_child_v1") is True:
  meta["source_sha256"]=str(artifact.get("sha256") or "").strip().lower()
  meta["source_size_bytes"]=artifact.get("size_bytes")
 return meta

def _serverpack_replay_valid(previous,cmd,source_meta):
 artifact=cmd.get("artifact") if isinstance(cmd.get("artifact"),dict) else {}
 if artifact.get("serverpack_v1") is not True and artifact.get("serverpack_child_v1") is not True:
  return True
 digest=str(source_meta.get("source_sha256") or "")
 if len(digest)!=64 or any(c not in "0123456789abcdef" for c in digest):
  return False
 size=source_meta.get("source_size_bytes")
 try:valid_size=isinstance(size,int) and not isinstance(size,bool) and size>=0
 except (TypeError,ValueError):valid_size=False
 if not valid_size:return False
 if str(previous.get("source_sha256") or "")!=digest:return False
 if previous.get("source_size_bytes")!=size:return False
 return True

def _reuse_installed(config,previous,cmd,source_meta):
 if previous.get("status") not in {"applied","rolled_back"} or not previous.get("installed_version"):return False
 if str(cmd.get("desired_state") or "installed")!="installed":return False
 if str(previous.get("installed_version"))!=str(cmd.get("version") or "latest"):return False
 if not _serverpack_replay_valid(previous,cmd,source_meta):return False
 for key in ("provider","package_id","target","game_id","artifact_filename"):
  if str(previous.get(key) or "")!=str(source_meta.get(key) or ""):return False
 artifact=cmd.get("artifact") if isinstance(cmd.get("artifact"),dict) else {}
 if artifact.get("serverpack_v1") is True or artifact.get("serverpack_child_v1") is True:
  # Metadata-only revisions must not silently bypass the mandatory stopped
  # state and exact active NeoForge build attestation.
  try:
   _,instance=_owned(config,cmd)
   if str(instance_runtime.status(config,str(cmd.get("instance_id") or "")).get("observed_state") or "").lower()!="stopped":
    return False
   verify_installed_neoforge(instance,str(artifact.get("serverpack_loader_version") or ""))
  except (OSError,ValueError,PermissionError,LookupError):
   return False
 path=str(previous.get("managed_path") or "")
 if not path or not _managed_path_current(config,cmd,path):return False
 if is_dayz_workshop(source_meta.get("game_id"),source_meta.get("provider"),source_meta.get("target")):
  # Only a new desired revision reaches this path. An unchanged applied
  # revision remains a no-op; repairing a legacy tree must not implicitly
  # restart an active game merely because the Agent was updated.
  try:return protected_payload_current(Path(path),gid=runtime_group())
  except (OSError,KeyError,ValueError):return False
 return True
def _content_permission_block(previous, *, instance_id, content_id, revision, checksum, error, source):
 same_request = (previous.get("desired_revision") == revision
                 and previous.get("desired_checksum") == checksum)
 attempts = previous.get("permission_attempts", 0)
 retries = min(5, attempts + 1) if same_request and type(attempts) is int and attempts >= 0 else 1
 retained = bool(previous.get("applied_revision") and previous.get("applied_checksum")
                 and previous.get("installed_version") and previous.get("managed_path"))
 state = dict(previous) if retained else {**source, "applied_revision": None, "applied_checksum": None,
                                           "installed_version": None, "managed_path": None,
                                           "security_state": "unscanned", "security_policy_version": 1}
 state.update(instance_id=instance_id, content_id=content_id, desired_revision=revision,
              desired_checksum=checksum, status="failed", last_error=str(error)[:2000],
              readiness="permission_preflight_blocked", permission_attempts=retries,
              operational_retry_after_epoch=time.time() + min(3600, OPERATIONAL_RETRY_SECONDS * 2 ** (retries - 1)))
 return state

def _apply(config,cmd):
 iid=str(cmd.get("instance_id") or "");cid=str(cmd.get("content_id") or "");revision=int(cmd.get("revision") or 0);checksum=str(cmd.get("checksum") or "");state=_state_path(iid,cid);source_meta=_source_metadata(cmd)
 try:previous=json.loads(state.read_text()) if state.exists() else {}
 except Exception:previous={}
 if previous.get("status")=="applied" and previous.get("applied_revision")==revision and previous.get("applied_checksum")==checksum and previous.get("security_state")=="clean" and int(previous.get("security_policy_version") or 0)>=1 and _serverpack_replay_valid(previous,cmd,source_meta) and _managed_path_current(config,cmd,previous.get("managed_path")):
  merged={**previous,**{k:v for k,v in source_meta.items() if v is not None}};_write(state,merged);return merged
 if previous.get("status")=="security_scan_failed" and int(previous.get("desired_revision") or 0)==revision and str(previous.get("desired_checksum") or "")==checksum:
  try:retry_after=float(previous.get("security_retry_after_epoch") or 0)
  except (TypeError,ValueError):retry_after=0
  if time.time()<retry_after:return previous
 if previous.get("status") in {"failed","rollback_failed"} and int(previous.get("desired_revision") or 0)==revision and str(previous.get("desired_checksum") or "")==checksum:
  if previous.get("readiness") == "permission_preflight_blocked" and previous.get("permission_attempts") == 5:
   return previous
  try:retry_after=float(previous.get("operational_retry_after_epoch") or 0)
  except (TypeError,ValueError):retry_after=0
  if retry_after<=0:
   try:
    legacy_delay=ENOSPC_RETRY_SECONDS if "no space left on device" in str(previous.get("last_error") or "").lower() else OPERATIONAL_RETRY_SECONDS
    retry_after=state.stat().st_mtime+legacy_delay
   except OSError:retry_after=0
  if time.time()<retry_after:return previous
 try:
  desired=str(cmd.get("desired_state") or "installed");security={"security_state":"clean","engine":"none","policy_version":1,"reason":None,"matches":[]}
  if desired=="absent":path=_remove(config,cmd)
  elif _reuse_installed(config,previous,cmd,source_meta):
   path=str(previous.get("managed_path"));security=require_clean(Path(path),context=_security_context(config,cmd),managed_record=previous)
  else:path,security=_install(config,cmd)
  report={"instance_id":iid,"content_id":cid,"desired_revision":revision,"applied_revision":revision,"desired_checksum":checksum,"applied_checksum":checksum,"status":"applied","installed_version":None if desired=="absent" else str(cmd.get("version") or "latest"),"managed_path":path,"last_error":None,"readiness":"healthy","security_state":str(security.get("security_state") or "clean"),"applied_security_state":str(security.get("security_state") or "clean"),"security_policy_version":1,"security":{"engine":security.get("engine"),"matches":security.get("matches") or []},**source_meta}
 except ContentPermissionPreflightError as exc:
  report = _content_permission_block(previous, instance_id=iid, content_id=cid, revision=revision,
                                     checksum=checksum, error=exc, source=source_meta)
 except ContentSecurityRejected as exc:
  verdict=exc.verdict;security_state=str(verdict.get("security_state") or "scan_failed");terminal=security_state in {"suspicious","blocked"};has_previous=previous.get("status") in {"applied","rolled_back"} and int(previous.get("applied_revision") or 0)>0 and bool(previous.get("applied_checksum")) and bool(previous.get("installed_version")) and bool(previous.get("managed_path"));applied_security=str(previous.get("applied_security_state") or previous.get("security_state") or "clean") if has_previous else None;report={"instance_id":iid,"content_id":cid,"desired_revision":revision,"applied_revision":int(previous.get("applied_revision")) if has_previous else None,"desired_checksum":checksum,"applied_checksum":str(previous.get("applied_checksum")) if has_previous else None,"status":"security_blocked" if terminal else "security_scan_failed","installed_version":previous.get("installed_version") if has_previous else None,"managed_path":previous.get("managed_path") if has_previous else None,"last_error":str(verdict.get("reason") or exc)[:2000],"readiness":"security_rejected","security_state":security_state,"applied_security_state":applied_security,"security_policy_version":1,"security_retry_after_epoch":None if terminal else time.time()+SECURITY_RETRY_SECONDS,"security":{"engine":verdict.get("engine"),"matches":verdict.get("matches") or []},**source_meta}
 except ContentRollbackError as exc:report={"instance_id":iid,"content_id":cid,"desired_revision":revision,"applied_revision":None,"desired_checksum":checksum,"applied_checksum":None,"status":"rollback_failed","installed_version":None,"managed_path":None,"last_error":str(exc)[:2000],"readiness":"rollback_failed","security_state":"unscanned","security_policy_version":1,"operational_retry_after_epoch":time.time()+_operational_retry_seconds(exc),**source_meta}
 except ContentActivationError as exc:
  if previous.get("status")=="applied" and int(previous.get("applied_revision") or 0)>0 and str(previous.get("applied_checksum") or ""):
   restored_meta={key:(previous.get(key) if previous.get(key) is not None else source_meta.get(key)) for key in ("provider","content_type","package_id","game_id","target","artifact_filename","community_map","dependencies")}
   report={"instance_id":iid,"content_id":cid,"desired_revision":revision,"applied_revision":int(previous.get("applied_revision")),"desired_checksum":checksum,"applied_checksum":str(previous.get("applied_checksum")),"status":"rolled_back","installed_version":previous.get("installed_version"),"managed_path":previous.get("managed_path"),"last_error":str(exc)[:2000],"readiness":"rolled_back","security_state":str(previous.get("security_state") or "clean"),"security_policy_version":int(previous.get("security_policy_version") or 1),**restored_meta}
  else:report={"instance_id":iid,"content_id":cid,"desired_revision":revision,"applied_revision":None,"desired_checksum":checksum,"applied_checksum":None,"status":"failed","installed_version":None,"managed_path":None,"last_error":str(exc)[:2000],"readiness":"rolled_back","security_state":"unscanned","security_policy_version":1,"operational_retry_after_epoch":time.time()+_operational_retry_seconds(exc),**source_meta}
 except Exception as exc:
  artifact=cmd.get("artifact") if isinstance(cmd.get("artifact"),dict) else {}
  official=artifact.get("serverpack_v1") is True or artifact.get("serverpack_child_v1") is True
  retain_dayz_content=(source_meta.get("game_id")=="dayz" and source_meta.get("content_type")=="map") or is_dayz_workshop(source_meta.get("game_id"),source_meta.get("provider"),source_meta.get("target"))
  has_previous=(previous.get("status") in {"applied","rolled_back"}
                and int(previous.get("applied_revision") or 0)>0
                and bool(previous.get("applied_checksum"))
                and bool(previous.get("installed_version"))
                and _managed_path_current(config,cmd,previous.get("managed_path")))
  if (official or retain_dayz_content) and has_previous:
   # A rejected protected content update must never discard the last known-good
   # installed revision and its original attestation. Signal Controller to
   # rollback the desired bundle revision rather than orphaning live files.
   preserved={key:previous.get(key) for key in ("provider","content_type","package_id",
              "game_id","target","source_sha256","source_size_bytes","artifact_filename","community_map","dependencies")}
   same_revision=(int(previous["applied_revision"])==revision
                  and str(previous["applied_checksum"])==checksum)
   report={"instance_id":iid,"content_id":cid,"desired_revision":revision,
           "applied_revision":int(previous["applied_revision"]),
           "desired_checksum":checksum,"applied_checksum":previous["applied_checksum"],
           "status":"failed" if same_revision else "rolled_back",
           "installed_version":previous["installed_version"],
           "managed_path":previous["managed_path"],"last_error":str(exc)[:2000],
           "readiness":"attestation_mismatch" if same_revision else "rolled_back",
           "security_state":previous.get("security_state") or "clean",
           "applied_security_state":previous.get("applied_security_state") or "clean",
           "security_policy_version":int(previous.get("security_policy_version") or 1),
           **preserved}
  else:
   report={"instance_id":iid,"content_id":cid,"desired_revision":revision,
           "applied_revision":None,"desired_checksum":checksum,"applied_checksum":None,
           "status":"failed","installed_version":None,"managed_path":None,
           "last_error":str(exc)[:2000],"readiness":"unknown",
           "security_state":"unscanned","security_policy_version":1,
           "operational_retry_after_epoch":time.time()+_operational_retry_seconds(exc),**source_meta}
 _write(state,report);return report
def apply_content_commands(config:dict[str,Any],commands:list[dict[str,Any]])->list[dict[str,Any]]:
 bounded=[c for c in commands[:2000] if isinstance(c,dict)];ordered=[c for c in bounded if c.get("desired_state")=="absent"]+[c for c in bounded if c.get("desired_state")!="absent"];reports=[];pending=ordered;prior={(str(c.get("instance_id") or ""),str(c.get("content_id") or "")):_dependency_state(str(c.get("instance_id") or ""),str(c.get("content_id") or "")) for c in bounded}
 for _ in range(max(1,len(pending)+1)):
  if not pending:break
  retry=[];progress=False
  for cmd in pending:
   report=_apply(config,cmd);reports.append(report)
   if report.get("status")=="failed" and "dependency is not installed" in str(report.get("last_error") or ""):retry.append(cmd)
   else:progress=True
  if not retry or not progress:break
  pending=retry
 final=reports[-2000:];snapshots=synchronize_activation_state(bounded,final)
 try:apply_activation_snapshots(config,snapshots)
 except ContentActivationRollbackError as exc:
  for report in final:
   if report.get("status")=="applied":report.update({"status":"rollback_failed","last_error":str(exc)[:2000],"readiness":"rollback_failed"});_write(_state_path(report.get("instance_id"),report.get("content_id")),report)
 except ContentActivationApplyError as exc:
  for report in final:
   if report.get("status")!="applied":continue
   previous=prior.get((str(report.get("instance_id") or ""),str(report.get("content_id") or ""))) or {}
   if previous.get("status")=="applied" and int(previous.get("applied_revision") or 0)>0 and str(previous.get("applied_checksum") or ""):
    restored={**report,"applied_revision":int(previous["applied_revision"]),"applied_checksum":str(previous["applied_checksum"]),"status":"rolled_back","installed_version":previous.get("installed_version"),"managed_path":previous.get("managed_path"),"last_error":str(exc)[:2000],"readiness":"rolled_back","security_state":str(previous.get("security_state") or "clean")}
    for key in ("provider","content_type","package_id","game_id","target"):
     if previous.get(key) is not None:restored[key]=previous.get(key)
    report.clear();report.update(restored);_write(_state_path(report.get("instance_id"),report.get("content_id")),report)
   else:report.update({"status":"failed","last_error":str(exc)[:2000],"readiness":"rolled_back"});_write(_state_path(report.get("instance_id"),report.get("content_id")),report)
 return final
def content_state():
 out=[]
 try:paths=sorted(CONTENT_STATE.glob("*/*.json"))
 except OSError:paths=[]
 for p in paths:
  try:v=json.loads(p.read_text(encoding="utf-8"))
  except Exception:continue
  if isinstance(v,dict):out.append(v)
 return out[:2000]
__all__=["ContentActivationError","ContentRollbackError","apply_content_commands","content_state"]
