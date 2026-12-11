"""Agent-owned safe file manager for Windows game-server instances."""
from __future__ import annotations
import base64,io,json,os,shutil,stat,tarfile,tempfile,zipfile
from datetime import datetime,timezone
from pathlib import Path
from typing import Any
import instance_runtime
from server_settings_surface import observed_surface
from content_security import require_clean
PROGRAM_DATA=Path(os.environ.get("PROGRAMDATA",r"C:\ProgramData"));STATE_DIR=Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR",PROGRAM_DATA/"CapivaraAgent"/"state"));RESULT_DIR=STATE_DIR/"file-results";HISTORY_DIR=STATE_DIR/"file-history"
MAX_TRANSFER_BYTES=16*1024*1024;MAX_ARCHIVE_MEMBERS=10000
EDITABLE_SUFFIXES={".txt",".cfg",".conf",".config",".ini",".json",".properties",".toml",".xml",".yaml",".yml",".log",".md",".csv"}
def _now():return datetime.now(timezone.utc).isoformat().replace("+00:00","Z")
def _safe_id(value,label):
 value=str(value or "").strip()
 if not value or len(value)>191 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in value):raise ValueError(f"invalid {label}")
 return value
def _state(root,command_id):return root/f"{_safe_id(command_id,'command_id')}.json"
def _read(path):
 try:v=json.loads(path.read_text(encoding="utf-8"))
 except (OSError,ValueError):return None
 return v if isinstance(v,dict) else None
def _write(path,payload):
 path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_name(f".{path.name}.{os.getpid()}.tmp");tmp.write_text(json.dumps(payload,indent=2,sort_keys=True)+"\n",encoding="utf-8");os.replace(tmp,path)
def _owned(config,instance_id):
 record=instance_runtime.get_instance(_safe_id(instance_id,"instance_id"))
 if not isinstance(record,dict):raise LookupError("instance not found")
 if str(record.get("agent_id") or "")!=str(config.get("agent_id") or ""):raise PermissionError("instance belongs to another Agent")
 return record
def _root(record):
 raw=record.get("files_root") or record.get("configuration_root") or record.get("working_directory") or record.get("path");root=Path(str(raw or ""))
 if not root.is_absolute() or not root.is_dir() or root.is_symlink():raise RuntimeError("instance customer files root is unavailable")
 return root.resolve()
def _relative(value):
 raw=str(value or ".").replace("\\","/");p=Path(raw)
 if p.is_absolute() or ".." in p.parts:raise ValueError("invalid instance file path")
 return Path(*[x for x in p.parts if x not in {"","."}])
def _resolve(root,value,missing=False):
 rel=_relative(value);cur=root
 for part in rel.parts:
  cur=cur/part
  if cur.is_symlink():raise ValueError("symbolic links are not allowed")
 p=(root/rel).resolve(strict=False);p.relative_to(root)
 if not missing and not p.exists():raise FileNotFoundError(rel.as_posix())
 return p
def _sets(raw):return {str(x).strip().strip("/\\").lower() for x in raw if str(x).strip()} if isinstance(raw,list) else set()
def _under(rel,roots):
 text=rel.as_posix().lower();return any(text==r or text.startswith(r.rstrip("/")+"/") for r in roots)
def _guard(rel,policy,mutation=False,upload=False):
 fp=policy.get("file_policy") if isinstance(policy.get("file_policy"),dict) else {};cp=policy.get("content_policy") if isinstance(policy.get("content_policy"),dict) else {};protected=_sets(fp.get("protected_paths"))|{".dsm","runtime"}
 if rel.parts and str(rel.parts[0]).lower() in protected:raise PermissionError("protected instance path")
 mods=_sets(fp.get("mod_paths"));plugins=_sets(fp.get("plugin_paths"));workshop=_sets(fp.get("workshop_paths"));managed=mods|plugins|workshop
 if mutation and _under(rel,managed):raise PermissionError("managed content path is UCP-owned; use the Content workspace")
 if not upload:return
 if not bool(cp.get("external_upload_allowed",True)):raise PermissionError("external uploads are not allowed by this contract")
 extensions={str(x).lower() for x in fp.get("runtime_extensions") or []}
 if rel.suffix.lower() in extensions and not _under(rel,managed) and not bool(cp.get("custom_runtime_allowed")):raise PermissionError("custom runtime artifacts are not allowed by this contract")

