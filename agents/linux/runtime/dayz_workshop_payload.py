"""Stage DayZ Workshop content without mutating shared cache inodes."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import grp
import os
from pathlib import Path
import re
import shutil
import stat

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_RESERVE = 2 * 1024**3
_TARGET = re.compile(r"workshop/steam-workshop:[1-9][0-9]{0,19}")
_ACL = {"system.posix_acl_access", "system.posix_acl_default"}


def is_dayz_workshop(game_id, provider, target):
    return (str(game_id or "").strip().lower() == "dayz"
            and str(provider or "").strip().lower() in {"steam", "steam-workshop"}
            and _TARGET.fullmatch(str(target or "")) is not None)


def runtime_group():
    # The installed Linux runtime account and Agent share this group.
    return grp.getgrnam("capivara-agent").gr_gid


@contextmanager
def _open(path, flags, *, dir_fd=None):
    fd = os.open(path, flags, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def _signature(info, *, linked=False):
    fields = (info.st_dev, info.st_ino, info.st_uid, info.st_gid,
              info.st_mode, info.st_size, info.st_mtime_ns)
    # Creating a hardlink legitimately changes ctime/link count.
    return fields if linked else fields + (info.st_ctime_ns, info.st_nlink)


def _owned(info, uid):
    if info.st_uid != uid:
        raise PermissionError("DayZ Workshop provider entry is not Agent-owned")


def _protected(info, uid):
    return info.st_uid == uid and not info.st_mode & 0o022


def _runtime_readable(info, gid):
    return bool(info.st_mode & 0o004 or
                (info.st_gid == gid and info.st_mode & 0o040))


def _linkable(info, uid, gid):
    return (_protected(info, uid) and _runtime_readable(info, gid)
            and not info.st_mode & 0o7000)


def _set_new_permissions(fd, gid, mode):
    # Clear inherited ACLs only on inodes we just created. The shared runtime
    # group must receive exactly the access represented by the new mode.
    for name in _ACL.intersection(os.listxattr(fd)):
        os.removexattr(fd, name)
    if os.fstat(fd).st_gid != gid:
        os.fchown(fd, -1, gid)
    os.fchmod(fd, mode)


def _copy_file(source_fd, info, target, gid):
    if shutil.disk_usage(target.parent).free < info.st_size + _RESERVE:
        raise OSError(errno.ENOSPC, "Insufficient disk space for protected DayZ Workshop copy")
    # Never copy metadata/ACLs from the mutable cache onto a new inode.
    mode = 0o640 | (stat.S_IMODE(info.st_mode) & 0o110)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out, os.fdopen(os.dup(source_fd), "rb") as src:
        shutil.copyfileobj(src, out)
        out.flush()
        if (_signature(os.fstat(source_fd)) != _signature(info)
                or os.fstat(out.fileno()).st_size != info.st_size):
            raise RuntimeError("DayZ Workshop file changed during protected copy")
        _set_new_permissions(out.fileno(), gid, mode)


def _stage_tree(source_fd, destination, uid, gid):
    source_info = os.fstat(source_fd)
    _owned(source_info, uid)
    with _open(destination, _DIRECTORY) as fd:
        _set_new_permissions(fd, gid, 0o700)
    for name in sorted(os.listdir(source_fd)):
        info = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        _owned(info, uid)
        target = destination / name
        if stat.S_ISDIR(info.st_mode):
            with _open(name, _DIRECTORY, dir_fd=source_fd) as child:
                if _signature(os.fstat(child)) != _signature(info):
                    raise RuntimeError("DayZ Workshop directory changed during staging")
                target.mkdir(mode=0o700)
                _stage_tree(child, target, uid, gid)
        elif stat.S_ISREG(info.st_mode):
            with _open(name, _FILE, dir_fd=source_fd) as child:
                if _signature(os.fstat(child)) != _signature(info):
                    raise RuntimeError("DayZ Workshop file changed during staging")
                if _linkable(info, uid, gid) and not _ACL.intersection(os.listxattr(child)):
                    try:
                        os.link(name, target, src_dir_fd=source_fd, follow_symlinks=False)
                    except OSError as exc:
                        if exc.errno != errno.EXDEV:
                            raise
                    else:
                        if (_signature(target.lstat(), linked=True) != _signature(info, linked=True)
                                or _signature(os.fstat(child), linked=True) != _signature(info, linked=True)):
                            raise RuntimeError("DayZ Workshop file changed during hardlink")
                        continue
                _copy_file(child, info, target, gid)
        else:
            raise ValueError("DayZ Workshop source contains an unsafe entry")
    if _signature(os.fstat(source_fd)) != _signature(source_info):
        raise RuntimeError("DayZ Workshop directory changed during staging")
    with _open(destination, _DIRECTORY) as fd:
        _set_new_permissions(fd, gid, 0o750)


def stage_protected_payload(source: Path, payload: Path, *, gid: int):
    """Build a protected payload inside the caller's private transaction.

    Retain safe hardlinks; copy only incompatible inodes or EXDEV files.
    The caller scans the result before atomically activating it, and discards
    the entire private transaction on failure. Never chmod/chown the source.
    """
    uid = os.geteuid()
    if payload.is_symlink() or not payload.is_dir() or any(payload.iterdir()):
        raise ValueError("DayZ Workshop staging destination must be an empty directory")
    _owned(payload.lstat(), uid)
    with _open(source, _DIRECTORY) as fd:
        _stage_tree(fd, payload, uid, gid)


def protected_payload_current(path: Path, *, gid: int) -> bool:
    """Check an existing payload before reusing it for a new desired revision."""
    uid = os.geteuid()
    def failed(error):
        raise error
    try:
        for root, dirs, files in os.walk(path, followlinks=False, onerror=failed):
            root = Path(root)
            info = root.lstat()
            if (not stat.S_ISDIR(info.st_mode) or not _protected(info, uid)
                    or _ACL.intersection(os.listxattr(root, follow_symlinks=False))):
                return False
            for name in dirs + files:
                item = root / name
                info = item.lstat()
                if stat.S_ISLNK(info.st_mode):
                    # The projection creates only this exact relative case alias.
                    alias = os.readlink(item)
                    if (root != path or name != "addons" or alias == "addons"
                            or alias.casefold() != "addons" or alias not in dirs
                            or (root / alias).is_symlink()):
                        return False
                    continue
                if not _protected(info, uid):
                    return False
                if not stat.S_ISDIR(info.st_mode) and (
                        not stat.S_ISREG(info.st_mode) or not _linkable(info, uid, gid)
                        or _ACL.intersection(os.listxattr(item, follow_symlinks=False))):
                    return False
        return path.is_dir() and not path.is_symlink()
    except (OSError, ValueError):
        return False
