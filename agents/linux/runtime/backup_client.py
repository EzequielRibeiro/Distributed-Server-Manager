#!/usr/bin/env python3
"""Safe local executor for Universal Smart Backup commands."""

from __future__ import annotations

import fnmatch
import grp
import pwd
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import uuid
from datetime import datetime, timezone
from contextlib import ExitStack, contextmanager, nullcontext
from game_update_admission import operation_gate, admission_token
from pathlib import Path
from typing import Any

from instance_runtime import get_instance, lifecycle, status
from hybrid_private_storage import (canonical_record, service_directory, targets_private_storage,
                                    verify_private_pool_custody)
from backup_storage_accounting import quota_snapshot, source_size, workshop_alias_path
from permission_policy import (_open_directory, backup_create_lock, require_backup_lock_access,
                               require_directory_access, require_replacement_access)

STATE_ROOT = Path(
    os.environ.get("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent")
)
BACKUP_ROOT = Path(
    os.environ.get("CAPIVARA_BACKUP_ROOT", str(STATE_ROOT / "backups"))
).resolve()
RESULT_ROOT = STATE_ROOT / "backup-results"
PRIVILEGED_RESTORE_ROOT = STATE_ROOT / "privileged-backup-restore"
MANIFEST_NAME = ".capivara-backup-manifest.json"
CHECKPOINT_RETENTION_VERSION = 1
_PROJECTION_OWNER = 0
_PROJECTION_DIRECTORY_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_PROJECTION_PIN_FLAGS = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe(value):
    text = str(value or "").strip()
    if not text or "/" in text or "\\" in text or text in {".", ".."}:
        raise ValueError("unsafe backup identifier")
    return text


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def _backup_root(record):
    raw = (
        record.get("files_root")
        or record.get("instance_state_root")
        or record.get("configuration_root")
        or record.get("working_directory")
        or record.get("path")
    )
    if not str(raw or "").strip():
        raise ValueError("instance backup root is not configured")
    root = Path(str(raw)).resolve()
    if not root.is_dir():
        raise FileNotFoundError("instance backup root missing")
    return root


def _owned(config, instance_id):
    record = get_instance(_safe(instance_id))
    if not record:
        raise LookupError("instance not found")
    if str(record.get("agent_id") or "") != str(config.get("agent_id") or ""):
        raise PermissionError("instance belongs to another Agent")
    return record, _backup_root(record)


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _selected(root, policy):
    includes = list(policy.get("include_paths") or [])
    excludes = list(policy.get("exclude_paths") or [])
    mode = str(policy.get("mode") or "full")
    if mode != "full" and not includes:
        raise ValueError("non-full backup requires include_paths")

    candidates = []
    if includes:
        for relative in includes:
            requested = Path(str(relative))
            if requested.is_absolute() or ".." in requested.parts:
                raise ValueError("backup source escaped instance root")
            path = root
            for part in requested.parts:
                path /= part
                if path.is_symlink():
                    raise OSError("symlink in backup selection")
            if path.exists():
                candidates.append(path)
    else:
        candidates = [root]

    def excluded(path):
        relative = path.relative_to(root).as_posix()
        return any(
            fnmatch.fnmatch(relative, pattern)
            or fnmatch.fnmatch(relative + "/", pattern.rstrip("/") + "/")
            for pattern in excludes
        )

    selected = [path for path in candidates if not excluded(path)]
    if not selected:
        raise ValueError("backup selection contains no paths")
    return selected


def _manifest(record, backup_id):
    return {
        "schema_version": 1,
        "kind": "CapivaraInstanceBackup",
        "backup_format": "capivara-instance",
        "backup_id": backup_id,
        "source_instance": record.get("instance_id"),
        "game_id": record.get("game_id"),
        "runtime_id": record.get("runtime_id"),
        "game_version": record.get("game_version") or record.get("version"),
        "created_at": _now(),
    }


def _link_identity(info):
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode, info.st_nlink)