def _usage(root):
 total=0
 for base,dirs,files in os.walk(root,followlinks=False):
  bp=Path(base);dirs[:]=[d for d in dirs if not (bp/d).is_symlink()]
  for name in files:
   p=bp/name
   if p.is_symlink():continue
   try:total+=p.stat().st_size
   except OSError:pass
 return total
def _limit(policy):
 try:v=int(policy.get("storage_limit_bytes")) if policy.get("storage_limit_bytes") is not None else None
 except (TypeError,ValueError):v=None
 return v if v and v>0 else None
def _quota(root,policy,added,replacing=None):
 limit=_limit(policy)
 if limit is None:return
 previous=replacing.stat().st_size if replacing is not None and replacing.is_file() and not replacing.is_symlink() else 0;projected=_usage(root)-previous+max(0,int(added))
 if projected>limit:raise OSError(f"storage quota exceeded: {projected} > {limit}")
def _entry(root, path, info=None):
    """One non-following stat for metadata; never expose links or reparse points."""
    info = info if info is not None else path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return None
    directory = stat.S_ISDIR(info.st_mode)
    return {
        "name": path.name,
        "path": path.relative_to(root).as_posix(),
        "directory": directory,
        "size": None if directory else info.st_size,
        "modified_at": int(info.st_mtime),
        "editable": stat.S_ISREG(info.st_mode) and path.suffix.lower() in EDITABLE_SUFFIXES and info.st_size <= 2 * 1024 * 1024,
    }


# Bound work per paginated command; never return a misleading partial total.
_MAX_PAGED_DIRECTORY_ENTRIES = 50000


def _listing_scan_options(payload):
    if not payload or "list_version" not in payload:
        return None, None
    # Validate the entire request before any directory enumeration.
    _page_listing({"entries": []}, payload)
    options = payload.get("filters", {})
    query = options.get("query", "").strip().lower()
    extension = options.get("extension", "").strip().lower().lstrip(".")
    if not query and not extension:
        return None, _MAX_PAGED_DIRECTORY_ENTRIES
    def matches(name):
        lowered = name.lower()
        return (not query or query in lowered) and (not extension or lowered.endswith("." + extension))
    return matches, _MAX_PAGED_DIRECTORY_ENTRIES


def _scan_children(directory, virtual_names=None, *, name_matches=None, scan_limit=None):
    """Enumerate one directory, including the virtual DayZ root without readdir."""
    if virtual_names is not None:
        for name in virtual_names:
            if name_matches is not None and not name_matches(name):
                continue
            path = directory / name
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                yield path, info
        return
    with os.scandir(directory) as children:
        for index, child in enumerate(children):
            if scan_limit is not None and index >= scan_limit:
                raise ValueError("directory listing exceeds safe scan limit; organize directory before retrying")
            if name_matches is not None and not name_matches(child.name):
                continue
            try:
                info = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                # A concurrent log rotation removed this name.
                continue
            yield directory / child.name, info


