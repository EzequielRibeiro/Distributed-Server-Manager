#!/usr/bin/env python3
"""Provider/game-neutral YARA-X gate for Universal Content."""
from __future__ import annotations
import json,os,shutil,stat,subprocess,tempfile,time
from pathlib import Path
from typing import Any
try:
 from runtime_events import emit_runtime_event
except ModuleNotFoundError:
 emit_runtime_event=None
try:
 from security_yarax import managed_binary as _managed_yarax_binary, status as _managed_engine_status
except ModuleNotFoundError:
 _managed_yarax_binary=lambda:None
 _managed_engine_status=lambda:{}
try:
 from security_yarax_rules import managed_rules_path as _managed_yarax_rules_path, status as _managed_rules_status
except ModuleNotFoundError:
 _managed_yarax_rules_path=lambda:None
 _managed_rules_status=lambda:{}

STATE_ROOT=Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR",Path("/var/lib/capivara-agent")))
LEGACY_RULES_PATH=Path("/etc/capivara-agent-security/yara-rules")
try:SCAN_TIMEOUT=max(5,min(int(os.environ.get("CAPIVARA_YARAX_TIMEOUT_SECONDS","120")),900))
except (TypeError,ValueError):SCAN_TIMEOUT=120
_BLOCK_TAGS={"block","blocked","malware","critical","deny"}

class ContentSecurityError(RuntimeError):pass
class ContentSecurityRejected(ContentSecurityError):
 def __init__(self,verdict:dict[str,Any]):self.verdict=verdict;super().__init__(str(verdict.get("reason") or verdict.get("security_state") or "content security rejected"))

def _binary()->str|None:
 configured=str(os.environ.get("CAPIVARA_YARAX_BIN") or "").strip()
 if configured:
  path=Path(configured)
  return str(path) if path.is_file() else None
 managed=_managed_yarax_binary()
 if managed:return managed
 managed_status=_managed_engine_status()
 if str(managed_status.get("state") or "")=="error":return None
 return shutil.which("yr")

def _rules_path()->Path:
 configured=str(os.environ.get("CAPIVARA_YARAX_RULES_PATH") or "").strip()
 if configured:return Path(configured)
 managed=_managed_yarax_rules_path()
 if managed:return Path(managed)
 managed_status=_managed_rules_status()
 if str(managed_status.get("state") or "")=="error":
  return STATE_ROOT/"security"/"yara-x"/"rulesets"/".invalid-managed-ruleset"
 return LEGACY_RULES_PATH

def _rule_files(path:Path|None=None)->list[Path]:
 path=path or _rules_path()
 if path.is_symlink():return []
 if path.is_file():return [path] if path.suffix.lower() in {".yar",".yara"} else []
 if not path.is_dir():return []
 return sorted(p for p in path.rglob("*") if p.is_file() and not p.is_symlink() and p.suffix.lower() in {".yar",".yara"})[:10000]

