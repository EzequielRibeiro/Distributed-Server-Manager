#!/usr/bin/env python3
"""Game-neutral filesystem transaction for shared game-data updates."""
from __future__ import annotations

import os
import shutil
import stat
from contextlib import ExitStack
import uuid
from pathlib import Path
from typing import Iterable, NamedTuple

from permission_policy import _open_directory, require_content_replace_access, require_replacement_access


def _sibling(target: Path, label: str) -> Path:
    return target.with_name(f".{target.name}.capivara-{label}-{uuid.uuid4().hex}")


def prepare_staging(target: Path) -> Path:
    """Create a private same-filesystem staging tree from the current game data."""
    target = Path(target)
    if target.is_symlink():
        raise ValueError("game-data target must not be a symbolic link")
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = _sibling(target, "update-staging")
    if target.exists() and not target.is_dir():
        raise ValueError("game-data target must be a directory")
    # Reserve a fresh private directory before copying. copytree retains the
    # source mode/timestamps and supported xattrs; game adapters still own
    # runtime-specific ACLs/ownership after the copy.
    staging.mkdir(mode=0o700)
    try:
        if target.exists():
            shutil.copytree(target, staging, symlinks=True, dirs_exist_ok=True)
    except BaseException:
        # An incomplete staging tree is retained when safe cleanup fails.
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return staging


def activate(target: Path, staging: Path) -> Path | None:
    """Atomically switch the staged tree into the canonical target path."""
    target = Path(target).resolve()
    staging = Path(staging).resolve()
    if staging.parent != target.parent or not staging.is_dir():
        raise ValueError("staging must be a sibling directory of target")
    previous = None
    if target.exists():
        previous = _sibling(target, "update-previous")
        os.replace(target, previous)
    try:
        os.replace(staging, target)
    except Exception:
        if previous is not None and previous.exists() and not target.exists():
            os.replace(previous, target)
        raise
    return previous


def rollback(target: Path, previous: Path | None) -> bool:
    """Restore the pre-update tree after a failed post-activation validation."""
    target = Path(target).resolve()
    if previous is None:
        if target.exists():
            require_content_replace_access(target)
            shutil.rmtree(target)
        return True
    previous = Path(previous).resolve()
    if not previous.exists():
        return False
    if previous.parent != target.parent:
        raise ValueError("rollback tree must be a sibling directory of target")
    require_replacement_access(target, previous)
    failed = _sibling(target, "update-failed")
    if target.exists():
        os.replace(target, failed)
    try:
        os.replace(previous, target)
    except Exception:
        if failed.exists() and not target.exists():
            os.replace(failed, target)
        raise
    shutil.rmtree(failed, ignore_errors=True)
    return True


def commit(previous: Path | None) -> None:
    if previous is not None:
        shutil.rmtree(previous, ignore_errors=True)


def cleanup_staging(staging: Path | None) -> None:
    if staging is not None:
        shutil.rmtree(staging, ignore_errors=True)


class ProviderSnapshot(NamedTuple):
    existed: bool
    data: bytes | None
    mode: int | None
    uid: int | None
    gid: int | None
    xattrs: dict[str, bytes] | None


MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_XATTR_BYTES = 256 * 1024


def _allowed_xattr(name: str) -> bool:
    return name == "system.posix_acl_access" or name.startswith("user.")


def _read_xattrs(fd: int) -> dict[str, bytes]:
    values = {}
    size = 0
    for name in os.listxattr(fd):
        if not _allowed_xattr(name):
            raise PermissionError("provider metadata contains unsupported security attributes")
        value = os.getxattr(fd, name)
        size += len(name.encode()) + len(value)
        if size > MAX_XATTR_BYTES:
            raise ValueError("provider metadata xattrs exceed safety bound")
        values[name] = value
    return values


def validate_provider_snapshot(item: ProviderSnapshot) -> None:
    if type(item.existed) is not bool:
        raise ValueError("invalid provider metadata existence")
    if not item.existed:
        if any(value is not None for value in item[1:]):
            raise ValueError("invalid absent provider metadata")
        return
    if (not isinstance(item.data, bytes) or len(item.data) > MAX_MANIFEST_BYTES
            or type(item.mode) is not int or not 0 <= item.mode <= 0o777
            or type(item.uid) is not int or item.uid < 0
            or type(item.gid) is not int or item.gid < 0
            or not isinstance(item.xattrs, dict)):
        raise ValueError("incomplete provider permission snapshot")
    if any(not isinstance(k, str) or not _allowed_xattr(k)
           or not isinstance(v, bytes) for k, v in item.xattrs.items()):
        raise ValueError("unsupported provider metadata attribute")
    if sum(len(k.encode()) + len(v) for k, v in item.xattrs.items()) > MAX_XATTR_BYTES:
        raise ValueError("provider metadata xattrs exceed safety bound")
    # The running service must be capable of restoring the original identity.
    # No privileged chown of foreign-owned files from this runtime path.
    if item.uid != os.geteuid() or item.gid not in {os.getegid(), *os.getgroups()}:
        raise PermissionError("provider metadata identity cannot be restored by service")


