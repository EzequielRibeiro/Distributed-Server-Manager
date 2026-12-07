"""Issue #1066: account for existing Agent backup bytes without deleting archives.

Unindexed, invalid and manifest-only TARs consume physical space just like restorable
archives. This module never follows symlinks, deletes files, or trusts a DB
row in place of an on-disk file. Failed scans are unknown, never zero.
"""
from __future__ import annotations

import json
import os
import stat
import tarfile
import time
import tempfile
from pathlib import Path
from typing import Any

MANIFEST = ".capivara-backup-manifest.json"
MAX_FILES = 200_000
SMALL_ARCHIVE_PROBE_BYTES = 256 * 1024


def _folder(root: Path) -> None:
    if root.is_symlink() or not root.is_dir():
        raise OSError("backup directory unavailable or unsafe")


def workshop_alias_path(root: Path, relative: str) -> Path:
    """Locate a DSM alias slot without resolving any path component."""
    parts = Path(relative).parts
    if (len(parts) != 4 or parts[:2] != ("content", "workshop")
            or not parts[2].startswith("steam-workshop:")
            or not parts[2].removeprefix("steam-workshop:").isascii()
            or not parts[2].removeprefix("steam-workshop:").isdigit()
            or parts[3] != "addons"):
        raise ValueError("invalid DayZ Workshop alias path")
    parent = root
    for part in (*parts[:-1], "Addons"):
        parent /= part
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise ValueError("unsafe DayZ Workshop alias directory")
    return root.joinpath(*parts)


def _is_workshop_addons_alias(path: Path, root: Path) -> bool:
    try:
        workshop_alias_path(root, path.relative_to(root).as_posix())
        # The standalone materializer creates this alias as root. Keep the
        # existing compatibility for noncanonical local fixture/data roots.
        if root.parent == Path("/var/lib/capivara-instances") and path.lstat().st_uid != 0:
            return False
        return os.readlink(path) == "Addons"
    except (OSError, ValueError):
        return False


def _physical_files(root: Path, *, missing_ok: bool = False,
                    allow_shared_hardlinks: bool = False,
                    alias_root: Path | None = None, aliases: list[str] | None = None,
                    directory_fd: int | None = None, max_entries: int = MAX_FILES,
                    deadline: float | None = None, include_links: bool = False):
    seen: set[tuple[int, int]] = set()
    count = 0

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    def walk(path: Path, parent: int, device: int):
        nonlocal count
        with os.scandir(parent) as entries:
            for entry in entries:
                count += 1
                if count > max_entries or (deadline is not None and time.monotonic() >= deadline):
                    raise OSError("storage inventory exceeds safe observation limit")
                child = path / entry.name
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != device:
                    raise OSError("unexpected filesystem in storage inventory")
                if stat.S_ISLNK(info.st_mode):
                    if alias_root is not None and _is_workshop_addons_alias(child, alias_root):
                        # The real sibling Addons tree is counted once. Never
                        # traverse the alias, even when its target is internal.
                        if aliases is not None:
                            aliases.append(child.relative_to(alias_root).as_posix())
                        continue
                    raise OSError("symlink in managed storage tree")
                if stat.S_ISDIR(info.st_mode):
                    fd = os.open(entry.name, flags, dir_fd=parent)
                    try:
                        if not os.path.samestat(info, os.fstat(fd)):
                            raise OSError("storage directory changed during inventory")
                        yield from walk(child, fd, device)
                    finally:
                        os.close(fd)
                elif stat.S_ISREG(info.st_mode):
                    identity = (info.st_dev, info.st_ino)
                    if info.st_nlink > 1 and not allow_shared_hardlinks:
                        # Backup archives must not be shared with other storage
                        # roots; their ownership and retention remain exclusive.
                        raise OSError("shared hardlinked storage cannot be attributed safely")
                    # Instance-private content may hardlink a shared read-only
                    # Workshop cache. Charge the *full* file size to this
                    # instance, even if the inode is also used elsewhere.
                    # Deduplicate only within the inventory we are walking.
                    if include_links or identity not in seen:
                        seen.add(identity)
                        yield child, info
                else:
                    raise OSError("unsupported entry in storage tree")
    if directory_fd is not None:
        yield from walk(root, directory_fd, os.fstat(directory_fd).st_dev)
        return
    try:
        fd = os.open(root, flags)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    try:
        yield from walk(root, fd, os.fstat(fd).st_dev)
    finally:
        os.close(fd)