def scanner_status()->dict[str,Any]:
 engine_override=str(os.environ.get("CAPIVARA_YARAX_BIN") or "").strip()
 rules_override=str(os.environ.get("CAPIVARA_YARAX_RULES_PATH") or "").strip()
 engine_candidate_status=_managed_engine_status() if not engine_override else {}
 rules_candidate_status=_managed_rules_status() if not rules_override else {}
 managed_binary=_managed_yarax_binary() if not engine_override else None
 managed_rules=_managed_yarax_rules_path() if not rules_override else None
 binary=_binary();rules_path=_rules_path();rules=_rule_files(rules_path);ready=bool(binary and rules)
 engine_managed=bool(not engine_override and (managed_binary or str(engine_candidate_status.get("state") or "")=="error"))
 rules_managed=bool(not rules_override and (managed_rules or str(rules_candidate_status.get("state") or "")=="error"))
 engine_status=engine_candidate_status if engine_managed else {}
 rules_status=rules_candidate_status if rules_managed else {}
 engine_state=str(engine_status.get("state") or ("ready" if binary else "missing"))
 rules_state=str(rules_status.get("state") or ("ready" if rules else "missing"))
 state="ready" if ready else "missing_rules" if binary else "missing_engine"
 if engine_state=="error":state="engine_error"
 elif rules_state=="error":state="rules_error"
 last_error=None
 if engine_state=="error":last_error=str(engine_status.get("error") or "YARA-X engine validation failed")[:1000]
 elif rules_state=="error":last_error=str(rules_status.get("error") or "YARA-X ruleset validation failed")[:1000]
 elif not binary:last_error="YARA-X engine is unavailable"
 elif not rules:last_error="YARA-X rules are unavailable"
 return {
  "engine":"yara-x","enforced":True,"ready":ready,"state":state,
  "engine_state":engine_state,"engine_version":engine_status.get("installed_version") or engine_status.get("observed_version"),
  "engine_pinned_version":engine_status.get("pinned_version"),"engine_path":str(binary) if binary else None,
  "engine_managed":engine_managed,"engine_error":engine_status.get("error"),
  "rules_state":rules_state,"rules_count":len(rules),"rules_path":str(rules_path),
  "ruleset_version":rules_status.get("ruleset_version"),"ruleset_pinned_version":rules_status.get("pinned_ruleset_version"),
  "ruleset_sha256":rules_status.get("sha256"),"ruleset_expected_sha256":rules_status.get("expected_sha256"),
  "ruleset_checksum_valid":rules_status.get("checksum_valid"),"rules_managed":rules_managed,"last_error":last_error,
 }

def _verdict(state:str,*,reason:str|None=None,matches:list[dict[str,Any]]|None=None)->dict[str,Any]:
 return {"security_state":state,"engine":"yara-x","policy_version":1,"reason":reason,"matches":list(matches or [])[:200]}

def _safe_context(context:dict[str,Any]|None)->dict[str,Any]:
 value=context if isinstance(context,dict) else {}
 return {
  "agent_id":str(value.get("agent_id") or "").strip(),
  "instance_id":str(value.get("instance_id") or "").strip(),
  "content_id":str(value.get("content_id") or "").strip()[:191],
  "provider":str(value.get("provider") or "").strip().lower()[:64],
  "game_id":str(value.get("game_id") or "").strip().lower()[:64],
 }

def _emit_scan(context:dict[str,Any]|None,event_type:str,*,result:str|None=None,duration_ms:int|None=None,matches:list[dict[str,Any]]|None=None,error:str|None=None,target_kind:str|None=None)->None:
 if emit_runtime_event is None:return
 ctx=_safe_context(context)
 if not ctx["agent_id"]:return
 status=scanner_status()
 data={
  "content_id":ctx["content_id"] or None,"provider":ctx["provider"] or None,"game_id":ctx["game_id"] or None,
  "result":result,"duration_ms":duration_ms,"target_kind":target_kind,
  "engine_version":status.get("engine_version"),"ruleset_version":status.get("ruleset_version"),
  "rules_count":status.get("rules_count"),"matches":list(matches or [])[:50],"error":str(error or "")[:1000] or None,
 }
 severity="critical" if result=="blocked" else "warning" if result in {"suspicious","scan_failed"} else "info"
 try:
  emit_runtime_event(STATE_ROOT,event_type,instance_id=ctx["instance_id"],agent_id=ctx["agent_id"],data=data,severity=severity)
 except Exception:
  pass


def _metadata_object(value:Any)->dict[str,Any]:
 if isinstance(value,dict):return {str(k):v for k,v in value.items()}
 result={}
 if isinstance(value,list):
  for item in value:
   if isinstance(item,dict):
    key=str(item.get("identifier") or item.get("name") or "").strip()
    if key:result[key]=item.get("value")
   elif isinstance(item,(list,tuple)) and len(item)==2:
    result[str(item[0])]=item[1]
 return result

def _safe_metadata_text(value:Any,limit:int=191)->str|None:
 text=str(value or "").replace("\x00"," ").replace("\r"," ").replace("\n"," ").strip()
 return text[:limit] or None