def _filter_listing(entries, options):
    """Validate and apply customer listing filters before pagination."""
    if not isinstance(options, dict) or set(options) - {"query", "extension", "sort", "kind", "modified_from", "modified_before", "min_bytes", "max_bytes"}:
        raise ValueError("invalid directory listing filters")
    query = options.get("query", "")
    extension = options.get("extension", "")
    sort = options.get("sort", "name")
    kind = options.get("kind", "all")
    if not isinstance(query, str) or len(query) > 200:
        raise ValueError("invalid directory search")
    if not isinstance(extension, str) or len(extension) > 32:
        raise ValueError("invalid directory extension")
    extension = extension.strip().lower().lstrip(".")
    if extension and (not extension.isascii() or not all(c.isalnum() or c in "._-" for c in extension)):
        raise ValueError("invalid directory extension")
    if sort not in ("name", "modified", "size") or kind not in ("all", "files", "directories"):
        raise ValueError("invalid directory listing order or kind")
    # UTC epoch seconds and byte counts; reject booleans and coercion.
    bounds = {}
    for key in ("modified_from", "modified_before", "min_bytes", "max_bytes"):
        if key not in options:
            continue
        value = options[key]
        if type(value) is not int or not 0 <= value <= 9007199254740991:
            raise ValueError("invalid directory listing range")
        bounds[key] = value
    if ("modified_from" in bounds and "modified_before" in bounds
            and bounds["modified_from"] >= bounds["modified_before"]):
        raise ValueError("invalid directory modification range")
    if ("min_bytes" in bounds and "max_bytes" in bounds
            and bounds["min_bytes"] > bounds["max_bytes"]):
        raise ValueError("invalid directory size range")
    query = query.strip().lower()
    filtered = []
    for entry in entries:
        directory = entry["directory"]
        name = entry["name"]
        if kind == "files" and directory or kind == "directories" and not directory:
            continue
        if query and query not in name.lower():
            continue
        if extension and (directory or not name.lower().endswith("." + extension)):
            continue
        if "modified_from" in bounds and entry["modified_at"] < bounds["modified_from"]:
            continue
        if "modified_before" in bounds and entry["modified_at"] >= bounds["modified_before"]:
            continue
        if "min_bytes" in bounds or "max_bytes" in bounds:
            size = entry["size"]
            if directory or type(size) is not int or size < 0:
                continue
            if size < bounds.get("min_bytes", 0) or size > bounds.get("max_bytes", 9007199254740991):
                continue
        filtered.append(entry)
    def key(entry):
        directory = entry["directory"]
        name = entry["name"]
        value = 0
        if sort == "modified":
            value = -entry["modified_at"]
        elif sort == "size" and not directory:
            value = -(entry["size"] or 0)
        return (not directory, value, name.lower(), name)
    return sorted(filtered, key=key)


