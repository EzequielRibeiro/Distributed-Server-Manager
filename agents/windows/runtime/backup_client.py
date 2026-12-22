"""Safe local executor for Universal Smart Backup commands on Windows."""
from __future__ import annotations
import fnmatch,hashlib,io,json,os,shutil,tarfile,tempfile,uuid
from datetime import datetime,timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from instance_runtime import get_instance,lifecycle,status
PROGRAM_DATA=Path(os.environ.get("PROGRAMDATA",r"C:\ProgramData"));STATE_ROOT=Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR",PROGRAM_DATA/"CapivaraAgent"/"state"));BACKUP_ROOT=Path(os.environ.get("CAPIVARA_BACKUP_ROOT",STATE_ROOT/"backups")).resolve();RESULT_ROOT=STATE_ROOT/"backup-results";MANIFEST_NAME=".capivara-backup-manifest.json"
def _now():return datetime.now(timezone.utc).isoformat().replace("+00:00","Z")
def _safe(v):
 s=str(v or "").strip()
 if not s or "/" in s or "\\" in s or s in {".",".."}:raise ValueError("unsafe backup identifier")
 return s
def _write(path,payload):
 path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_name(f".{path.name}.{os.getpid()}.tmp");tmp.write_text(json.dumps(payload,indent=2,sort_keys=True)+"\n",encoding="utf-8");os.replace(tmp,path)
def _backup_root(rec):
 raw=rec.get("files_root") or rec.get("instance_state_root") or rec.get("configuration_root") or rec.get("working_directory") or rec.get("path")
 if not str(raw or "").strip():raise ValueError("instance backup root is not configured")
 root=Path(str(raw)).resolve()
 if not root.is_dir():raise FileNotFoundError("instance backup root missing")
 return root
def _owned(config,iid):
 rec=get_instance(_safe(iid))
 if not rec:raise LookupError("instance not found")
 if str(rec.get("agent_id") or "")!=str(config.get("agent_id") or ""):raise PermissionError("instance belongs to another Agent")
 return rec,_backup_root(rec)
def _digest(path):
 h=hashlib.sha256()
 with path.open("rb") as f:
  for chunk in iter(lambda:f.read(1024*1024),b""):h.update(chunk)
 return h.hexdigest()
def _selected(root,policy):
 includes=list(policy.get("include_paths") or []);excludes=list(policy.get("exclude_paths") or []);mode=str(policy.get("mode") or "full")
 if mode!="full" and not includes:raise ValueError("non-full backup requires include_paths")
 candidates=[]
 if includes:
  for rel in includes:
   p=(root/str(rel)).resolve();p.relative_to(root)
   if p.exists():candidates.append(p)
 else:candidates=[root]
 def excluded(p):
  rel=p.relative_to(root).as_posix();return any(fnmatch.fnmatch(rel,pat) or fnmatch.fnmatch(rel+"/",pat.rstrip("/")+"/") for pat in excludes)
 return [p for p in candidates if not excluded(p)]
def _manifest(record,backup_id):return {"schema_version":1,"kind":"CapivaraInstanceBackup","backup_format":"capivara-instance","backup_id":backup_id,"source_instance":record.get("instance_id"),"game_id":record.get("game_id"),"runtime_id":record.get("runtime_id"),"game_version":record.get("game_version") or record.get("version"),"created_at":_now()}
def _create_archive(root,paths,dest,compression,manifest):
 mode="w:gz" if compression=="gzip" else "w";dest.parent.mkdir(parents=True,exist_ok=True)
 with tarfile.open(dest,mode,dereference=False) as tar:
  encoded=(json.dumps(manifest,sort_keys=True,indent=2)+"\n").encode();info=tarfile.TarInfo(MANIFEST_NAME);info.size=len(encoded);info.mode=0o600;tar.addfile(info,io.BytesIO(encoded))
  for p in paths:
   arc="." if p==root else p.relative_to(root).as_posix();tar.add(p,arcname=arc,recursive=True,filter=lambda info:None if info.issym() or info.islnk() else info)
def _safe_extract(archive,dest):
 manifest=None
 with tarfile.open(archive,"r:*") as tar:
  members=tar.getmembers();base=dest.resolve()
  for m in members:
   if m.issym() or m.islnk() or m.isdev():raise ValueError("backup contains links or devices")
   (base/m.name).resolve().relative_to(base)
   if m.name==MANIFEST_NAME:
    handle=tar.extractfile(m)
    if handle:
     try:manifest=json.loads(handle.read().decode("utf-8"))
     except Exception as exc:raise ValueError("backup manifest is invalid") from exc
  tar.extractall(base,members=members,filter="data")
 if manifest is not None and (manifest.get("kind")!="CapivaraInstanceBackup" or manifest.get("backup_format")!="capivara-instance"):raise ValueError("unsupported backup manifest")
 return manifest