def _archive_type(path: Path, size: int) -> str:
    if not path.name.endswith((".tar", ".tar.gz", ".tgz")):
        return "other"
    if size > SMALL_ARCHIVE_PROBE_BYTES:
        return "unverified"
    try:
        with tarfile.open(path, "r:*") as archive:
            members = archive.getmembers()
            if any(m.isfile() and m.name != MANIFEST for m in members):
                return "unverified"
            return "manifest_only"
    except (OSError, ValueError, tarfile.TarError, EOFError):
        return "invalid"


def backup_inventory(backup_root: Path, instance_id: str, *, classify: bool = True,
                     directory_fd: int | None = None) -> dict[str, Any]:
    """Inventory every file under one instance backup directory (incl. history).

    A deleted/missing backup directory is zero, but inaccessible or unsafe
    storage is unknown and must block backup creation.
    """
    root = Path(backup_root)
    if root.is_symlink():
        raise OSError("backup storage root is a symlink")
    if root.exists():
        _folder(root)
    elif not root.parent.is_dir():
        raise OSError("backup storage parent unavailable")
    if (not instance_id or len(instance_id) > 191 or
            any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
                for ch in instance_id)):
        raise ValueError("invalid instance ID for backup accounting")
    directory = root / instance_id
    total = files = unverified = invalid = manifest_only = 0
    for path, info in _physical_files(directory, missing_ok=True, directory_fd=directory_fd):
        total += info.st_size
        files += 1
        if classify:
            kind = _archive_type(path, info.st_size)
            if kind == "manifest_only":
                manifest_only += 1
            elif kind == "invalid":
                invalid += 1
            elif kind == "unverified":
                unverified += 1
    return {
        "status": "ok", "bytes": total, "file_count": files,
        "manifest_only_count": manifest_only,
        "invalid_count": invalid,
        "unverified_archive_count": unverified,
        "restorability_confirmed": False,  # inventory alone cannot prove restore
    }