@contextmanager
def _proven_dayz_projection_link(root, agent_uid, parent, name, arcname, pin, info):
    """Admit only a protected file's exact, current same-instance projection link.

    The projection is published by the root helper; neither the game nor an
    instance record can authorize arbitrary additional links. Keep both
    descriptors pinned and fail closed if either name or link count changes.
    """
    parts = Path(arcname).parts
    if (len(parts) < 4 or parts[:2] != ("content", "workshop")
            or not re.fullmatch(r"steam-workshop:[1-9][0-9]{0,19}", parts[2])
            or any(part in {".", ".."} for part in parts)
            or info.st_uid != agent_uid or info.st_mode & 0o022 or info.st_nlink != 2):
        raise PermissionError("nonpublic hard link in Hybrid backup source")
    alias = f"@dsm-{root.name}-" + parts[2].split(":", 1)[1]
    top = "addons" if parts[3].casefold() == "addons" else parts[3]
    expected = _link_identity(info)

    with ExitStack() as stack:
        def opened(directory, component, flags, owner=None):
            fd = os.open(component, flags, dir_fd=directory)
            stack.callback(os.close, fd)
            item = os.fstat(fd)
            if owner is not None and (item.st_uid != owner or item.st_mode & 0o022):
                raise PermissionError("unsafe DayZ backup projection custody")
            if item.st_dev != info.st_dev:
                raise PermissionError("unexpected DayZ backup projection filesystem")
            return fd

        def check_names(projected, target_parent, target_name):
            if any(_link_identity(item) != expected for item in (
                    os.fstat(pin), os.fstat(projected),
                    os.stat(name, dir_fd=parent, follow_symlinks=False),
                    os.stat(target_name, dir_fd=target_parent, follow_symlinks=False))):
                raise PermissionError("DayZ backup projection link changed")

        # Independently pin the canonical source parents, all Agent-owned and
        # non-writable by the game. The caller's traversal must be the same inode.
        source = stack.enter_context(_open_directory(root))
        for component in parts[:-1]:
            source = opened(source, component, _PROJECTION_DIRECTORY_FLAGS, agent_uid)
        if not os.path.samestat(os.fstat(source), os.fstat(parent)):
            raise PermissionError("DayZ backup source parent changed")

        # Pin the root-controlled pool and parse only its bounded, non-linked
        # current manifest. No path or generation supplied by the client is used.
        verify_private_pool_custody(root.parent)
        pool = stack.enter_context(_open_directory(root.parent))
        pool_info = os.fstat(pool)
        if pool_info.st_uid != _PROJECTION_OWNER or pool_info.st_mode & 0o022:
            raise PermissionError("unsafe DayZ backup projection pool")
        projection = opened(pool, ".capivara-dayz-mods", _PROJECTION_DIRECTORY_FLAGS, _PROJECTION_OWNER)
        projection = opened(projection, root.name, _PROJECTION_DIRECTORY_FLAGS, _PROJECTION_OWNER)
        manifest_pin = opened(projection, "current.json", _PROJECTION_PIN_FLAGS, _PROJECTION_OWNER)
        metadata = os.fstat(manifest_pin)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > 1024 * 1024:
            raise PermissionError("unsafe DayZ backup projection manifest")
        with open(f"/proc/self/fd/{manifest_pin}", "rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise PermissionError("oversized DayZ backup projection manifest")
        try:
            generation, layout = json.loads(raw)
            children = layout[alias]
        except (ValueError, TypeError, KeyError) as exc:
            raise PermissionError("invalid DayZ backup projection manifest") from exc
        if (not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{64}", generation)
                or not isinstance(children, dict) or children.get(top) is not (len(parts) > 4)):
            raise PermissionError("DayZ backup file is outside the current projection")

        target = projection
        for component in ("payload", generation, alias, *((top, *parts[4:-1]) if len(parts) > 4 else ())):
            target = opened(target, component, _PROJECTION_DIRECTORY_FLAGS, _PROJECTION_OWNER)
        target_name = top if len(parts) == 4 else parts[-1]
        projected = opened(target, target_name, _PROJECTION_PIN_FLAGS)
        check_names(projected, target, target_name)
        yield
        check_names(projected, target, target_name)
        current_manifest = os.fstat(manifest_pin)
        if (not os.path.samestat(current_manifest,
                                os.stat("current.json", dir_fd=projection, follow_symlinks=False))
                or _link_identity(current_manifest) != _link_identity(metadata)
                or (current_manifest.st_size, current_manifest.st_mtime_ns, current_manifest.st_ctime_ns)
                != (metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)):
            raise PermissionError("DayZ backup projection generation changed")


def _add_private_archive_path(archive, parent, name, arcname, *, dayz_projection=None):
    # Pin each entry before opening a readable descriptor. A live game can
    # replace entries during backup, including swapping a directory for a link.
    pin = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        info = os.fstat(pin)
        mode = info.st_mode
        if stat.S_ISLNK(mode):
            return
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise OSError("unsupported entry in Hybrid backup source")
        protected_link = stat.S_ISREG(mode) and info.st_nlink > 1 and not mode & stat.S_IROTH
        if protected_link and dayz_projection is None:
            raise PermissionError("nonpublic hard link in Hybrid backup source")
        proof = (_proven_dayz_projection_link(*dayz_projection, parent, name, arcname, pin, info)
                 if protected_link else nullcontext())
        with proof:
            fd = os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_CLOEXEC)
            if stat.S_ISDIR(mode):
                try:
                    item = archive.gettarinfo(f"/proc/self/fd/{fd}/.", arcname)
                    archive.addfile(item)
                    for child in sorted(os.listdir(fd)):
                        _add_private_archive_path(archive, fd, child, f"{arcname}/{child}",
                                                  dayz_projection=dayz_projection)
                finally:
                    os.close(fd)
            else:
                with os.fdopen(fd, "rb") as stream:
                    if _link_identity(os.fstat(fd)) != _link_identity(info):
                        raise PermissionError("Hybrid backup source identity changed")
                    item = archive.gettarinfo(arcname=arcname, fileobj=stream)
                    if item.isfile():
                        archive.addfile(item, stream)
                    elif protected_link:
                        raise PermissionError("DayZ projected backup file is not a regular archive entry")
    finally:
        os.close(pin)


def _create_archive(root, paths, destination, compression, manifest):
    destination.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open(destination, flags, 0o600)
    with os.fdopen(fd, "wb") as output:
        _write_archive(root, paths, output, compression, manifest)


def _write_archive(root, paths, output, compression, manifest, *, private_source=False, dayz_projection=None):
    mode = "w:gz" if compression == "gzip" else "w"
    with tarfile.open(fileobj=output, mode=mode, dereference=False) as archive:
        encoded = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
        info = tarfile.TarInfo(MANIFEST_NAME)
        info.size = len(encoded)
        info.mode = 0o600
        archive.addfile(info, __import__("io").BytesIO(encoded))
        for path in paths:
            arcname = "." if path == root else path.relative_to(root).as_posix()
            if private_source:
                with _open_directory(path.parent) as parent:
                    _add_private_archive_path(archive, parent, path.name, arcname,
                                              dayz_projection=dayz_projection)
                continue
            archive.add(
                path,
                arcname=arcname,
                recursive=True,
                filter=lambda item: None
                if item.issym() or item.islnk()
                else item,
            )


def _validate_archive_payload(archive_path):
    """Fail closed if an archive has no regular instance files.

    Also fully reads file payloads so truncated gzip/tar data cannot be
    mistaken for a verified backup. Never extracts anything.
    """
    found = False
    with tarfile.open(archive_path, "r:*") as archive:
        for member in archive:
            if member.name == MANIFEST_NAME:
                continue
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError("backup contains links or devices")
            # Check path traversal before stopping an instance, not during extraction.
            parts = Path(member.name).parts
            if member.name.startswith("/") or ".." in parts or (not parts and member.name != "."):
                raise ValueError("backup contains unsafe path")
            if not member.isfile():
                continue
            found = True
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("backup contains unreadable file")
            while stream.read(1024 * 1024):
                pass
    if not found:
        raise ValueError("backup contains no instance files")


def _safe_extract(archive_path, destination):
    manifest = None
    with tarfile.open(archive_path, "r:*") as archive:
        members = archive.getmembers()
        base = destination.resolve()
        for member in members:
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError("backup contains links or devices")
            target = (base / member.name).resolve()
            target.relative_to(base)
            if member.name == MANIFEST_NAME:
                handle = archive.extractfile(member)
                if handle:
                    try:
                        manifest = json.loads(handle.read().decode("utf-8"))
                    except Exception as exc:
                        raise ValueError("backup manifest is invalid") from exc
        archive.extractall(base, members=members, filter="data")

    if not any(p.is_file() for p in destination.rglob("*") if p.name != MANIFEST_NAME):
        raise ValueError("restore archive contains no instance files")

    if manifest is not None and (
        manifest.get("kind") != "CapivaraInstanceBackup"
        or manifest.get("backup_format") != "capivara-instance"
    ):
        raise ValueError("unsupported backup manifest")
    return manifest


def _retained_backup_capacity(instance_dir, policy):
    """Conservative headroom guard for explicitly enabled age retention.

    A failed preflight does not create a partial archive or delete older ones.
    The initial storage sizing must still be approved before production opt-in.
    """
    if "retention_days" not in policy:
        return
    days = policy["retention_days"]
    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError("invalid retention_days in backup command")
    previous = sorted(
        (item for item in instance_dir.glob("*.tar*") if item.is_file()),
        key=lambda item: item.stat().st_mtime, reverse=True,
    )
    expected_bytes = previous[0].stat().st_size if previous else 0
    required_free = max(8 * 1024 ** 3, expected_bytes * 2 + 4 * 1024 ** 3)
    disk_root = instance_dir
    while not disk_root.exists() and disk_root != disk_root.parent:
        disk_root = disk_root.parent
    available_free = shutil.disk_usage(disk_root).free
    if available_free < required_free:
        raise OSError("backup age retention capacity preflight failed: preserve existing backups")