def _relative_match_path(raw:Any,target:Path)->str:
 candidate=Path(str(raw or target))
 try:resolved=candidate.resolve()
 except OSError:resolved=candidate
 if target.is_dir():
  try:relative=resolved.relative_to(target)
  except (OSError,ValueError):relative=Path(candidate.name or "unknown")
 else:relative=Path(target.name)
 text=relative.as_posix().lstrip("/")
 if not text or text=="." or text==".." or text.startswith("../"):text=Path(candidate.name or target.name or "unknown").name
 return text[:1024]

def _safe_rule_match(item:dict[str,Any],rule:dict[str,Any],target:Path)->dict[str,Any]:
 tags=[str(v).strip().lower()[:64] for v in rule.get("tags") or [] if str(v).strip()][:20]
 metadata=_metadata_object(rule.get("meta") if rule.get("meta") is not None else rule.get("metadata"))
 rule_id=_safe_metadata_text(rule.get("identifier")) or "unknown"
 description=_safe_metadata_text(metadata.get("description"),500)
 threat_name=_safe_metadata_text(metadata.get("threat_name") or metadata.get("malware_name") or metadata.get("threat"),191)
 malware_family=_safe_metadata_text(metadata.get("malware_family") or metadata.get("family"),191)
 category=_safe_metadata_text(metadata.get("threat_category") or metadata.get("category") or metadata.get("type"),128)
 if not category:
  category=next((tag for tag in tags if tag not in _BLOCK_TAGS),None)
 relative_path=_relative_match_path(item.get("path"),target)
 return {
  "rule":rule_id,
  "tags":tags,
  "file_name":Path(relative_path).name[:255],
  "relative_path":relative_path,
  "detection_name":threat_name or description or rule_id,
  "threat_name":threat_name,
  "malware_family":malware_family,
  "category":category,
  "description":description,
 }

def _validate_target_tree(target:Path)->str|None:
 if target.is_symlink():return "content scan target is a symbolic link"
 if target.is_file():return None
 if not target.is_dir():return "content scan target is not a regular file or directory"
 count=0;total=0
 for current,dirs,files in os.walk(target,followlinks=False):
  current_path=Path(current)
  for name in dirs:
   candidate=current_path/name
   if candidate.is_symlink():return "content scan tree contains a symbolic link"
  for name in files:
   candidate=current_path/name
   try:mode=candidate.lstat().st_mode
   except OSError:return "content scan tree cannot be inspected"
   if not stat.S_ISREG(mode):return "content scan tree contains a non-regular file"
   count+=1;total+=candidate.stat().st_size
   if count>100000 or total>128*1024*1024*1024:return "content scan tree exceeds safety limits"
 return None


def _managed_alias_eligible(path:Path,record:dict[str,Any]|None,context:dict[str,Any]|None)->bool:
 """Only previously applied, clean, local DayZ Workshop content is eligible."""
 if not isinstance(record,dict):return False
 ctx=_safe_context(context);cid=ctx["content_id"];iid=ctx["instance_id"]
 prefix="steam-workshop:"
 number=cid.removeprefix(prefix)
 if (ctx["game_id"]!="dayz" or ctx["provider"]!="steam-workshop"
     or not cid.startswith(prefix) or not number.isascii() or not number.isdigit()
     or record.get("instance_id")!=iid or record.get("content_id")!=cid
     or record.get("game_id")!="dayz" or record.get("provider")!="steam-workshop"
     or record.get("content_type")!="workshop" or record.get("target")!="workshop/"+cid
     or str(record.get("managed_path") or "")!=str(path)
     or record.get("applied_security_state",record.get("security_state"))!="clean"
     or not record.get("installed_version") or not record.get("applied_checksum")
     or type(record.get("applied_revision")) is not int or record["applied_revision"]<=0):
  return False
 try:
  from instance_runtime import get_instance
  instance=get_instance(iid)
  if (not isinstance(instance,dict) or not ctx["agent_id"]
      or instance.get("agent_id")!=ctx["agent_id"] or instance.get("instance_id")!=iid
      or instance.get("game_id")!="dayz"):return False
  root=Path(str(instance.get("instance_state_root") or ""))
  return bool(root.is_absolute() and root.resolve(strict=True)==root
      and root.is_dir() and path==root/"content"/"workshop"/cid
      and path.resolve(strict=True)==path and path.is_dir()
      and (path/"addons").is_symlink())
 except (OSError,ValueError,RuntimeError,ImportError):
  return False