def physical_backup_catalog(backup_root: Path, instance_id: str,
                            *, limit: int = 1024) -> dict[str, Any]:
    """Read-only, bounded, *unverified* archive listing for customer inventory.

    The client sees only names and sizes, never host paths. A file being
    present does not prove it is a valid or restorable backup. Enumeration
    rejects unsafe paths; deletion is a separate authorized operation.
    """
    from datetime import datetime, timezone

    if not instance_id or len(instance_id) > 191 or any(
        ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
        for ch in instance_id
    ) or instance_id in {".", ".."}:
        raise ValueError("invalid instance ID for physical backup catalog")
    if not 1 <= limit <= 2048:
        raise ValueError("physical backup catalog limit out of range")
    base = Path(backup_root)
    if base.is_symlink() or not base.is_dir():
        raise OSError("backup storage root unavailable or unsafe")
    directory = base / instance_id
    if directory.is_symlink():
        raise OSError("backup instance directory is a symlink")
    if not directory.exists():
        return {
            "status": "ok", "instance_id": instance_id, "files": [],
            "total_files": 0, "total_bytes": 0, "truncated": False,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    _folder(directory)
    items = []
    total = 0
    count = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("unsafe physical backup inventory entry")
            count += 1
            if count > MAX_FILES:
                raise OSError("physical backup inventory exceeds safe limit")
            total += info.st_size
            # .tar, .tgz, and .tar.gz are supported by _artifact() and delete.
            filename = entry.name
            suffix = next((ext for ext in (".tar.gz", ".tgz", ".tar")
                           if filename.endswith(ext)), "")
            backup_id = filename[:-len(suffix)] if suffix else None
            if not backup_id or any(
                ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
                for ch in backup_id
            ) or len(backup_id) > 191 or backup_id in {".", ".."}:
                backup_id = None
            items.append({
                "filename": filename,
                "backup_id": backup_id,
                "size_bytes": info.st_size,
                "modified_at": datetime.fromtimestamp(
                    info.st_mtime, timezone.utc
                ).isoformat(),
                "kind": "archive_unverified" if backup_id else "other_file",
                "physical_verification": "not_checked",
            })
    items.sort(key=lambda item: item["modified_at"], reverse=True)
    return {
        "status": "ok",
        "instance_id": instance_id,
        "files": items[:limit],
        "total_files": count,
        "total_bytes": total,
        "truncated": count > limit,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def _managed_directory_kind(root, path):
    name = path.relative_to(root).as_posix()
    if name in {"runtime.migration-stage", ".dsm/pr855-serverpack-stage"}:
        return "staging"
    if name == "runtime.migration-rollback" or (
            name.startswith(".dsm/migration-history/") and name.count("/") == 3
            and path.name == "runtime.migration-rollback"
            and len(path.parent.name) == 24
            and all(c in "0123456789abcdef" for c in path.parent.name)):
        return "recovery"
    if (name.startswith(".dsm/migration-history/") and name.count("/") == 3
            and path.name == "runtime.migration-failed" and path.parent.name.startswith("recovered-")
            and len(path.parent.name) == 34
            and all(c in "0123456789abcdef" for c in path.parent.name[10:])):
        return "recovery"
    return None


_MARKER = ".capivara-managed-storage-"


def stamp_managed_storage(root, path, *, transaction=None, verified_before_ns=None):
    from permission_policy import _open_directory

    root, path = Path(root), Path(path)
    kind = _managed_directory_kind(root, path)
    if os.geteuid() != 0 or kind is None:
        raise PermissionError("managed storage requires privileged transaction custody")
    with (_open_directory(root) as root_fd, _open_directory(path.parent) as fd,
          _open_directory(path) as tree_fd):
        root_info, info = os.fstat(root_fd), os.fstat(tree_fd)
        issued = time.time_ns() if verified_before_ns is None else verified_before_ns
        if (type(issued) is not int or not 0 < issued <= time.time_ns() or info.st_ctime_ns > issued):
            raise PermissionError("managed storage changed after verification")
        receipt = {"kind": kind, "path": path.relative_to(root).as_posix(),
                   "root": [root_info.st_dev, root_info.st_ino], "tree": [info.st_dev, info.st_ino],
                   "issued_ns": issued, "transaction": transaction}
        scratch_fd, scratch = tempfile.mkstemp(prefix=".managed-storage-", dir=f"/proc/self/fd/{fd}")
        try:
            with os.fdopen(scratch_fd, "w", encoding="utf-8") as output:
                json.dump(receipt, output)
                output.flush()
                os.fchmod(output.fileno(), 0o644)
                os.fsync(output.fileno())
            os.replace(Path(scratch).name, _MARKER + path.name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            Path(scratch).unlink(missing_ok=True)


def managed_storage_receipt(parent_fd, root, path, root_info, tree, *, allow_partial=False, transaction=None):
    """Read a root-issued receipt bound to this exact directory and role."""
    marker = os.open(_MARKER + path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=parent_fd)
    with os.fdopen(marker, "rb") as stream:
        meta = os.fstat(stream.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_nlink != 1
                or stat.S_IMODE(meta.st_mode) != 0o644 or not 0 < meta.st_size <= 1024):
            return None
        receipt = json.loads(stream.read(1025))
    if not isinstance(receipt, dict):
        return None
    issued = receipt.pop("issued_ns", None)
    owner_transaction = receipt.pop("transaction", None)
    if transaction is not None and owner_transaction != transaction:
        return None
    if (type(issued) is not int or not 0 < issued <= time.time_ns()
            or (not allow_partial and tree.st_ctime_ns > issued)):
        return None
    if receipt == {"kind": _managed_directory_kind(root, path), "path": path.relative_to(root).as_posix(),
                   "root": [root_info.st_dev, root_info.st_ino], "tree": [tree.st_dev, tree.st_ino]}:
        return issued
    return None


def measure_instance_storage(root, *, aliases=None, deadline=None, max_entries=MAX_FILES):
    """Account once per inode; a link in operational storage always takes precedence."""
    from permission_policy import _open_directory

    root = Path(root)
    managed, witnessed, entries, lineage = {}, {}, {}, {}
    with _open_directory(root) as root_fd:
        root_info = os.fstat(root_fd)
        for path, info in _physical_files(
            root, allow_shared_hardlinks=True, alias_root=root, aliases=aliases,
            directory_fd=root_fd, include_links=True, deadline=deadline, max_entries=max_entries,
        ):
            category = "operational"
            for candidate in path.parents:
                if candidate == root:
                    break
                kind = _managed_directory_kind(root, candidate)
                if kind is None:
                    continue
                if candidate not in managed:
                    managed[candidate] = None
                    try:
                        with (_open_directory(candidate.parent) as fd, _open_directory(candidate) as tree_fd):
                            tree = os.fstat(tree_fd)
                            issued = managed_storage_receipt(fd, root, candidate, root_info, tree)
                            if issued is not None:
                                managed[candidate] = kind
                                witnessed[candidate] = (tree, issued)
                    except (OSError, ValueError):
                        pass
                stamp = witnessed.get(candidate)
                if stamp and info.st_ctime_ns <= stamp[1]:
                    # A later move or write must remain chargeable even inside
                    # an attested tree. Check each containing directory, too.
                    clean = True
                    for directory in path.parents:
                        if not directory.is_relative_to(candidate):
                            break
                        if directory not in lineage:
                            details = directory.lstat()
                            lineage[directory] = details.st_ctime_ns if stat.S_ISDIR(details.st_mode) else None
                        timestamp = lineage[directory]
                        if timestamp is None or timestamp > stamp[1]:
                            clean = False
                            break
                    if clean:
                        category = managed[candidate]
                break
            key = (info.st_dev, info.st_ino)
            prior = entries.get(key)
            if prior is None or category == "operational":
                entries[key] = (category, info.st_size)
        for path, (prior, _) in witnessed.items():
            current = path.lstat()
            if not os.path.samestat(current, prior) or current.st_ctime_ns != prior.st_ctime_ns:
                raise OSError("managed storage tree changed during inventory")
    totals = dict.fromkeys(("operational", "staging", "recovery"), 0)
    for category, size in entries.values():
        totals[category] += size
    return totals


def quota_snapshot(record: dict[str, Any], backup_root: Path, *,
                   classify: bool = False, aliases: list[str] | None = None,
                   backup_directory_fd: int | None = None) -> dict[str, Any]:
    """Snapshot private instance bytes + physical archives with overlap handled."""
    iid = str(record.get("instance_id") or "")
    archives = backup_inventory(backup_root, iid, classify=classify,
                                directory_fd=backup_directory_fd)
    instance_raw = (record.get("instance_state_root") or record.get("files_root")
                    or record.get("configuration_root"))
    if not isinstance(instance_raw, str) or not instance_raw.startswith("/"):
        raise OSError("instance private state root unavailable")
    state_root = Path(instance_raw)
    measured = measure_instance_storage(state_root, aliases=aliases)
    instance_used = sum(measured.values())
    # If the backup directory is already part of the counted instance tree,
    # avoid adding the same bytes twice.
    backup_path = Path(backup_root) / iid
    try:
        nested = backup_path.resolve().is_relative_to(state_root.resolve())
    except (OSError, RuntimeError):
        raise OSError("cannot establish backup path containment") from None
    backup_bytes = int(archives["bytes"])
    private_bytes = max(0, measured["operational"] - backup_bytes) if nested else measured["operational"]
    return {
        **archives,
        "instance_used_bytes": private_bytes,
        "backup_used_bytes": backup_bytes,
        "managed_staging_bytes": measured["staging"],
        "temporary_recovery_bytes": measured["recovery"],
        "total_used_bytes": instance_used if nested else instance_used + backup_bytes,
        "backup_nested_in_instance": nested,
    }


def source_size(paths: list[Path], source_root: Path, *, verify_read=False) -> int:
    """Conservative bound for creating a new TAR (no double counting)."""
    root = Path(source_root).resolve()
    seen: set[tuple[int, int]] = set()
    total = 0
    for candidate in paths:
        item = Path(candidate)
        if not item.resolve().is_relative_to(root):
            raise ValueError("backup source escaped instance root")
        if item.is_file():
            files = [(item, item.stat())]
        else:
            files = _physical_files(
                item, allow_shared_hardlinks=True,
                alias_root=root)
        for path, info in files:
            if verify_read and not os.access(path, os.R_OK, effective_ids=True, follow_symlinks=False):
                raise PermissionError(f"effective backup source read denied: {path}")
            identity = (info.st_dev, info.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
            total += info.st_size
    return total