def preflight_create_lock(instance_id):
    """Detect inaccessible/busy locks before maintenance stops the game."""
    require_backup_lock_access(STATE_ROOT, _safe(instance_id))


def _require_archive_destination(instance_id):
    destination = BACKUP_ROOT / _safe(instance_id)
    while destination != destination.parent:
        try:
            destination.lstat()
            break
        except FileNotFoundError:
            destination = destination.parent
    require_directory_access(destination, os.W_OK | os.X_OK)


def _backup_quota(record, policy):
    # Both limits are controller/Agent authoritative: the smaller one wins.
    # Never interpret an unknown quota as unlimited for a new customer backup.
    limits = []
    for raw in (record.get("storage_limit_bytes"), policy.get("storage_limit_bytes")):
        if raw is not None:
            if type(raw) is bool or int(raw) <= 0:
                raise ValueError("invalid storage quota for backup")
            limits.append(int(raw))
    if not limits:
        raise OSError("backup denied: instance storage quota is unavailable")
    return min(limits)


def persist_update_storage_limits(config, affected, selection):
    if "_storage_limits_bytes" not in selection:
        return
    limits = selection["_storage_limits_bytes"]
    if not isinstance(limits, dict):
        raise ValueError("invalid Controller storage quota map")
    records = []
    for instance_id in affected:
        limit = limits.get(instance_id)
        if type(limit) is not int or limit <= 0:
            raise OSError(f"backup denied: instance storage quota is unavailable for {instance_id}")
        record, _ = _owned(config, instance_id)
        records.append((record, limit))
    from instance_runtime import register_instance
    for record, limit in records:
        if record.get("storage_limit_bytes") != limit:
            register_instance({**record, "storage_limit_bytes": limit})


def preflight_create_storage(config, instance_id):
    """Verify source and prospective destination under the archive writer's identity."""
    record, root = _owned(config, instance_id)
    limit = _backup_quota(record, {})
    if quota_snapshot(record, BACKUP_ROOT)["instance_used_bytes"] > limit:
        raise OSError("backup denied: instance data exceeds storage quota")
    source_size(_selected(root, {"mode": "full"}), root, verify_read=True)
    _require_archive_destination(instance_id)


def _create(config, command, *, privileged_lock_identity=None, stopped_check=None):
    instance_id = _safe(command["instance_id"])
    _owned(config, instance_id)
    delegated = privileged_lock_identity is not None and stopped_check is not None
    if delegated:
        stopped_check()
    with (nullcontext() if delegated else operation_gate(STATE_ROOT, instance_id)):
        return _create_admitted(config, command, privileged_lock_identity=privileged_lock_identity,
                                stopped_check=stopped_check)


def _create_admitted(config, command, *, privileged_lock_identity=None, stopped_check=None):
    """Serialize creates using the administratively selected permission contract."""
    instance_id = _safe(command["instance_id"])
    _, root = _owned(config, instance_id)
    _selected(root, dict(command.get("policy") or {}))
    with backup_create_lock(STATE_ROOT, instance_id,
                            existing_identity=privileged_lock_identity):
        if stopped_check is not None:
            return _create_unlocked(config, command, stopped_check=stopped_check)
        return _create_unlocked(config, command)