def _snapshot_one(path: Path) -> ProviderSnapshot:
    missing = ProviderSnapshot(False, None, None, None, None, None)
    with ExitStack() as stack:
        try:
            parent = stack.enter_context(_open_directory(path.parent))
            pin = os.open(path.name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC,
                          dir_fd=parent)
        except FileNotFoundError:
            return missing
        stack.callback(os.close, pin)
        before = os.fstat(pin)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise PermissionError("unsafe provider metadata inode")
        if before.st_size > MAX_MANIFEST_BYTES:
            raise ValueError("provider metadata exceeds safety bound")
        fd = os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(fd)
            if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                raise PermissionError("provider metadata inode changed")
            data = stream.read(MAX_MANIFEST_BYTES + 1)
            attrs = _read_xattrs(fd)
            after = os.fstat(fd)
            named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if ((before.st_dev, before.st_ino, before.st_ctime_ns, before.st_size)
                    != (after.st_dev, after.st_ino, after.st_ctime_ns, after.st_size)
                    or (after.st_dev, after.st_ino, after.st_ctime_ns)
                    != (named.st_dev, named.st_ino, named.st_ctime_ns)
                    or len(data) != after.st_size):
                raise PermissionError("provider metadata changed during snapshot")
            item = ProviderSnapshot(True, data, stat.S_IMODE(after.st_mode),
                                    after.st_uid, after.st_gid, attrs)
            validate_provider_snapshot(item)
            return item


def snapshot_files(paths: Iterable[Path]) -> dict[str, ProviderSnapshot]:
    return {str(path): _snapshot_one(Path(path)) for path in paths}


def restore_files(snapshot: dict[str, ProviderSnapshot]) -> None:
    """Restore bytes, owner/group, exact mode and supported ACL/xattrs.

    A missing legacy permission receipt is never silently inferred. Restore
    uses a fresh same-directory inode and does not follow a target symlink.
    Each manifest is replaced atomically; a set of manifests is not atomic.
    """
    for name, item in snapshot.items():
        path = Path(name)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid provider metadata path")
        validate_provider_snapshot(item)
    for name, item in snapshot.items():
        path = Path(name)
        try:
            with _open_directory(path.parent) as parent:
                try:
                    existing = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None and (
                        not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1
                        or existing.st_uid != os.geteuid()):
                    raise PermissionError("unsafe provider metadata restore target")
                if not item.existed:
                    if existing is not None:
                        os.unlink(path.name, dir_fd=parent)
                        os.fsync(parent)
                    continue
                temp = f".{path.name}.capivara-restore-{uuid.uuid4().hex}"
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
                try:
                    with os.fdopen(fd, "wb", closefd=False) as stream:
                        stream.write(item.data)
                        stream.flush()
                    if os.fstat(fd).st_gid != item.gid:
                        os.fchown(fd, -1, item.gid)
                    # Clear inherited ACLs/user attributes not in the receipt.
                    for attr in _read_xattrs(fd).keys() - item.xattrs.keys():
                        os.removexattr(fd, attr)
                    os.fchmod(fd, item.mode)
                    for attr, value in item.xattrs.items():
                        os.setxattr(fd, attr, value)
                    info = os.fstat(fd)
                    if ((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
                            != (item.uid, item.gid, item.mode)
                            or _read_xattrs(fd) != item.xattrs):
                        raise PermissionError("provider metadata restore verification failed")
                    os.fsync(fd)
                    os.replace(temp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
                    os.fsync(parent)
                finally:
                    os.close(fd)
                    try:
                        os.unlink(temp, dir_fd=parent)
                    except FileNotFoundError:
                        pass
        except FileNotFoundError:
            if item.existed:
                raise


__all__ = ["activate", "cleanup_staging", "commit", "prepare_staging", "restore_files", "rollback", "snapshot_files", "ProviderSnapshot", "validate_provider_snapshot"]