def _retained_backup_capacity(instance_dir,policy):
 if "retention_days" not in policy:return
 days=policy["retention_days"]
 if type(days) is not int or not 1<=days<=365:raise ValueError("invalid retention_days in backup command")
 prior=sorted((p for p in instance_dir.glob("*.tar*") if p.is_file()),
              key=lambda p:p.stat().st_mtime,reverse=True)
 estimate=prior[0].stat().st_size if prior else 0
 required=max(8*1024**3,estimate*2+4*1024**3)
 disk_root=instance_dir.parent
 while not disk_root.exists() and disk_root!=disk_root.parent:disk_root=disk_root.parent
 if shutil.disk_usage(disk_root).free<required:
  raise OSError("backup age retention capacity preflight failed: preserve existing backups")

def _create(config,cmd):
 iid=str(cmd["instance_id"]);record,root=_owned(config,iid);policy=dict(cmd.get("policy") or {});cons=str(policy.get("consistency") or "live");was_running=False
 if cons=="quiesced":raise RuntimeError("quiesced backup requires a game-specific consistency hook")
 if cons=="stopped":
  was_running=status(config,iid).get("observed_state")=="running"
  if was_running:lifecycle(config,iid,"stop")
 try:
  bid=str(uuid.uuid4());idir=BACKUP_ROOT/_safe(iid);suffix=".tar.gz" if str(policy.get("compression") or "gzip")=="gzip" else ".tar";_retained_backup_capacity(idir,policy);path=idir/f"{bid}{suffix}";manifest=_manifest(record,bid)
  if path.exists():raise FileExistsError(f"backup destination already exists: {path}")
  try:
   _create_archive(root,_selected(root,policy),path,str(policy.get("compression") or "gzip"),manifest)
   size=path.stat().st_size;sha=_digest(path)
  except Exception:
   path.unlink(missing_ok=True)
   raise
  manifest["files_checksum"]=sha
  # Retention never deletes existing files during creation. All historical archives stay preserved.
  return {"backup_id":bid,"artifact_path":str(path),"size_bytes":size,"sha256":sha,"manifest":manifest}
 finally:
  if cons=="stopped" and was_running:lifecycle(config,iid,"start")
def _artifact(iid,bid):
 idir=(BACKUP_ROOT/_safe(iid)).resolve();idir.relative_to(BACKUP_ROOT);matches=list(idir.glob(f"{_safe(bid)}.tar*"))
 if not matches:raise FileNotFoundError("backup artifact not found")
 if len(matches)>1:raise RuntimeError("multiple backup artifacts found")
 return matches[0]
def _validate_manifest(record,manifest):
 if not manifest:return
 if str(manifest.get("game_id") or "") and str(manifest.get("game_id"))!=str(record.get("game_id") or ""):raise ValueError("backup game is incompatible with this instance")
 source_runtime=str(manifest.get("runtime_id") or "");target_runtime=str(record.get("runtime_id") or "")
 if source_runtime and target_runtime and source_runtime!=target_runtime:raise ValueError("backup runtime is incompatible with this instance")
def _restore(config,cmd):
 iid=str(cmd["instance_id"]);record,root=_owned(config,iid);artifact=_artifact(iid,str(cmd.get("backup_id") or ""));was_running=status(config,iid).get("observed_state")=="running"
 if was_running:lifecycle(config,iid,"stop")
 stage=Path(tempfile.mkdtemp(prefix=f".{root.name}.restore-",dir=str(root.parent)));previous=root.with_name(root.name+".c5-previous");swapped=False
 try:
  manifest=_safe_extract(artifact,stage);_validate_manifest(record,manifest);mp=stage/MANIFEST_NAME
  if mp.exists():mp.unlink()
  if previous.exists():shutil.rmtree(previous)
  os.replace(root,previous);os.replace(stage,root);swapped=True
  if was_running:
   lifecycle(config,iid,"start")
   if status(config,iid).get("observed_state")!="running":raise RuntimeError("restored server did not return to running state")
  shutil.rmtree(previous,ignore_errors=True)
 except Exception:
  if swapped:
   try:
    if root.exists():shutil.rmtree(root,ignore_errors=True)
    if previous.exists():os.replace(previous,root)
    if was_running:
     try:lifecycle(config,iid,"start")
     except Exception:pass
   except Exception:pass
  raise
 finally:shutil.rmtree(stage,ignore_errors=True)
 return {"backup_id":str(cmd.get("backup_id")),"artifact_path":str(artifact),"size_bytes":artifact.stat().st_size,"sha256":_digest(artifact)}