def create_hybrid_live_archive(record, root, policy, identity, *, preflight=False, stopped_check=None):
    """Create and verify a live archive inside a pinned service-owned directory."""
    required_consistency = "stopped" if preflight or stopped_check is not None else "live"
    if str(policy.get("consistency") or "live") != required_consistency:
        raise ValueError(f"Hybrid privileged backup requires {required_consistency} consistency")
    # Match the existing Hybrid restore payload boundary (files_root).
    # The full private state tree still counts toward the contractual quota.
    source = Path(str(record.get("files_root") or ""))
    if not source.is_absolute() or ".." in source.parts or not source.is_relative_to(root):
        raise PermissionError("unsafe Hybrid backup payload boundary")
    with _open_directory(source):
        pass
    instance_id = record["instance_id"]
    directory = BACKUP_ROOT / instance_id
    with backup_create_lock(STATE_ROOT, instance_id, existing_identity=identity):
        with service_directory(BACKUP_ROOT, identity), service_directory(directory, identity) as parent:
            pinned_directory = Path(f"/proc/self/fd/{parent}/.")
            _retained_backup_capacity(pinned_directory, policy)
            paths = _selected(source, policy)
            limit = _backup_quota(record, policy)
            aliases = []
            snapshot = quota_snapshot(record, BACKUP_ROOT, aliases=aliases,
                                      backup_directory_fd=parent)
            if snapshot["instance_used_bytes"] > limit:
                raise OSError("backup denied: instance data exceeds storage quota")
            estimate = source_size(paths, source)
            reserve = estimate + max(2 * 1024 * 1024, estimate // 100)
            if shutil.disk_usage(pinned_directory).free < reserve + 64 * 1024 * 1024:
                raise OSError("backup denied: insufficient disk space to preserve existing archives")
            if preflight:
                return {"preflight": True}
            if stopped_check is not None:
                stopped_check()
            backup_id = str(uuid.uuid4())
            compression = str(policy.get("compression") or "gzip")
            name = backup_id + (".tar.gz" if compression == "gzip" else ".tar")
            manifest = _manifest(record, backup_id)
            if record.get("game_id") == "dayz":
                manifest["dayz_workshop_addons_aliases"] = sorted(
                    alias for alias in aliases
                    if any((root / alias).with_name("Addons").is_relative_to(path) for path in paths)
                )
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
            fd = os.open(name, flags, 0o600, dir_fd=parent)
            with os.fdopen(fd, "w+b") as stream:
                inode = os.fstat(fd)
                try:
                    projection = ((root, identity[0]) if record.get("game_id") == "dayz"
                                  and source == root and canonical_record(record, instance_id) else None)
                    _write_archive(source, paths, stream, compression, manifest,
                                   private_source=True, dayz_projection=projection)
                    stream.flush()
                    if stopped_check is not None:
                        stopped_check()
                    after = quota_snapshot(record, BACKUP_ROOT, backup_directory_fd=parent)
                    if after["instance_used_bytes"] > limit:
                        raise OSError("backup denied: instance data exceeds storage quota after archive creation")
                    artifact = Path(f"/proc/self/fd/{fd}")
                    _validate_archive_payload(artifact)
                    sha256 = _digest(artifact)
                    with service_directory(directory, identity) as current:
                        named = os.stat(name, dir_fd=current, follow_symlinks=False)
                        if (not os.path.samestat(os.fstat(current), os.fstat(parent))
                                or not os.path.samestat(named, inode)
                                or named.st_nlink != 1):
                            raise PermissionError("Hybrid archive destination changed")
                        os.fchmod(fd, 0o600)
                        os.fchown(fd, *identity)
                        os.fsync(fd)
                        os.fsync(parent)
                except BaseException:
                    try:
                        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if os.path.samestat(named, inode):
                            os.unlink(name, dir_fd=parent)
                    except FileNotFoundError:
                        pass
                    raise
            manifest["files_checksum"] = sha256
            return {
                "backup_id": backup_id, "artifact_path": str(directory / name),
                "size_bytes": named.st_size, "sha256": sha256, "manifest": manifest,
                "quota_limit_bytes": limit,
                "quota_total_used_bytes": after["instance_used_bytes"],
                "quota_backup_used_bytes": after["backup_used_bytes"],
            }


def _create_unlocked(config, command, *, stopped_check=None):
    instance_id = str(command["instance_id"])
    record, root = _owned(config, instance_id)
    policy = dict(command.get("policy") or {})
    consistency = str(policy.get("consistency") or "live")
    was_running = False
    # All non-mutating preflights must succeed before stopping a live game.
    instance_dir = BACKUP_ROOT / _safe(instance_id)
    _retained_backup_capacity(instance_dir, policy)
    selected_paths = _selected(root, policy)
    quota_limit = _backup_quota(record, policy)
    aliases = []
    snapshot = quota_snapshot(record, BACKUP_ROOT, aliases=aliases)
    if (BACKUP_ROOT / _safe(instance_id)).resolve().is_relative_to(root):
        raise OSError("backup storage must not be inside the archived source directory")
    estimate = source_size(selected_paths, root, verify_read=True)
    _require_archive_destination(instance_id)
    # TAR/gzip may expand slightly. Reserve an overhead and never assume
    # compression savings when checking capacity.
    reserve = estimate + max(2 * 1024 * 1024, estimate // 100)
    if snapshot["instance_used_bytes"] > quota_limit:
        raise OSError("backup denied: instance data exceeds storage quota")
    disk_parent = BACKUP_ROOT
    while not disk_parent.exists() and disk_parent != disk_parent.parent:
        disk_parent = disk_parent.parent
    if shutil.disk_usage(disk_parent).free < reserve + 64 * 1024 * 1024:
        raise OSError("backup denied: insufficient disk space to preserve existing archives")

    if consistency == "quiesced":
        raise RuntimeError(
            "quiesced backup requires a game-specific consistency hook"
        )
    if stopped_check is not None:
        if consistency != "stopped":
            raise ValueError("stopped backup guard requires stopped consistency")
        stopped_check()
    elif consistency == "stopped":
        was_running = (
            status(config, instance_id).get("observed_state") == "running"
        )
        if was_running:
            lifecycle(config, instance_id, "stop")

    try:
        backup_id = str(uuid.uuid4())
        suffix = (
            ".tar.gz"
            if str(policy.get("compression") or "gzip") == "gzip"
            else ".tar"
        )
        path = instance_dir / f"{backup_id}{suffix}"
        manifest = _manifest(record, backup_id)
        if record.get("game_id") == "dayz":
            manifest["dayz_workshop_addons_aliases"] = sorted(
                alias for alias in aliases
                if any((root / alias).with_name("Addons").is_relative_to(path)
                       for path in selected_paths)
            )
        if path.exists():
            raise FileExistsError(f"backup destination already exists: {path}")
        try:
            _create_archive(
                root,
                selected_paths,
                path,
                str(policy.get("compression") or "gzip"),
                manifest,
            )
            size = path.stat().st_size
            # Re-scan real files after writing; races or unexpectedly large
            # output must never commit a backup beyond the quota.
            after = quota_snapshot(record, BACKUP_ROOT)
            if after["instance_used_bytes"] > quota_limit:
                raise OSError("backup denied: instance data exceeds storage quota after archive creation")
            _validate_archive_payload(path)
            sha256 = _digest(path)
            if stopped_check is not None:
                stopped_check()
        except Exception:
            # Only this newly allocated destination may be removed on failure.
            # An earlier completed backup is never affected by a failed create.
            path.unlink(missing_ok=True)
            raise
        manifest["files_checksum"] = sha256
        # Retention is deliberately disabled until an explicit, separately
        # approved non-destructive policy is implemented. Never prune here.
        return {
            "backup_id": backup_id,
            "artifact_path": str(path),
            "size_bytes": size,
            "sha256": sha256,
            "manifest": manifest,
            "quota_limit_bytes": quota_limit,
            "quota_total_used_bytes": after["instance_used_bytes"],
            "quota_backup_used_bytes": after["backup_used_bytes"],
        }
    finally:
        if consistency == "stopped" and was_running:
            lifecycle(config, instance_id, "start")


def _artifact(instance_id, backup_id):
    directory = BACKUP_ROOT / _safe(instance_id)
    if BACKUP_ROOT.is_symlink() or directory.is_symlink():
        raise OSError("unsafe backup storage boundary")
    instance_dir = directory.resolve()
    instance_dir.relative_to(BACKUP_ROOT)
    # Do not treat an untrusted backup ID as a glob pattern. Imported backups
    # are also eligible for an explicitly authorized customer delete.
    token = _safe(backup_id)
    matches = [path for suffix in (".tar.gz", ".tar", ".tgz")
               if (path := instance_dir / (token + suffix)).exists()
               or path.is_symlink()]
    if not matches:
        raise FileNotFoundError("backup artifact not found")
    if len(matches) > 1:
        raise RuntimeError("multiple backup artifacts found")
    artifact = matches[0]
    info = artifact.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("unsafe backup artifact")
    return artifact


def _validate_manifest(record, manifest):
    if not manifest:
        return
    if str(manifest.get("game_id") or "") and str(
        manifest.get("game_id")
    ) != str(record.get("game_id") or ""):
        raise ValueError("backup game is incompatible with this instance")
    source_runtime = str(manifest.get("runtime_id") or "")
    target_runtime = str(record.get("runtime_id") or "")
    if source_runtime and target_runtime and source_runtime != target_runtime:
        raise ValueError("backup runtime is incompatible with this instance")



def _preserve_restored_owner(
    stage: Path, original: Path,
    aliases: set[Path] | frozenset[Path] = frozenset(), *, record: dict | None = None,
) -> None:
    """Restore instance ownership without handing managed DayZ content to the game."""
    if os.geteuid() != 0:
        return
    owner = original.stat()
    managed = None
    if (record or {}).get("game_id") == "dayz" and (stage / "content").exists():
        state = Path(str(record.get("instance_state_root") or ""))
        if not state.is_absolute() or state != original:
            raise RuntimeError("DayZ restore content requires the canonical instance root")
        agent = pwd.getpwnam(os.environ.get("CAPIVARA_AGENT_RESULT_USER") or "capivara-agent")
        group = grp.getgrnam("capivara-agent")
        runtime = pwd.getpwnam("capivara-instance")
        if agent.pw_uid in {0, runtime.pw_uid} or owner.st_uid != runtime.pw_uid:
            raise RuntimeError("DayZ restore requires separate Agent and runtime identities")
        managed = (agent.pw_uid, group.gr_gid)
    os.chmod(stage, 0o700)
    pending = list(stage.iterdir())
    while pending:
        current = pending.pop()
        if current in aliases and current.is_symlink() and os.readlink(current) == "Addons":
            continue
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"restore staging contains a symlink: {current}")
        directory = stat.S_ISDIR(info.st_mode)
        if directory:
            pending.extend(current.iterdir())
        elif not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"unsupported restore staging entry: {current}")
        relative = current.relative_to(stage)
        if managed is not None and relative.parts and relative.parts[0] == "content":
            os.chown(current, *managed)
            # Never restore archive-supplied write access or special bits
            # to the game account. Retain executable bits on regular files
            # only where the original archived mode provided them.
            if directory:
                mode = 0o750 if relative.parts in {("content",), ("content", "workshop")} else 0o755
            else:
                mode = 0o644 | (stat.S_IMODE(info.st_mode) & 0o111)
            os.chmod(current, mode)
        else:
            os.chown(current, owner.st_uid, owner.st_gid)
    # tarfile may reset the staging root's mode from the archive. Preserve
    # the actual live instance root permissions (not a broad default).
    os.chmod(stage, stat.S_IMODE(owner.st_mode))
    os.chown(stage, owner.st_uid, owner.st_gid)


