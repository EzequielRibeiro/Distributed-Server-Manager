"""Persistent, administratively protected backup lock primitive (#1178).

Provisioning does NOT activate the namespace. A conventional maintenance
transaction must fence all old and new backup consumers before cutover.
No live command or automatic fallback/activation is provided by this module.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat

from permission_policy import _open_directory

LOCK_ROOT = Path("/var/lib/capivara-dsm-permissions")
PROFILES = {"standalone-linux": "standalone-backup.lock",
            "hybrid-linux": "hybrid-backup.lock"}


def _directory_info(info, owner, mode=None):
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner
            or info.st_mode & 0o022
            or (mode is not None and stat.S_IMODE(info.st_mode) != mode)):
        raise PermissionError("unsafe_permission_lock_directory")


def _validate_inode(info, owner, gid):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
            or info.st_gid != gid or info.st_nlink != 1 or info.st_size != 0
            or stat.S_IMODE(info.st_mode) != 0o640):
        raise PermissionError("unsafe_permission_lock_inode")


def _check_location(directory, owner, *, provision=False):
    if directory == LOCK_ROOT:
        if owner != 0 or (provision and os.geteuid() != 0):
            raise PermissionError("production_provision_requires_root")
        for parent in (Path("/"), Path("/var"), Path("/var/lib")):
            _directory_info(parent.lstat(), 0)
    else:
        # Explicit override is for unprivileged disposable tests only.
        # Never allow the privileged code to select an arbitrary live root.
        import tempfile
        temp = Path(tempfile.gettempdir()).resolve()
        if (not directory.is_absolute() or temp not in directory.parents
                or owner != os.geteuid() or ".." in directory.parts):
            raise PermissionError("disposable_permission_lock_root_required")
        _directory_info(directory.parent.lstat(), owner)


@contextmanager
def _folder(directory, owner):
    with _open_directory(directory) as fd:
        _directory_info(os.fstat(fd), owner, 0o755)
        yield fd


def prepare_backup_namespace(profile: str, *, service_gid: int,
                             directory: Path = LOCK_ROOT, owner: int = 0) -> Path:
    """Create only a new fixed inode; never modify an existing lock.

    Host-wide serialisation within each identity profile is deliberate. It
    eliminates dynamic privileged provisioning from Agent-controlled names.
    """
    name = PROFILES[profile]
    directory = Path(directory)
    _check_location(directory, owner, provision=True)
    if os.geteuid() != owner or (directory == LOCK_ROOT and service_gid <= 0):
        raise PermissionError("invalid_permission_lock_identity")
    with _open_directory(directory.parent) as parent:
        _directory_info(os.fstat(parent), owner)
        created = False
        try:
            os.mkdir(directory.name, 0o755, dir_fd=parent)
            created = True
        except FileExistsError:
            pass
        if created:
            # A restrictive installer umask must not block traversal by
            # the two non-root service profiles. Never repair existing dirs.
            with _open_directory(directory) as new:
                _directory_info(os.fstat(new), owner)
                os.fchmod(new, 0o755)
                os.fsync(new)
        with _folder(directory, owner) as fd:
            flags = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            try:
                lock = os.open(name, flags | os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                               0o640, dir_fd=fd)
            except FileExistsError:
                # Validate existing metadata through O_PATH, without opening
                # an attacker-controlled device, FIFO or symbolic link.
                lock = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC,
                               dir_fd=fd)
                try:
                    _validate_inode(os.fstat(lock), owner, service_gid)
                finally:
                    os.close(lock)
            else:
                try:
                    info = os.fstat(lock)
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1:
                        raise PermissionError("unsafe_new_permission_lock")
                    if info.st_gid != service_gid:
                        os.fchown(lock, -1, service_gid)
                    os.fchmod(lock, 0o640)
                    _validate_inode(os.fstat(lock), owner, service_gid)
                    os.fsync(lock)
                finally:
                    os.close(lock)
            os.fsync(fd)
        os.fsync(parent)
    return directory / name


@contextmanager
def trusted_backup_lock(profile: str, *, service_gid: int,
                        directory: Path = LOCK_ROOT, owner: int = 0):
    """Acquire the protected inode read-only; no create, repair or fallback."""
    name = PROFILES[profile]
    directory = Path(directory)
    _check_location(directory, owner)
    if os.geteuid() != owner and service_gid not in {os.getegid(), *os.getgroups()}:
        raise PermissionError("permission_lock_group_required")
    with _folder(directory, owner) as parent:
        pin = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC,
                      dir_fd=parent)
        try:
            expected = os.fstat(pin)
            _validate_inode(expected, owner, service_gid)
            fd = os.open(f"/proc/self/fd/{pin}",
                         os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                _validate_inode(info, owner, service_gid)
                if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
                    raise PermissionError("permission_lock_inode_changed")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise PermissionError("permission_lock_busy") from exc
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                _validate_inode(named, owner, service_gid)
                if (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino):
                    raise PermissionError("permission_lock_inode_changed")
                yield
            finally:
                os.close(fd)
        finally:
            os.close(pin)


def migration_preview(report: dict) -> dict:
    """Classify legacy observations without granting any mutation authority."""
    scope = report.get("scope")
    if scope not in {p + ":legacy-backup-create-locks" for p in PROFILES}:
        raise ValueError("unsupported_permission_migration_scope")
    blockers = []
    for item in report.get("findings", []):
        observed = item.get("observed") or {}
        known_root_lock = (
            item.get("code") == "backup_lock_identity_mismatch"
            and observed.get("uid") == 0 and observed.get("gid") == 0
            and observed.get("mode") == "0600"
            and observed.get("links") == 1 and observed.get("size") == 0
        )
        blockers.append({"resource": item.get("resource"),
                         "classification": ("legacy_root_lock" if known_root_lock
                                            else "requires_review")})
    return {"profile": scope.split(":")[0],
            "observation_complete": report.get("complete") is True,
            "legacy_findings": blockers,
            "action": "preserve_legacy_and_prepare_protected_namespace",
            "activation": "blocked_pending_conventional_cutover",
            "authorized": False}