def _managed_alias_snapshot(target:Path)->tuple[dict[str,tuple],list[str]]:
 """Enumerate real files, never traverse the single verified DSM alias.

 The scanner receives all physical paths, not a recursive walk that might
 follow a link. Compare identities before and after scanning; reject missing
 per-file scan receipts. This is not a replacement for runtime isolation.
 """
 if target.resolve(strict=True)!=target or not stat.S_ISDIR(target.lstat().st_mode):
  raise ValueError("unsafe managed scan root")
 root_info=target.lstat();snapshot={};files=[];total=0;alias_seen=False
 def metadata(path,info):
  return (info.st_dev,info.st_ino,info.st_mode,info.st_uid,info.st_gid,
          info.st_nlink,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
 def walk_error(error):
  raise error
 for current,dirs,names in os.walk(target,followlinks=False,onerror=walk_error):
  base=Path(current);info=base.lstat()
  if not stat.S_ISDIR(info.st_mode) or info.st_dev!=root_info.st_dev:
   raise ValueError("unsafe directory in managed scan tree")
  snapshot[str(base)]=metadata(base,info)
  for name in list(dirs)+names:
   item=base/name;info=item.lstat()
   if info.st_dev!=root_info.st_dev:raise ValueError("cross-device managed scan entry")
   if stat.S_ISLNK(info.st_mode):
    # This compatibility alias is root-created by the privileged DSM
    # materializer; archive/source scans never receive this allowance.
    if (item!=target/"addons" or info.st_uid!=0 or os.readlink(item)!="Addons"
        or not stat.S_ISDIR((target/"Addons").lstat().st_mode)
        or (target/"Addons").lstat().st_dev!=root_info.st_dev
        or any(p.name.casefold()=="addons" and p.name not in {"addons","Addons"}
               for p in target.iterdir())):
     raise ValueError("content scan tree contains an unapproved symbolic link")
    alias_seen=True
    snapshot[str(item)]=metadata(item,info)+("Addons",)
    if name in dirs:dirs.remove(name)
   elif stat.S_ISDIR(info.st_mode) and name in dirs:
    continue
   elif stat.S_ISREG(info.st_mode) and name in names:
    raw=str(item)
    if raw!=raw.strip() or any(ord(c)<32 or ord(c)==127 for c in raw):
     raise ValueError("unsafe file name in managed scan list")
    raw.encode("utf-8",errors="strict")
    if not os.access(item,os.R_OK):raise OSError("managed scan file is unreadable")
    total+=info.st_size;files.append(raw);snapshot[raw]=metadata(item,info)
   else:
    raise ValueError("content scan tree contains a non-regular file")
   if len(snapshot)+len(dirs)>200000 or len(files)>100000 or total>128*1024*1024*1024:
    raise ValueError("content scan tree exceeds safety limits")
 if not alias_seen or not files:raise ValueError("managed alias or physical payload is unavailable")
 return snapshot,sorted(files)


def scan_content(path:Path|str,context:dict[str,Any]|None=None,*,managed_record:dict[str,Any]|None=None)->dict[str,Any]:
 started=time.monotonic();original=Path(path);target_kind="directory" if original.is_dir() else "file"
 _emit_scan(context,"YARAX_SCAN_STARTED",target_kind=target_kind)
 def finish(verdict:dict[str,Any])->dict[str,Any]:
  elapsed=max(0,int((time.monotonic()-started)*1000));state=str(verdict.get("security_state") or "scan_failed")
  event_type="YARAX_SCAN_FAILED" if state=="scan_failed" else "YARAX_SCAN_COMPLETED"
  _emit_scan(context,event_type,result=state,duration_ms=elapsed,matches=verdict.get("matches") or [],error=verdict.get("reason"),target_kind=target_kind)
  verdict["duration_ms"]=elapsed
  status=scanner_status();verdict["engine_version"]=status.get("engine_version");verdict["ruleset_version"]=status.get("ruleset_version")
  return verdict
 if original.is_symlink():return finish(_verdict("blocked",reason="content scan target is a symbolic link"))
 target=original.resolve();binary=_binary();rules_path=_rules_path();rules=_rule_files(rules_path)
 if not target.exists():return finish(_verdict("scan_failed",reason="content scan target is unavailable"))
 managed=_managed_alias_eligible(original,managed_record,context)
 snapshot=None;scan_files=[]
 if managed:
  try:snapshot,scan_files=_managed_alias_snapshot(target)
  except ValueError as exc:return finish(_verdict("blocked",reason=str(exc)))
  except OSError as exc:return finish(_verdict("scan_failed",reason=f"managed content inspection failed: {exc}"))
 else:
  unsafe=_validate_target_tree(target)
  if unsafe:return finish(_verdict("blocked",reason=unsafe))
 if not binary:return finish(_verdict("scan_failed",reason="YARA-X engine is unavailable"))
 if not rules:return finish(_verdict("scan_failed",reason="YARA-X rules are unavailable"))
 args=[binary,"scan","--output-format=ndjson","-m","-g","--timeout",str(SCAN_TIMEOUT)]
 try:
  if managed:
   # YARA-X 1.20.0 supports a file-backed --scan-list and emits an
   # NDJSON result even for files without matches. No link is sent to it.
   with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",prefix="dsm-yarax-",suffix=".list") as listing:
    listing.write("\n".join(scan_files)+"\n");listing.flush()
    completed=subprocess.run([*args,"--scan-list",str(rules_path),listing.name],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=SCAN_TIMEOUT+5,check=False)
   if _managed_alias_snapshot(target)!=(snapshot,scan_files):
    return finish(_verdict("scan_failed",reason="managed scan tree changed during verification"))
  else:
   if target.is_dir():args.append("--recursive")
   args.extend((str(rules_path),str(target)))
   completed=subprocess.run(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=SCAN_TIMEOUT+5,check=False)
 except (OSError,ValueError,subprocess.TimeoutExpired) as exc:return finish(_verdict("scan_failed",reason=f"YARA-X scan failed: {exc}"))
 if completed.returncode!=0:return finish(_verdict("scan_failed",reason=(completed.stderr or completed.stdout or f"YARA-X exited with {completed.returncode}")[-1000:]))
 matches=[];blocked=False;covered=set();expected=set(scan_files)
 for line in (completed.stdout or "").splitlines():
  if not line.strip():continue
  try:item=json.loads(line)
  except json.JSONDecodeError:return finish(_verdict("scan_failed",reason="YARA-X returned invalid NDJSON"))
  if managed:
   if (not isinstance(item,dict) or not isinstance(item.get("path"),str)
       or item["path"] not in expected or item["path"] in covered
       or not isinstance(item.get("rules"),list)
       or any(not isinstance(rule,dict) for rule in item["rules"])):
    return finish(_verdict("scan_failed",reason="invalid managed scan file receipt"))
   covered.add(item["path"])
  if not isinstance(item,dict):continue
  for rule in item.get("rules") or []:
   if not isinstance(rule,dict):continue
   match=_safe_rule_match(item,rule,target);tags=match["tags"]
   blocked=blocked or bool(_BLOCK_TAGS.intersection(tags));matches.append(match)
 if matches:return finish(_verdict("blocked" if blocked else "suspicious",reason="YARA-X matched content",matches=matches))
 if managed and covered!=expected:return finish(_verdict("scan_failed",reason="incomplete managed scan file coverage"))
 return finish(_verdict("clean"))

def require_clean(path:Path|str,context:dict[str,Any]|None=None,*,managed_record:dict[str,Any]|None=None)->dict[str,Any]:
 result=scan_content(path,context=context,managed_record=managed_record) if managed_record is not None else scan_content(path,context=context)
 if result["security_state"]!="clean":raise ContentSecurityRejected(result)
 return result

__all__=["ContentSecurityError","ContentSecurityRejected","require_clean","scan_content","scanner_status"]