def _restore_workshop_aliases(stage: Path, manifest: dict | None, record: dict) -> set[Path]:
    aliases = (manifest or {}).get("dayz_workshop_addons_aliases", [])
    if not isinstance(aliases, list) or len(aliases) > 2000:
        raise ValueError("invalid DayZ Workshop alias manifest")
    if not aliases:
        return set()
    if record.get("game_id") != "dayz" or any(not isinstance(item, str) for item in aliases):
        raise ValueError("invalid DayZ Workshop alias manifest")
    paths = {workshop_alias_path(stage, relative) for relative in aliases}
    for path in sorted(paths):
        # The archive itself contains only regular payloads. Reconstruct
        # exactly the fixed sibling alias under a freshly extracted tree.
        path.symlink_to("Addons", target_is_directory=True)
    return paths


def _restore_direct(config, command):
    instance_id = _safe(command["instance_id"])
    _owned(config, instance_id)
    with operation_gate(STATE_ROOT, instance_id):
        return _restore_direct_admitted(config, command)


def _restore_direct_admitted(config, command):
    """Restore locally when the Agent process owns the storage boundary."""
    instance_id = str(command["instance_id"])
    record, root = _owned(config, instance_id)
    artifact = _artifact(instance_id, str(command.get("backup_id") or ""))
    previous = root.with_name(root.name + ".c5-previous")
    if previous.exists() or previous.is_symlink():
        raise RuntimeError(
            f"refusing restore: pre-existing recovery directory {previous}"
        )
    was_running = status(config, instance_id).get("observed_state") == "running"
    # Validate before stopping the game or moving any live files.
    _validate_archive_payload(artifact)
    # Verify manifest compatibility before any lifecycle mutation.
    with tarfile.open(artifact, "r:*") as archive:
        manifest_member = next((m for m in archive if m.name == MANIFEST_NAME), None)
        if manifest_member is None or not manifest_member.isfile():
            raise ValueError("backup manifest is missing")
        handle = archive.extractfile(manifest_member)
        if handle is None:
            raise ValueError("backup manifest is unreadable")
        try:
            manifest = json.loads(handle.read().decode("utf-8"))
        except Exception as exc:
            raise ValueError("backup manifest is invalid") from exc
        if not isinstance(manifest, dict) or (
            manifest.get("kind") != "CapivaraInstanceBackup"
            or manifest.get("backup_format") != "capivara-instance"
        ):
            raise ValueError("unsupported backup manifest")
        _validate_manifest(record, manifest)
    # Fail before stopping the game if the Agent cannot create the
    # adjacent atomic-swap staging area.
    stage = Path(
        tempfile.mkdtemp(
            prefix=f".{root.name}.restore-",
            dir=str(root.parent),
        )
    )
    moved_original = False
    stop_attempted = False

    try:
        manifest = _safe_extract(artifact, stage)
        _validate_manifest(record, manifest)
        manifest_path = stage / MANIFEST_NAME
        if manifest_path.exists():
            manifest_path.unlink()
        aliases = _restore_workshop_aliases(stage, manifest, record)
        _preserve_restored_owner(stage, root, aliases, record=record)
        require_replacement_access(root, stage)
        if was_running:
            stop_attempted = True
            lifecycle(config, instance_id, "stop")
        os.replace(root, previous)
        moved_original = True
        os.replace(stage, root)

        if was_running:
            lifecycle(config, instance_id, "start")
            after = status(config, instance_id)
            if after.get("observed_state") != "running":
                raise RuntimeError(
                    "restored server did not become healthy enough to run"
                )

        # Cleanup is not part of the activation transaction. An incomplete
        # deletion must not trigger rollback using a partially removed copy.
        try:
            shutil.rmtree(previous)
        except OSError:
            # Preserve any remaining recovery files for explicit inspection.
            pass
    except Exception as original_error:
        rollback_errors = []
        if moved_original:
            try:
                if root.exists():
                    shutil.rmtree(root)
                os.replace(previous, root)
            except Exception as exc:
                rollback_errors.append(f"directory recovery failed: {exc}")
        if stop_attempted:
            try:
                lifecycle(config, instance_id, "start")
            except Exception as exc:
                rollback_errors.append(f"restart recovery failed: {exc}")
        if rollback_errors:
            raise RuntimeError(
                f"restore failed: {original_error}; "
                + "; ".join(rollback_errors)
                + f"; recovery copy may remain at {previous}"
            ) from original_error
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    return {
        "backup_id": str(command.get("backup_id")),
        "artifact_path": str(artifact),
        "size_bytes": artifact.stat().st_size,
        "sha256": _digest(artifact),
    }


def _create_via_privileged_helper(config, command, unit_template, *, update_action=None):
    instance_id = _safe(command["instance_id"])
    _owned(config, instance_id)
    with operation_gate(STATE_ROOT, instance_id, exclusive=update_action == "create"):
        return _create_via_privileged_helper_admitted(config, command, unit_template,
                                                       update_action=update_action)