def _page_listing(result, payload):
    """Opt-in v1 pagination; legacy callers still receive the complete list."""
    if not payload or "list_version" not in payload:
        return result
    if type(payload["list_version"]) is not int or payload["list_version"] != 1:
        raise ValueError("unsupported directory listing version")
    offset = payload.get("offset", 0)
    limit = payload.get("limit", 100)
    if type(offset) is not int or not 0 <= offset <= 2147483647:
        raise ValueError("invalid directory listing offset")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("invalid directory listing limit")
    entries = result["entries"]
    metadata = {}
    if "filters" in payload or "range_filters" in payload:
        import hashlib
        filters = payload.get("filters", {})
        ranges = payload.get("range_filters", {})
        if not isinstance(filters, dict) or not isinstance(ranges, dict) or set(ranges) - {"modified_from", "modified_before", "min_bytes", "max_bytes"}:
            raise ValueError("invalid directory listing filters")
        entries = _filter_listing(entries, {**filters, **ranges})
        # Hash only the ordered names/types, not live file sizes or timestamps.
        # Metadata changes that reorder the selected results change this token.
        identity = [[e["name"], e["directory"]] for e in entries]
        token = hashlib.sha256(json.dumps(identity, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
        previous = payload.get("snapshot")
        if previous is not None and (not isinstance(previous, str) or len(previous) != 64
                                     or any(c not in "0123456789abcdef" for c in previous)):
            raise ValueError("invalid directory listing snapshot")
        changed = previous is not None and previous != token
        if changed:
            offset = 0
        metadata = {"filters_applied": True, "snapshot": token, "snapshot_changed": changed}
        if "range_filters" in payload:
            metadata["ranges_applied"] = True
    total = len(entries)
    offset = min(offset, ((total - 1) // limit) * limit if total else 0)
    end = min(offset + limit, total)
    return {**result, "entries": entries[offset:end], "pagination": {
        "version": 1, "offset": offset, "limit": limit, "total": total,
        "next_offset": end if end < total else None,
        "previous_offset": max(0, offset - limit) if offset else None,
        **metadata,
    }}


def _list(root, path, policy, payload=None):
    directory = _resolve(root, path)
    _guard(directory.relative_to(root), policy)
    if not directory.is_dir():
        raise ValueError("path is not a directory")
    name_matches, scan_limit = _listing_scan_options(payload)
    entries = []
    for child, info in _scan_children(directory, name_matches=name_matches, scan_limit=scan_limit):
        try:
            _guard(child.relative_to(root), policy)
        except PermissionError:
            continue
        entry = _entry(root, child, info)
        if entry is not None:
            entries.append(entry)
    if not payload or ("filters" not in payload and "range_filters" not in payload) or "list_version" not in payload:
        entries.sort(key=lambda entry: (not entry["directory"], entry["name"].lower(), entry["name"]))
    return {"path": directory.relative_to(root).as_posix() or ".", "entries": entries, "usage_bytes": None, "limit_bytes": _limit(policy)}


def _read_text(root,path,policy):
 p=_resolve(root,path);rel=p.relative_to(root);_guard(rel,policy)
 if not p.is_file() or p.suffix.lower() not in EDITABLE_SUFFIXES:raise ValueError("file is not editable text")
 if p.stat().st_size>2*1024*1024:raise ValueError("editable file is too large")
 return {"path":rel.as_posix(),"content":p.read_text(encoding="utf-8"),"size":p.stat().st_size}
def _write_text(root,path,payload,policy):
 p=_resolve(root,path,True);rel=p.relative_to(root);_guard(rel,policy,True,True);content=payload.get("content")
 if not isinstance(content,str):raise ValueError("content must be text")
 data=content.encode("utf-8")
 if len(data)>2*1024*1024 or p.suffix.lower() not in EDITABLE_SUFFIXES:raise ValueError("file is not editable text")
 if not p.parent.is_dir():raise ValueError("destination directory does not exist")
 _quota(root,policy,len(data),p);tmp=p.with_name(f".{p.name}.{os.getpid()}.tmp");tmp.write_bytes(data);os.replace(tmp,p);return {"path":rel.as_posix(),"size":len(data),"saved":True}
def _decode(payload):
 raw=payload.get("content_base64")
 if not isinstance(raw,str):raise ValueError("content_base64 is required")
 try:data=base64.b64decode(raw,validate=True)
 except Exception as exc:raise ValueError("invalid base64 upload") from exc
 if len(data)>MAX_TRANSFER_BYTES:raise ValueError("uploaded file exceeds transfer limit")
 return data
def _security_context(config,record,instance_id,content_id):
 return {"agent_id":str(config.get("agent_id") or record.get("agent_id") or ""),"instance_id":str(instance_id or record.get("instance_id") or record.get("id") or ""),"content_id":str(content_id or "")[:191],"provider":"customer-files","game_id":str(record.get("game_id") or "")}
def _upload(root,path,payload,policy,security_context=None):
 p=_resolve(root,path,True);rel=p.relative_to(root);_guard(rel,policy,True,True)
 if not p.parent.is_dir():raise ValueError("destination directory does not exist")
 data=_decode(payload);_quota(root,policy,len(data),p);tmp=p.with_name(f".{p.name}.{os.getpid()}.upload")
 try:
  tmp.write_bytes(data);verdict=require_clean(tmp,security_context);os.replace(tmp,p)
 finally:
  try:
   if tmp.exists():tmp.unlink()
  except OSError:pass
 return {"path":rel.as_posix(),"size":len(data),"uploaded":True,"security_state":str(verdict.get("security_state") or "clean")}
def _download(root,path,policy):
 p=_resolve(root,path);rel=p.relative_to(root);_guard(rel,policy)
 if not p.is_file():raise ValueError("path is not a file")
 data=p.read_bytes()
 if len(data)>MAX_TRANSFER_BYTES:raise ValueError("file exceeds transfer limit")
 return {"path":rel.as_posix(),"name":p.name,"size":len(data),"content_base64":base64.b64encode(data).decode("ascii")}
def _mkdir(root,path,policy):
 p=_resolve(root,path,True);rel=p.relative_to(root);_guard(rel,policy,True,True)
 if p.exists():raise FileExistsError(rel.as_posix())
 if not p.parent.is_dir():raise ValueError("parent directory does not exist")
 p.mkdir();return {"path":rel.as_posix(),"created":True}
def _delete(root,path,policy):
 p=_resolve(root,path);rel=p.relative_to(root);_guard(rel,policy,True)
 if p==root:raise PermissionError("instance files root cannot be deleted")
 shutil.rmtree(p) if p.is_dir() else p.unlink();return {"path":rel.as_posix(),"deleted":True}
def _move(root,source,target,policy):
 s=_resolve(root,source);t=_resolve(root,target,True);sr=s.relative_to(root);tr=t.relative_to(root);_guard(sr,policy,True);_guard(tr,policy,True,True)
 if s==root or t==root or t.exists():raise ValueError("invalid move target")
 if not t.parent.is_dir():raise ValueError("target parent does not exist")
 shutil.move(str(s),str(t));return {"from":sr.as_posix(),"to":tr.as_posix(),"moved":True}
def _archive(data,name):
 lower=name.lower()
 if lower.endswith(".zip"):
  a=zipfile.ZipFile(io.BytesIO(data),"r");infos=a.infolist()
  if len(infos)>MAX_ARCHIVE_MEMBERS:a.close();raise ValueError("archive has too many entries")
  def it():
   for i in infos:
    if ((i.external_attr>>16)&0o170000)==0o120000:raise ValueError("archive symbolic links are not allowed")
    yield i.filename,i.file_size,i.is_dir(),lambda x=i:a.open(x,"r")
  return a,it()
 if lower.endswith((".tar",".tar.gz",".tgz")):
  a=tarfile.open(fileobj=io.BytesIO(data),mode="r:gz" if lower.endswith((".tar.gz",".tgz")) else "r:");infos=a.getmembers()
  if len(infos)>MAX_ARCHIVE_MEMBERS:a.close();raise ValueError("archive has too many entries")
  def it():
   for i in infos:
    if i.issym() or i.islnk() or i.isdev():raise ValueError("archive links/devices are not allowed")
    yield i.name,i.size,i.isdir(),lambda x=i:a.extractfile(x)
  return a,it()
 raise ValueError("unsupported archive type")
def _extract(root,archive_value,target_value,policy,security_context=None):
 ap=_resolve(root,archive_value);ar=ap.relative_to(root);_guard(ar,policy);target=_resolve(root,target_value or ap.parent.relative_to(root),True);_guard(target.relative_to(root),policy,True,True)
 if target.exists() and not target.is_dir():raise ValueError("extract target is not a directory")
 data=ap.read_bytes()
 if len(data)>MAX_TRANSFER_BYTES:raise ValueError("archive exceeds transfer limit")
 archive_verdict=require_clean(ap,security_context);archive,members=_archive(data,ap.name);planned=[];total=0
 try:
  with tempfile.TemporaryDirectory(prefix=".capivara-extract-",dir=str(target.parent)) as staging_raw:
   staging=Path(staging_raw).resolve()
   for raw,size,directory,opener in members:
    relm=_relative(raw);dest=(target/relm).resolve(strict=False);dest.relative_to(root);rel=dest.relative_to(root);_guard(rel,policy,True,True);staged=(staging/relm).resolve(strict=False);staged.relative_to(staging);total+=max(0,int(size or 0));planned.append((dest,staged,directory,opener))
   _quota(root,policy,total)
   for _dest,staged,directory,opener in planned:
    if directory:staged.mkdir(parents=True,exist_ok=True);continue
    staged.parent.mkdir(parents=True,exist_ok=True);h=opener()
    if h is None:continue
    with h,staged.open("wb") as out:shutil.copyfileobj(h,out,length=1024*1024)
   expanded_verdict=require_clean(staging,security_context)
   if not target.exists():target.mkdir()
   for dest,staged,directory,_opener in planned:
    if directory:dest.mkdir(parents=True,exist_ok=True);continue
    dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(staged,dest)
 finally:archive.close()
 return {"archive":ar.as_posix(),"target":target.relative_to(root).as_posix(),"entries":len(planned),"expanded_bytes":total,"extracted":True,"security_state":str(expanded_verdict.get("security_state") or "clean"),"archive_security_state":str(archive_verdict.get("security_state") or "clean")}
def execute(config,command):
 instance_id=str(command.get("instance_id") or "");record=_owned(config,instance_id);root=_root(record);policy=command.get("policy") if isinstance(command.get("policy"),dict) else {};action=str(command.get("action") or "").lower();path=command.get("path");target=command.get("target_path");payload=command.get("payload") if isinstance(command.get("payload"),dict) else {};security_context=_security_context(config,record,instance_id,str(path or action))
 if action=="settings_surface":
  declaration=record.get("catalog_server_settings") if isinstance(record.get("catalog_server_settings"),dict) else {};supplied=payload.get("declaration") if isinstance(payload.get("declaration"),dict) else {};surface_spec=dict(record)
  if isinstance(supplied.get("fields"),dict) and supplied.get("fields"):surface_spec["catalog_server_settings"]=supplied
  elif not isinstance(declaration.get("fields"),dict) or not declaration.get("fields"):surface_spec["catalog_server_settings"]=supplied
  return observed_surface(surface_spec)
 if action=="list":return _page_listing(_list(root,path,policy,payload),payload)
 if action=="usage":return {"usage_bytes":_usage(root),"limit_bytes":_limit(policy)}
 if action=="read_text":return _read_text(root,path,policy)
 if action=="write_text":return _write_text(root,path,payload,policy)
 if action=="download":return _download(root,path,policy)
 if action=="upload":return _upload(root,path,payload,policy,security_context)
 if action=="mkdir":return _mkdir(root,path,policy)
 if action=="delete":return _delete(root,path,policy)
 if action in {"rename","move"}:return _move(root,path,target,policy)
 if action=="extract":return _extract(root,path,target,policy,security_context)
 raise ValueError("unsupported instance file action")
def handle_command(config,command):
 cid=_safe_id(command.get("command_id"),"command_id");history=_state(HISTORY_DIR,cid);previous=_read(history)
 if previous is not None:_write(_state(RESULT_DIR,cid),previous);return previous
 iid=str(command.get("instance_id") or "");action=str(command.get("action") or "")
 try:report={"command_id":cid,"instance_id":iid,"action":action,"status":"completed","result":execute(config,command),"generated_at":_now()}
 except Exception as exc:report={"command_id":cid,"instance_id":iid or None,"action":action or None,"status":"failed","error":str(exc)[:4000],"generated_at":_now()}
 _write(history,report);_write(_state(RESULT_DIR,cid),report);return report
def read_result():
 try:paths=sorted(RESULT_DIR.glob("*.json"))
 except OSError:paths=[]
 for p in paths:
  v=_read(p)
  if v:return v
 return None
def clear_result(command_id):
 try:_state(RESULT_DIR,command_id).unlink()
 except FileNotFoundError:pass
__all__=["clear_result","execute","handle_command","read_result"]
