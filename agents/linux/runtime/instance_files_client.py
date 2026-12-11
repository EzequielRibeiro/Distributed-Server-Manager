#!/usr/bin/env python3
"""Agent-owned safe file manager for one game-server instance.

All paths are resolved below the instance's customer-manageable files root.
Symlinks, traversal, protected runtime paths and content-policy bypasses are
rejected on the Agent even when a request came from an authenticated Controller.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shutil
import stat
import tarfile
import tempfile
from typing import Any
import zipfile

import instance_runtime
from dayz_customer_files_policy import DAYZ_CUSTOMER_FILE_DIRS, DAYZ_MANAGED_CONTENT_DIRS
from server_settings_surface import observed_surface
from content_security import require_clean

STATE_DIR = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent"))
RESULT_DIR = STATE_DIR / "file-results"
HISTORY_DIR = STATE_DIR / "file-history"
MAX_TRANSFER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 10000
EDITABLE_SUFFIXES = {".txt", ".cfg", ".conf", ".config", ".ini", ".json", ".properties", ".toml", ".xml", ".yaml", ".yml", ".log", ".md", ".csv"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_id(value: Any, label: str) -> str:
    value = str(value or "").strip()
    if not value or len(value) > 191 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in value):
        raise ValueError(f"invalid {label}")
    return value


def _state_path(root: Path, command_id: str) -> Path:
    return root / f"{_safe_id(command_id, 'command_id')}.json"


def _read(path: Path):
    try: value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError): return None
    return value if isinstance(value, dict) else None


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def _owned(config: dict[str, Any], instance_id: str) -> dict[str, Any]:
    record = instance_runtime.get_instance(_safe_id(instance_id, "instance_id"))
    if not isinstance(record, dict):
        raise LookupError("instance not found")
    if str(record.get("agent_id") or "") != str(config.get("agent_id") or ""):
        raise PermissionError("instance belongs to another Agent")
    return record


def _files_root(record: dict[str, Any]) -> Path:
    raw = record.get("files_root") or record.get("configuration_root") or record.get("working_directory") or record.get("path")
    root = Path(str(raw or ""))
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise RuntimeError("instance customer files root is unavailable")
    return root.resolve()


def _relative(value: Any) -> Path:
    raw = str(value or ".").replace("\\", "/")
    value = Path(raw)
    if value.is_absolute() or ".." in value.parts:
        raise ValueError("invalid instance file path")
    return Path(*[part for part in value.parts if part not in {"", "."}])


def _resolve(root: Path, value: Any, *, missing: bool = False) -> Path:
    relative = _relative(value)
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("symbolic links are not allowed")
    candidate = (root / relative).resolve(strict=False)
    candidate.relative_to(root)
    if not missing:
        # pathlib.exists() may turn EACCES into False (Python-version
        # dependent), obscuring a reparable permission denial as ENOENT.
        try:
            candidate.stat()
        except FileNotFoundError:
            raise FileNotFoundError(relative.as_posix()) from None
    return candidate


def _policy(command: dict[str, Any]) -> dict[str, Any]:
    value = command.get("policy")
    return value if isinstance(value, dict) else {}


def _parts_set(raw: Any) -> set[str]:
    if not isinstance(raw, list): return set()
    return {str(item).strip().strip("/\\").lower() for item in raw if str(item).strip()}


def _path_under(relative: Path, roots: set[str]) -> bool:
    text = relative.as_posix().lower()
    return any(text == root or text.startswith(root.rstrip("/") + "/") for root in roots)


def _guard_path_policy(relative: Path, policy: dict[str, Any], *, mutation: bool = False, upload: bool = False) -> None:
    file_policy = policy.get("file_policy") if isinstance(policy.get("file_policy"), dict) else {}
    content = policy.get("content_policy") if isinstance(policy.get("content_policy"), dict) else {}
    if policy.get("_restricted_dayz_root"):
        if not relative.parts:
            if mutation:
                raise PermissionError("physical instance root is not customer writable")
        elif relative.parts[0] not in DAYZ_CUSTOMER_FILE_DIRS:
            raise PermissionError("path is outside customer-visible DayZ directories")
        if mutation and len(relative.parts) == 1:
            raise PermissionError("customer root entries cannot be renamed or removed")
        if mutation and relative.parts and relative.parts[0] in DAYZ_MANAGED_CONTENT_DIRS:
            raise PermissionError("managed content must be changed through Content workspace")
    protected = _parts_set(file_policy.get("protected_paths")) | {".dsm", "runtime"}
    if relative.parts and str(relative.parts[0]).lower() in protected:
        raise PermissionError("protected instance path")
    mod_paths = _parts_set(file_policy.get("mod_paths"))
    plugin_paths = _parts_set(file_policy.get("plugin_paths"))
    workshop_paths = _parts_set(file_policy.get("workshop_paths"))
    managed_paths = mod_paths | plugin_paths | workshop_paths
    if mutation and _path_under(relative, managed_paths):
        raise PermissionError("managed content path is UCP-owned; use the Content workspace")
    if not upload:
        return
    if not bool(content.get("external_upload_allowed", True)):
        raise PermissionError("external uploads are not allowed by this contract")
    runtime_extensions = {str(x).lower() for x in (file_policy.get("runtime_extensions") or [])}
    if relative.suffix.lower() in runtime_extensions and not _path_under(relative, managed_paths) and not bool(content.get("custom_runtime_allowed")):
        raise PermissionError("custom runtime artifacts are not allowed by this contract")


def _usage(root: Path, policy: dict[str, Any] | None = None) -> int:
    total = 0
    # The physical DayZ root is mode 0710. Walk only explicit customer
    # directories; never walk private .dsm or assume root listing is allowed.
    starts = (
        [root / name for name in DAYZ_CUSTOMER_FILE_DIRS]
        if (policy or {}).get("_restricted_dayz_root")
        else [root]
    )
    for start in starts:
        if start.is_symlink() or not start.is_dir():
            continue
        for base, dirs, files in os.walk(start, followlinks=False):
            base_path = Path(base)
            dirs[:] = [name for name in dirs if not (base_path / name).is_symlink()]
            for name in files:
                path = base_path / name
                if path.is_symlink(): continue
                try: total += path.stat().st_size
                except OSError: pass
    return total


def _quota(policy: dict[str, Any]) -> int | None:
    value = policy.get("storage_limit_bytes")
    try: result = int(value) if value is not None else None
    except (TypeError, ValueError): result = None
    return result if result and result > 0 else None


def _ensure_quota(root: Path, policy: dict[str, Any], added: int, *, replacing: Path | None = None) -> None:
    limit = _quota(policy)
    if limit is None: return
    current = _usage(root, policy)
    previous = 0
    if replacing is not None and replacing.is_file() and not replacing.is_symlink():
        previous = replacing.stat().st_size
    projected = current - previous + max(0, int(added))
    if projected > limit:
        raise OSError(f"storage quota exceeded: {projected} > {limit}")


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


def _list(root: Path, path_value: Any, policy: dict[str, Any], payload=None) -> dict[str, Any]:
    directory = _resolve(root, path_value)
    _guard_path_policy(directory.relative_to(root), policy)
    if not directory.is_dir():
        raise ValueError("path is not a directory")
    virtual_names = DAYZ_CUSTOMER_FILE_DIRS if policy.get("_restricted_dayz_root") and directory == root else None
    name_matches, scan_limit = _listing_scan_options(payload)
    entries = []
    for child, info in _scan_children(directory, virtual_names, name_matches=name_matches, scan_limit=scan_limit):
        try:
            _guard_path_policy(child.relative_to(root), policy)
        except PermissionError:
            continue
        entry = _entry(root, child, info)
        if entry is not None:
            entries.append(entry)
    if not payload or ("filters" not in payload and "range_filters" not in payload) or "list_version" not in payload:
        entries.sort(key=lambda entry: (not entry["directory"], entry["name"].lower(), entry["name"]))
    return {"path": directory.relative_to(root).as_posix() or ".", "entries": entries, "usage_bytes": None, "limit_bytes": _quota(policy)}


def _read_text(root: Path, path_value: Any, policy: dict[str, Any]) -> dict[str, Any]:
    path = _resolve(root, path_value); rel = path.relative_to(root); _guard_path_policy(rel, policy)
    if not path.is_file() or path.suffix.lower() not in EDITABLE_SUFFIXES: raise ValueError("file is not editable text")
    if path.stat().st_size > 2 * 1024 * 1024: raise ValueError("editable file is too large")
    return {"path": rel.as_posix(), "content": path.read_text(encoding="utf-8"), "size": path.stat().st_size}


def _write_text(root: Path, path_value: Any, payload: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    path = _resolve(root, path_value, missing=True); rel = path.relative_to(root); _guard_path_policy(rel, policy, mutation=True, upload=True)
    content = payload.get("content")
    if not isinstance(content, str): raise ValueError("content must be text")
    encoded = content.encode("utf-8")
    if len(encoded) > 2 * 1024 * 1024: raise ValueError("editable file is too large")
    if path.suffix.lower() not in EDITABLE_SUFFIXES: raise ValueError("file type is not editable")
    if not path.parent.is_dir(): raise ValueError("destination directory does not exist")
    _ensure_quota(root, policy, len(encoded), replacing=path)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp"); temp.write_bytes(encoded); os.replace(temp, path)
    return {"path": rel.as_posix(), "size": len(encoded), "saved": True}


def _decode_upload(payload: dict[str, Any]) -> bytes:
    raw = payload.get("content_base64")
    if not isinstance(raw, str): raise ValueError("content_base64 is required")
    try: data = base64.b64decode(raw, validate=True)
    except Exception as exc: raise ValueError("invalid base64 upload") from exc
    if len(data) > MAX_TRANSFER_BYTES: raise ValueError("uploaded file exceeds transfer limit")
    return data


def _security_context(config: dict[str, Any], record: dict[str, Any], instance_id: str, *, content_id: str) -> dict[str, Any]:
    return {
        "agent_id": str(config.get("agent_id") or record.get("agent_id") or ""),
        "instance_id": str(instance_id or record.get("instance_id") or record.get("id") or ""),
        "content_id": str(content_id or "")[:191],
        "provider": "customer-files",
        "game_id": str(record.get("game_id") or ""),
    }


def _upload(root: Path, path_value: Any, payload: dict[str, Any], policy: dict[str, Any], *, security_context: dict[str, Any] | None = None) -> dict[str, Any]:
    path = _resolve(root, path_value, missing=True); rel = path.relative_to(root); _guard_path_policy(rel, policy, mutation=True, upload=True)
    if not path.parent.is_dir(): raise ValueError("destination directory does not exist")
    data = _decode_upload(payload); _ensure_quota(root, policy, len(data), replacing=path)
    temp = path.with_name(f".{path.name}.{os.getpid()}.upload")
    try:
        temp.write_bytes(data)
        verdict = require_clean(temp, security_context)
        os.replace(temp, path)
    finally:
        try:
            if temp.exists(): temp.unlink()
        except OSError:
            pass
    return {"path": rel.as_posix(), "size": len(data), "uploaded": True, "security_state": str(verdict.get("security_state") or "clean")}


def _download(root: Path, path_value: Any, policy: dict[str, Any]) -> dict[str, Any]:
    path = _resolve(root, path_value); rel = path.relative_to(root); _guard_path_policy(rel, policy)
    if not path.is_file(): raise ValueError("path is not a file")
    data = path.read_bytes()
    if len(data) > MAX_TRANSFER_BYTES: raise ValueError("file exceeds transfer limit")
    return {"path": rel.as_posix(), "name": path.name, "size": len(data), "content_base64": base64.b64encode(data).decode("ascii")}


def _mkdir(root: Path, path_value: Any, policy: dict[str, Any]) -> dict[str, Any]:
    path = _resolve(root, path_value, missing=True); rel = path.relative_to(root); _guard_path_policy(rel, policy, mutation=True, upload=True)
    if path.exists(): raise FileExistsError(rel.as_posix())
    if not path.parent.is_dir(): raise ValueError("parent directory does not exist")
    path.mkdir(mode=0o750)
    return {"path": rel.as_posix(), "created": True}


def _delete(root: Path, path_value: Any, policy: dict[str, Any]) -> dict[str, Any]:
    path = _resolve(root, path_value); rel = path.relative_to(root); _guard_path_policy(rel, policy, mutation=True)
    if path == root: raise PermissionError("instance files root cannot be deleted")
    if path.is_dir(): shutil.rmtree(path)
    else: path.unlink()
    return {"path": rel.as_posix(), "deleted": True}


def _move(root: Path, source_value: Any, target_value: Any, policy: dict[str, Any]) -> dict[str, Any]:
    source = _resolve(root, source_value); target = _resolve(root, target_value, missing=True)
    source_rel = source.relative_to(root); target_rel = target.relative_to(root)
    _guard_path_policy(source_rel, policy, mutation=True); _guard_path_policy(target_rel, policy, mutation=True, upload=True)
    if source == root or target == root: raise PermissionError("invalid move target")
    if target.exists(): raise FileExistsError(target_rel.as_posix())
    if not target.parent.is_dir(): raise ValueError("target parent does not exist")
    shutil.move(str(source), str(target))
    return {"from": source_rel.as_posix(), "to": target_rel.as_posix(), "moved": True}


def _archive_members(data: bytes, name: str):
    lower = name.lower()
    if lower.endswith(".zip"):
        archive = zipfile.ZipFile(io.BytesIO(data), "r")
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_MEMBERS: archive.close(); raise ValueError("archive has too many entries")
        def members():
            for info in infos:
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000: raise ValueError("archive symbolic links are not allowed")
                yield info.filename, info.file_size, info.is_dir(), lambda i=info: archive.open(i, "r")
        return archive, members()
    if lower.endswith((".tar", ".tar.gz", ".tgz")):
        mode = "r:gz" if lower.endswith((".tar.gz", ".tgz")) else "r:"
        archive = tarfile.open(fileobj=io.BytesIO(data), mode=mode)
        infos = archive.getmembers()
        if len(infos) > MAX_ARCHIVE_MEMBERS: archive.close(); raise ValueError("archive has too many entries")
        def members():
            for info in infos:
                if info.issym() or info.islnk() or info.isdev(): raise ValueError("archive links/devices are not allowed")
                yield info.name, info.size, info.isdir(), lambda i=info: archive.extractfile(i)
        return archive, members()
    raise ValueError("unsupported archive type")


def _extract(root: Path, archive_value: Any, target_value: Any, policy: dict[str, Any], *, security_context: dict[str, Any] | None = None) -> dict[str, Any]:
    archive_path = _resolve(root, archive_value); archive_rel = archive_path.relative_to(root); _guard_path_policy(archive_rel, policy)
    target = _resolve(root, target_value or archive_path.parent.relative_to(root), missing=True)
    _guard_path_policy(target.relative_to(root), policy, mutation=True, upload=True)
    if target.exists() and not target.is_dir(): raise ValueError("extract target is not a directory")
    data = archive_path.read_bytes()
    if len(data) > MAX_TRANSFER_BYTES: raise ValueError("archive exceeds transfer limit")
    archive_verdict = require_clean(archive_path, security_context)
    archive, members = _archive_members(data, archive_path.name)
    planned = []
    total = 0
    try:
        with tempfile.TemporaryDirectory(prefix=".capivara-extract-", dir=str(target.parent)) as staging_raw:
            staging = Path(staging_raw).resolve()
            for raw_name, size, directory, opener in members:
                rel_member = _relative(raw_name)
                destination = (target / rel_member).resolve(strict=False); destination.relative_to(root)
                rel = destination.relative_to(root); _guard_path_policy(rel, policy, mutation=True, upload=True)
                staged = (staging / rel_member).resolve(strict=False); staged.relative_to(staging)
                total += max(0, int(size or 0))
                planned.append((destination, staged, directory, opener))
            _ensure_quota(root, policy, total)
            for _destination, staged, directory, opener in planned:
                if directory:
                    staged.mkdir(parents=True, exist_ok=True); continue
                staged.parent.mkdir(parents=True, exist_ok=True)
                handle = opener()
                if handle is None: continue
                with handle, staged.open("wb") as out: shutil.copyfileobj(handle, out, length=1024 * 1024)
            expanded_verdict = require_clean(staging, security_context)
            if not target.exists(): target.mkdir(parents=False)
            for destination, staged, directory, _opener in planned:
                if directory:
                    destination.mkdir(parents=True, exist_ok=True); continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(staged, destination)
    finally:
        archive.close()
    return {
        "archive": archive_rel.as_posix(),
        "target": target.relative_to(root).as_posix(),
        "entries": len(planned),
        "expanded_bytes": total,
        "extracted": True,
        "security_state": str(expanded_verdict.get("security_state") or "clean"),
        "archive_security_state": str(archive_verdict.get("security_state") or "clean"),
    }


def execute(config: dict[str, Any], command: dict[str, Any]) -> dict[str, Any]:
    instance_id = str(command.get("instance_id") or ""); record = _owned(config, instance_id); root = _files_root(record); policy = dict(_policy(command))
    state_raw = str(record.get("instance_state_root") or "")
    if str(record.get("game_id") or "").lower() == "dayz":
        if not state_raw or Path(state_raw).resolve(strict=False) != root:
            raise PermissionError("DayZ customer files root differs from private instance state")
        # Only the trusted Agent record enables the root-level restriction.
        policy["_restricted_dayz_root"] = True
    action = str(command.get("action") or "").strip().lower(); path = command.get("path"); target = command.get("target_path"); payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
    security_context = _security_context(config, record, instance_id, content_id=str(path or action))
    if action == "settings_surface":
        declaration=record.get("catalog_server_settings") if isinstance(record.get("catalog_server_settings"),dict) else {}
        supplied=payload.get("declaration") if isinstance(payload.get("declaration"),dict) else {}
        surface_spec=dict(record)
        if isinstance(supplied.get("fields"),dict) and supplied.get("fields"):surface_spec["catalog_server_settings"]=supplied
        elif not isinstance(declaration.get("fields"),dict) or not declaration.get("fields"):surface_spec["catalog_server_settings"]=supplied
        return observed_surface(surface_spec)
    if action == "list":
        try:
            return _page_listing(_list(root, path, policy, payload), payload)
        except PermissionError:
            if not policy.get("_restricted_dayz_root"):
                raise
            relative = _relative(path)
            # Denied/disallowed paths must never trigger a privileged repair.
            _guard_path_policy(relative, policy)
            if not relative.parts or relative.parts[0] in DAYZ_MANAGED_CONTENT_DIRS:
                raise
            from privileged_materialization import prepare_dayz_customer_read_access
            prepare_dayz_customer_read_access(config, record, relative.as_posix())
            # Exactly one retry. Never mask a persistent denial or run a loop.
            return _page_listing(_list(root, path, policy, payload), payload)
    if action == "usage": return {"usage_bytes": _usage(root, policy), "limit_bytes": _quota(policy)}
    if action == "read_text": return _read_text(root, path, policy)
    if action == "write_text": return _write_text(root, path, payload, policy)
    if action == "download": return _download(root, path, policy)
    if action == "upload": return _upload(root, path, payload, policy, security_context=security_context)
    if action == "mkdir": return _mkdir(root, path, policy)
    if action == "delete": return _delete(root, path, policy)
    if action in {"rename", "move"}: return _move(root, path, target, policy)
    if action == "extract": return _extract(root, path, target, policy, security_context=security_context)
    raise ValueError("unsupported instance file action")


def handle_command(config: dict[str, Any], command: dict[str, Any]) -> dict[str, Any]:
    command_id = _safe_id(command.get("command_id"), "command_id"); history = _state_path(HISTORY_DIR, command_id)
    previous = _read(history)
    if previous is not None: _write(_state_path(RESULT_DIR, command_id), previous); return previous
    instance_id = str(command.get("instance_id") or ""); action = str(command.get("action") or "")
    try:
        result = execute(config, command)
        report = {"command_id": command_id, "instance_id": instance_id, "action": action, "status": "completed", "result": result, "generated_at": _now()}
    except Exception as exc:
        report = {"command_id": command_id, "instance_id": instance_id or None, "action": action or None, "status": "failed", "error": str(exc)[:4000], "generated_at": _now()}
    _write(history, report); _write(_state_path(RESULT_DIR, command_id), report); return report


def read_result() -> dict[str, Any] | None:
    try: paths = sorted(RESULT_DIR.glob("*.json"))
    except OSError: paths = []
    for path in paths:
        value = _read(path)
        if value: return value
    return None


def clear_result(command_id: str) -> None:
    try: _state_path(RESULT_DIR, command_id).unlink()
    except FileNotFoundError: pass


__all__ = ["clear_result", "execute", "handle_command", "read_result"]