def _create_via_privileged_helper_admitted(config, command, unit_template, *, update_action=None):
    """Read protected instance data only through the validated systemd helper."""
    def token(value):
        raw = str(value or "").strip()
        allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
        if not raw or len(raw) > 191 or any(ch not in allowed for ch in raw):
            raise ValueError("invalid privileged backup identifier")
        return raw

    command_id = token(command.get("command_id"))
    instance_id = token(command.get("instance_id"))
    agent_id = token(config.get("agent_id"))
    _owned(config, instance_id)  # Agent identity and canonical root check.
    policy = command.get("policy")
    if not isinstance(policy, dict):
        raise ValueError("privileged backup creation requires a policy")
    consistency = str(policy.get("consistency") or "live")
    if update_action is None:
        if consistency != "live":
            raise ValueError("privileged live backup create requires live consistency")
    elif update_action not in {"preflight", "create"} or consistency != "stopped":
        raise ValueError("invalid privileged game-update backup request")
    action = update_action or "create"

    request_dir = STATE_ROOT / "privileged-backup-create"
    request_dir.mkdir(parents=True, exist_ok=True)
    instance_dir = BACKUP_ROOT / instance_id
    instance_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if request_dir.is_symlink() or instance_dir.is_symlink():
        raise PermissionError("unsafe privileged backup create directory")
    request_path = request_dir / f"{command_id}.request.json"
    result_path = request_dir / f"{command_id}.result.json"
    if request_path.is_symlink() or result_path.is_symlink():
        raise PermissionError("unsafe privileged backup request boundary")
    previous_result = result_path.is_file()
    if update_action is not None and (previous_result or request_path.exists()):
        raise RuntimeError("game-update backup command identity already used")
    if not previous_result:
        preflight_create_lock(instance_id)
    if update_action == "create":
        # Provision the ordinary Agent-owned runtime lock, then release it.
        # The root helper pins that same inode read-only, never writes its
        # metadata, and takes it before the backup lock. Do not hold it while
        # waiting synchronously for the helper.
        from runtime_lock import instance_lock
        with instance_lock(instance_id, "game-update-backup-admission"):
            pass
    request = {
        "schema_version": 1,
        "kind": "CapivaraPrivilegedBackupCreateRequest",
        "command_id": command_id,
        "action": action,
        "instance_id": instance_id,
        "agent_id": agent_id,
        "policy": policy,
    }
    if update_action is not None:
        request["purpose"] = "game-update"
    if update_action == "create" or (update_action == "preflight"
                                     and os.environ.get("CAPIVARA_AGENT_MODE") == "hybrid"):
        request["admission_token"] = admission_token(STATE_ROOT, instance_id)
    _write(request_path, request)

    try:
        unit = unit_template.format(command_id=command_id, instance_id=instance_id)
    except (ValueError, KeyError) as exc:
        raise RuntimeError("invalid privileged backup create unit template") from exc
    prefix = "dsm-hybrid-agent" if os.environ.get("CAPIVARA_AGENT_MODE") == "hybrid" else "capivara-agent"
    if unit != f"{prefix}-backup-create@{command_id}.service":
        raise PermissionError("unapproved privileged backup create unit")

    completed = None
    if not previous_result:
        completed = subprocess.run(
            ["systemctl", "start", unit, "--no-pager"],
            capture_output=True, text=True, check=False, timeout=3600,
        )
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if completed is not None and completed.returncode != 0:
            raise RuntimeError((completed.stderr or completed.stdout
                                or "privileged backup create failed")[:2000]) from exc
        raise RuntimeError("privileged backup create returned no valid result") from exc
    if (completed is not None and completed.returncode != 0) or result.get("status") != "completed":
        raise RuntimeError(str(result.get("error") or (completed.stderr if completed else "")
                               or "privileged backup create failed")[:2000])
    for name, expected in (
        ("command_id", command_id), ("instance_id", instance_id),
        ("agent_id", agent_id), ("action", action),
    ):
        if str(result.get(name) or "") != expected:
            raise RuntimeError(f"privileged backup create {name} mismatch")
    operation = result.get("operation")
    if update_action is not None:
        if result.get("purpose") != "game-update" or result.get("policy") != policy:
            raise RuntimeError("game-update backup receipt policy mismatch")
        if "admission_token" in request:
            if (result.get("admission_token") != request["admission_token"]
                    or admission_token(STATE_ROOT, instance_id) != request["admission_token"]):
                raise RuntimeError("game-update backup admission receipt mismatch")
        if update_action == "preflight":
            if operation != {"preflight": True}:
                raise RuntimeError("invalid game-update backup preflight receipt")
            return operation
    if not isinstance(operation, dict) or not operation.get("artifact_path") or not operation.get("sha256"):
        raise RuntimeError("privileged backup create returned invalid operation")
    artifact = _artifact(instance_id, operation.get("backup_id"))
    size = operation.get("size_bytes")
    if (type(size) is not int or size <= 0 or artifact.stat().st_size != size
            or str(artifact) != operation["artifact_path"] or _digest(artifact) != operation["sha256"]):
        raise RuntimeError("privileged backup receipt does not match the stored archive")
    return operation



def _update_backup_template(config, instance_id):
    """Select the existing confined helper for the default external root."""
    record, root = _owned(config, instance_id)
    canonical = Path("/var/lib/capivara-instances") / _safe(instance_id)
    if os.environ.get("CAPIVARA_AGENT_MODE") == "hybrid":
        if not targets_private_storage(record, root, instance_id):
            return None
        if not canonical_record(record, instance_id):
            raise PermissionError("protected Hybrid game-update backup root identity mismatch")
    else:
        if root != canonical:
            return None
        if (str(record.get("files_root") or "") != str(canonical)
                or str(record.get("instance_state_root") or "") != str(canonical)):
            raise PermissionError("protected game-update backup root identity mismatch")
    template = str(os.environ.get("CAPIVARA_BACKUP_CREATE_UNIT_TEMPLATE") or "").strip()
    if not template:
        raise PermissionError("protected game-update backup helper unavailable")
    return template


def _update_backup_command(instance_id, policy, action):
    return {
        "command_id": "game-update-" + action + "-" + uuid.uuid4().hex,
        "instance_id": instance_id,
        "action": "create",
        "policy": {**policy, "consistency": "stopped"},
    }


def preflight_update_backup_storage(config, instance_id):
    template = _update_backup_template(config, instance_id)
    if template is None:
        return preflight_create_storage(config, instance_id)
    _require_archive_destination(instance_id)
    _create_via_privileged_helper(
        config, _update_backup_command(instance_id, {"mode": "full"}, "preflight"),
        template, update_action="preflight",
    )


def create_update_backup(config, command):
    policy = command.get("policy")
    if (not isinstance(policy, dict) or policy.get("consistency") != "stopped"
            or policy.get("mode") != "full" or policy.get("include_paths") or policy.get("exclude_paths")):
        raise ValueError("game-update backup requires stopped consistency and full selection")
    instance_id = _safe(command["instance_id"])
    _owned(config, instance_id)
    with operation_gate(STATE_ROOT, instance_id, exclusive=True):
        return _create_update_backup_admitted(config, command)