def _delete(config,cmd):
 if cmd.get("reason") == "game_update_checkpoint_retention":
  raise PermissionError("game-update checkpoint retention is not supported by this Agent")
 # Scheduled/legacy deletes are disabled unless explicitly opted in.
 # Explicit customer/manual deletion keeps the existing permission workflow.
 if (str(cmd.get("reason") or "").strip().lower() not in {"manual", "customer"}
     and os.environ.get("DSM_BACKUP_ALLOW_AUTOMATIC_DELETION","").strip()!="1"):
  raise ValueError("automatic backup deletion is disabled")
 iid=str(cmd["instance_id"]);_owned(config,iid);bid=str(cmd.get("backup_id") or "")
 try:artifact=_artifact(iid,bid)
 except FileNotFoundError:return {"backup_id":bid,"artifact_path":None,"already_absent":True}
 replacement=(cmd.get("policy") or {}).get("retention_replacement")
 if replacement is not None:
  if (not isinstance(replacement,dict) or not isinstance(replacement.get("backup_id"),str)
      or not replacement["backup_id"] or replacement["backup_id"]==bid):
   raise PermissionError("backup retention replacement identity invalid")
  successor=_artifact(iid,replacement.get("backup_id"))
  size=replacement.get("size_bytes")
  if (successor==artifact or successor.is_symlink() or not successor.is_file() or successor.resolve().parent!=artifact.parent.resolve()
      or type(size) is not int or size<=0 or successor.stat().st_size!=size
      or _digest(successor)!=replacement.get("sha256")):
   raise PermissionError("backup retention replacement integrity mismatch")
  _validate_archive_payload(successor)
 artifact.unlink();return {"backup_id":bid,"artifact_path":str(artifact),"already_absent":False}

def _validate_archive_payload(path):
 # Match the Linux retention gate: verify readable instance payload without
 # extracting it or touching either the live instance or the old backup.
 found=False
 with tarfile.open(path,"r:*") as archive:
  for member in archive:
   posix=PurePosixPath(member.name);windows=PureWindowsPath(member.name)
   if (member.issym() or member.islnk() or member.isdev()
       or posix.is_absolute() or windows.anchor or ".." in posix.parts or ".." in windows.parts):
    raise ValueError("backup contains unsafe entries")
   if member.name==MANIFEST_NAME or not member.isfile():continue
   stream=archive.extractfile(member)
   if stream is None:raise ValueError("backup contains unreadable file")
   found=True
   with stream:
    while stream.read(1024*1024):pass
 if not found:raise ValueError("backup contains no instance files")
def apply_backup_commands(config:dict[str,Any],commands:list[dict[str,Any]])->list[dict[str,Any]]:
 reports=[]
 for cmd in commands[:20]:
  cid=_safe(cmd.get("command_id"));path=RESULT_ROOT/f"{cid}.json"
  try:previous=json.loads(path.read_text()) if path.exists() else {}
  except Exception:previous={}
  if previous.get("status") in {"completed","failed"}:reports.append(previous);continue
  started=_now();_write(path,{"command_id":cid,"status":"running","started_at":started})
  try:
   action=str(cmd.get("action") or "create");detail=_create(config,cmd) if action=="create" else _restore(config,cmd) if action=="restore" else _delete(config,cmd) if action=="delete" else (_ for _ in ()).throw(ValueError("unsupported backup action"));report={"command_id":cid,"instance_id":cmd.get("instance_id"),"action":action,"status":"completed","started_at":started,"completed_at":_now(),**detail}
  except Exception as exc:report={"command_id":cid,"instance_id":cmd.get("instance_id"),"action":cmd.get("action"),"status":"failed","started_at":started,"completed_at":_now(),"last_error":str(exc)[:2000]}
  _write(path,report);reports.append(report)
 return reports
def backup_state():
 out=[]
 for p in sorted(RESULT_ROOT.glob("*.json")) if RESULT_ROOT.exists() else []:
  try:v=json.loads(p.read_text(encoding="utf-8"))
  except Exception:continue
  if isinstance(v,dict):out.append(v)
 return out[-500:]
__all__=["apply_backup_commands","backup_state"]