def _create_update_backup_admitted(config, command):
    """Verify an actual, fresh backup before either game-data swap."""
    instance_id = _safe(command["instance_id"])
    policy = command.get("policy")
    if (not isinstance(policy, dict) or policy.get("consistency") != "stopped"
            or policy.get("mode") != "full" or policy.get("include_paths")
            or policy.get("exclude_paths")):
        raise ValueError("game-update backup requires stopped consistency and full selection")
    template = _update_backup_template(config, instance_id)
    if template is None:
        # The surrounding update owns lifecycle. This backup must never stop
        # or start a game itself, including on a custom pool or Hybrid Agent.
        def stopped_check():
            observed = status(config, instance_id)
            if observed.get("observed_state") != "stopped":
                raise RuntimeError("game-update backup requires an already stopped instance")
            adapter = observed.get("adapter_state")
            if observed.get("adapter") == "systemd":
                if (not isinstance(adapter, dict) or not adapter.get("available")
                        or adapter.get("load_state") != "loaded"
                        or adapter.get("active_state") != "inactive"
                        or adapter.get("sub_state") != "dead"
                        or adapter.get("main_pid") not in (None, 0)):
                    raise RuntimeError("game-update backup requires inactive systemd state")
        stopped_check()
        operation = _create(config, command, stopped_check=stopped_check)
    else:
        operation = _create_via_privileged_helper(
            config, _update_backup_command(instance_id, dict(command["policy"]), "backup"),
            template, update_action="create",
        )
    if not isinstance(operation, dict) or not operation.get("backup_id"):
        raise RuntimeError("game-update backup receipt incomplete")
    artifact = _artifact(instance_id, operation["backup_id"])
    size = operation.get("size_bytes")
    checksum = operation.get("sha256")
    if (type(size) is not int or size <= 0 or artifact.stat().st_size != size
            or str(artifact) != operation.get("artifact_path")
            or not isinstance(checksum, str) or _digest(artifact) != checksum.lower()):
        raise RuntimeError("game-update backup receipt integrity mismatch")
    return operation


def _restore_via_privileged_helper(config, command, unit_template):
    command_id = _safe(command.get("command_id"))
    instance_id = _safe(command.get("instance_id"))
    backup_id = _safe(command.get("backup_id"))
    agent_id = _safe(config.get("agent_id"))

    # Fail before dispatching systemd: never stop a game for an empty backup.
    record, _root = _owned(config, instance_id)
    artifact = _artifact(instance_id, backup_id)
    _validate_archive_payload(artifact)
    with tarfile.open(artifact, "r:*") as archive:
        manifest_member = next((m for m in archive if m.name == MANIFEST_NAME), None)
        if manifest_member is None or not manifest_member.isfile():
            raise ValueError("backup manifest is missing")
        if manifest_member is not None:
            handle = archive.extractfile(manifest_member)
            if handle is None:
                raise ValueError("backup manifest is unreadable")
            try:
                manifest = json.loads(handle.read().decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise ValueError("backup manifest is invalid") from exc
            if not isinstance(manifest, dict) or manifest.get("kind") != "CapivaraInstanceBackup" or manifest.get("backup_format") != "capivara-instance":
                raise ValueError("unsupported backup manifest")
            _validate_manifest(record, manifest)

    request_path = PRIVILEGED_RESTORE_ROOT / f"{command_id}.request.json"
    result_path = PRIVILEGED_RESTORE_ROOT / f"{command_id}.result.json"
    try:
        result_path.unlink()
    except FileNotFoundError:
        pass

    _write(
        request_path,
        {
            "schema_version": 1,
            "kind": "CapivaraPrivilegedBackupRestoreRequest",
            "command_id": command_id,
            "action": "restore",
            "instance_id": instance_id,
            "agent_id": agent_id,
            "backup_id": backup_id,
        },
    )

    try:
        unit = unit_template.format(
            command_id=command_id,
            instance_id=instance_id,
        )
    except (KeyError, ValueError) as exc:
        raise RuntimeError("invalid privileged backup restore unit template") from exc

    completed = subprocess.run(
        ["systemctl", "start", unit, "--no-pager"],
        capture_output=True,
        text=True,
        check=False,
        timeout=3600,
    )

    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if completed.returncode != 0:
            detail = (
                completed.stderr
                or completed.stdout
                or "privileged backup restore helper failed"
            )
            raise RuntimeError(detail[:2000]) from exc
        raise RuntimeError(
            f"privileged backup restore returned no valid result: {exc}"
        ) from exc

    if completed.returncode != 0 or str(result.get("status") or "") != "completed":
        detail = str(
            result.get("error")
            or completed.stderr
            or completed.stdout
            or "privileged backup restore failed"
        )
        raise RuntimeError(detail[:2000])

    if str(result.get("command_id") or "") != command_id:
        raise RuntimeError("privileged backup restore command_id mismatch")
    if str(result.get("instance_id") or "") != instance_id:
        raise RuntimeError("privileged backup restore instance_id mismatch")
    if str(result.get("agent_id") or "") != agent_id:
        raise RuntimeError("privileged backup restore agent_id mismatch")
    if str(result.get("backup_id") or "") != backup_id:
        raise RuntimeError("privileged backup restore backup_id mismatch")

    operation = result.get("operation")
    if not isinstance(operation, dict):
        raise RuntimeError("privileged backup restore returned invalid operation")
    return operation


def _restore(config, command):
    instance_id = _safe(command["instance_id"])
    _owned(config, instance_id)
    with operation_gate(STATE_ROOT, instance_id):
        return _restore_admitted(config, command)


def _restore_admitted(config, command):
    unit_template = str(
        os.environ.get("CAPIVARA_BACKUP_RESTORE_UNIT_TEMPLATE") or ""
    ).strip()
    if unit_template:
        return _restore_via_privileged_helper(
            config,
            command,
            unit_template,
        )
    return _restore_direct(config, command)


def _checkpoint_retention_manifest(record, artifact, backup_id):
    # A full instance archive starts with the bounded identity manifest and
    # root directory. Do not grant full-backup status to a partial selection.
    with tarfile.open(artifact, "r:*") as archive:
        item = archive.next()
        if item is None or item.name != MANIFEST_NAME or not item.isfile() or not 0 < item.size <= 65536:
            raise PermissionError("checkpoint retention backup manifest missing")
        stream = archive.extractfile(item)
        manifest = json.loads(stream.read().decode("utf-8")) if stream is not None else None
        if (not isinstance(manifest, dict) or manifest.get("kind") != "CapivaraInstanceBackup"
                or manifest.get("backup_format") != "capivara-instance"
                or manifest.get("backup_id") != backup_id
                or manifest.get("source_instance") != record.get("instance_id")
                or not record.get("game_id") or manifest.get("game_id") != record["game_id"]
                or not record.get("runtime_id") or manifest.get("runtime_id") != record["runtime_id"]):
            raise PermissionError("checkpoint retention backup identity mismatch")
        root = archive.next()
        if root is None or root.name.rstrip("/") != "." or not root.isdir():
            raise PermissionError("checkpoint retention requires a full instance archive")


def _checkpoint_retention_proof(command):
    policy = command.get("policy") or {}
    checkpoint, replacement = policy.get("retention_checkpoint"), policy.get("retention_replacement")
    if (not isinstance(checkpoint, dict) or not isinstance(replacement, dict)
            or checkpoint.get("backup_id") != command.get("backup_id")
            or checkpoint.get("backup_id") == replacement.get("backup_id")
            or not checkpoint.get("transaction_id") or not checkpoint.get("source_job_id")):
        raise PermissionError("checkpoint retention proof missing")
    for receipt in (checkpoint, replacement):
        if (not isinstance(receipt.get("backup_id"), str)
                or type(receipt.get("size_bytes")) is not int or receipt["size_bytes"] <= 0
                or not isinstance(receipt.get("sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", receipt["sha256"])):
            raise PermissionError("checkpoint retention receipt invalid")
    return checkpoint, replacement


def _delete(config, command):
    # Defense in depth for retention commands already delivered to the Agent.
    # Manual deletions are intentionally separate from automatic retention.
    if (str(command.get("reason") or "").strip().lower() not in {"manual", "customer"}
            and os.environ.get("DSM_BACKUP_ALLOW_AUTOMATIC_DELETION", "").strip() != "1"):
        raise ValueError("automatic backup deletion is disabled")
    instance_id = _safe(command["instance_id"])
    _owned(config, instance_id)
    replacement = (command.get("policy") or {}).get("retention_replacement")
    if command.get("reason") == "game_update_checkpoint_retention":
        _checkpoint_retention_proof(command)
    with operation_gate(STATE_ROOT, instance_id, exclusive=replacement is not None):
        return _delete_admitted(config, command)


def _delete_admitted(config, command):
    instance_id = str(command["instance_id"])
    record, _ = _owned(config, instance_id)
    backup_id = str(command.get("backup_id") or "")
    checkpoint = None
    audit = {}
    if command.get("reason") == "game_update_checkpoint_retention":
        checkpoint, replacement = _checkpoint_retention_proof(command)
        audit = {"retention_checkpoint": checkpoint, "retention_replacement": replacement}
    try:
        artifact = _artifact(instance_id, backup_id)
    except FileNotFoundError:
        # Desired state is already satisfied. Treat retries and retention-pruned
        # artifacts as successful deletes instead of poisoning the job history.
        return {
            "backup_id": backup_id,
            "artifact_path": None,
            "already_absent": True,
            **audit,
        }
    replacement = (command.get("policy") or {}).get("retention_replacement")
    if replacement is not None:
        if not isinstance(replacement, dict) or replacement.get("backup_id") == backup_id:
            raise PermissionError("backup retention replacement identity invalid")
        successor = _artifact(instance_id, replacement.get("backup_id"))
        size = replacement.get("size_bytes")
        if (type(size) is not int or size <= 0 or successor.stat().st_size != size
                or _digest(successor) != replacement.get("sha256")):
            raise PermissionError("backup retention replacement integrity mismatch")
        _validate_archive_payload(successor)
        if checkpoint is not None:
            if (artifact.stat().st_size != checkpoint["size_bytes"]
                    or _digest(artifact) != checkpoint["sha256"]):
                raise PermissionError("checkpoint retention target integrity mismatch")
            _checkpoint_retention_manifest(record, artifact, backup_id)
            _checkpoint_retention_manifest(record, successor, replacement["backup_id"])
    artifact.unlink()
    return {
        "backup_id": backup_id,
        "artifact_path": str(artifact),
        "already_absent": False,
        **audit,
    }


def apply_backup_commands(
    config: dict[str, Any],
    commands: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    reports = []
    for command in commands[:20]:
        command_id = _safe(command.get("command_id"))
        path = RESULT_ROOT / f"{command_id}.json"
        try:
            previous = json.loads(path.read_text()) if path.exists() else {}
        except Exception:
            previous = {}

        if previous.get("status") in {"completed", "failed"}:
            reports.append(previous)
            continue

        started = _now()
        _write(
            path,
            {
                "command_id": command_id,
                "status": "running",
                "started_at": started,
            },
        )

        try:
            action = str(command.get("action") or "create")
            if action == "create":
                unit_template = str(os.environ.get("CAPIVARA_BACKUP_CREATE_UNIT_TEMPLATE") or "").strip()
                if os.environ.get("CAPIVARA_AGENT_MODE") == "hybrid":
                    instance_id = _safe(command["instance_id"])
                    record, selected_root = _owned(config, instance_id)
                    protected_external = targets_private_storage(record, selected_root, instance_id)
                    if protected_external:
                        if not canonical_record(record, instance_id):
                            raise PermissionError("invalid Hybrid private storage record")
                        if not unit_template:
                            raise PermissionError("Hybrid backup create helper is unavailable")
                elif unit_template:
                    record, selected_root = _owned(config, command["instance_id"])
                    canonical_root = Path("/var/lib/capivara-instances") / _safe(command["instance_id"])
                    protected_external = (
                        selected_root == canonical_root
                        and str(record.get("files_root") or "") == str(canonical_root)
                        and str(record.get("instance_state_root") or "") == str(canonical_root)
                        and str((command.get("policy") or {}).get("consistency") or "live") == "live"
                    )
                else:
                    protected_external = False
                detail = (_create_via_privileged_helper(config, command, unit_template)
                          if protected_external else _create(config, command))
            elif action == "restore":
                detail = _restore(config, command)
            elif action == "delete":
                detail = _delete(config, command)
            else:
                raise ValueError("unsupported backup action")

            report = {
                "command_id": command_id,
                "instance_id": command.get("instance_id"),
                "action": action,
                "status": "completed",
                "started_at": started,
                "completed_at": _now(),
                **detail,
            }
        except Exception as exc:
            report = {
                "command_id": command_id,
                "instance_id": command.get("instance_id"),
                "action": command.get("action"),
                "status": "failed",
                "started_at": started,
                "completed_at": _now(),
                "last_error": str(exc)[:2000],
            }

        _write(path, report)
        reports.append(report)

    return reports


# Keep the reporting window bounded without starving older result receipts.
# The Agent process lives across heartbeats, so subsequent polls advance the window.
_BACKUP_STATE_CURSOR = 0


def backup_state():
    global _BACKUP_STATE_CURSOR

    paths = sorted(RESULT_ROOT.glob("*.json")) if RESULT_ROOT.exists() else []
    if not paths:
        _BACKUP_STATE_CURSOR = 0
        return []

    # Controller accepts at most 500 reports per call. Paginate over *all*
    # receipts rather than returning the same lexicographically last 500,
    # which can permanently hide completed/failed commands after a backlog.
    start = _BACKUP_STATE_CURSOR % len(paths)
    count = min(500, len(paths))
    selected = [paths[(start + index) % len(paths)] for index in range(count)]
    _BACKUP_STATE_CURSOR = (start + count) % len(paths)

    output = []
    for path in selected:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            continue
        if isinstance(value, dict):
            output.append(value)
    return output


__all__ = ["apply_backup_commands", "backup_state"]
