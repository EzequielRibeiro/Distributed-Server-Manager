"""Persistent, administratively protected backup lock primitive (#1178).

Provisioning does NOT activate the namespace. A conventional maintenance
transaction must fence all old and new backup consumers before cutover.
No live activation command is provided. A separate root-owned selection receipt
controls runtime routing after a reviewed conventional cutover.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat

from permission_policy import _open_directory

LOCK_ROOT = Path("/var/lib/capivara-dsm-permissions")
SELECTION_ROOT = Path("/etc/capivara-dsm-permissions")
PACKAGE_BACKUP_LOCK_CONTRACT = "protected-v1"
PROFILES = {"standalone-linux": "standalone-backup.lock",
            "hybrid-linux": "hybrid-backup.lock"}


def require_package_contract(manifest, selected):
    """Reject unrecognized backup consumers before replacing installed code."""
    if selected != "protected-v1":
        return
    required = {
        "agent/runtime/permission_policy.py",
        "agent/runtime/permission_lock_migration.py",
        "agent/runtime/permission_lock_cutover.py",
        "agent/runtime/backup_client.py",
        "agent/privileged/create_instance_backup.py",
        "agent/updater/updater.py",
    }
    if (manifest.get("backup_lock_contract") != PACKAGE_BACKUP_LOCK_CONTRACT
            or not required.issubset(manifest.get("required_files", []))):
        raise PermissionError("package does not declare verified protected-v1 backup consumers")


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
                yield [info.st_dev, info.st_ino]
            finally:
                os.close(fd)
        finally:
            os.close(pin)


def _legacy_without_selection(profile):
    # Protected profile inodes are durable evidence outside /etc. Treat a
    # missing receipt alongside one as ambiguous, even after a reinstall.
    try:
        with _folder(LOCK_ROOT, 0) as fd:
            try:
                os.stat(PROFILES[profile], dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return "legacy"
    except FileNotFoundError:
        if not LOCK_ROOT.is_symlink():
            return "legacy"
        raise
    raise PermissionError("permission_namespace_selection_missing_for_prepared_profile")


def selected_backup_namespace(profile: str, *,
                              directory: Path = SELECTION_ROOT,
                              owner: int = 0) -> str:
    """Read an explicit administrative selection, never an Agent input.

    An absent selection on a legacy installation means legacy. A protected
    selection is sticky while the receipt exists: unsafe/missing protected
    lock evidence must never be converted to legacy by this reader.
    Only an offline conventional transaction may change the receipt.
    """
    if profile not in PROFILES:
        raise ValueError("unknown_permission_profile")
    directory = Path(directory)
    if directory == SELECTION_ROOT:
        if owner != 0:
            raise PermissionError("invalid_selection_owner")
        for parent in (Path("/"), Path("/etc")):
            _directory_info(parent.lstat(), 0)
    else:
        _check_location(directory, owner)
    filename = profile + ".selection"
    try:
        folder = directory.lstat()
    except FileNotFoundError:
        return _legacy_without_selection(profile) if directory == SELECTION_ROOT else "legacy"
    _directory_info(folder, owner, 0o755)
    with _folder(directory, owner) as parent:
        try:
            pin = os.open(filename, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC,
                          dir_fd=parent)
        except FileNotFoundError:
            if directory == SELECTION_ROOT:
                try:
                    os.stat(profile + ".cutover.json", dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    return _legacy_without_selection(profile)
                raise PermissionError("permission namespace selection missing for journal")
            return "legacy"
        try:
            meta = os.fstat(pin)
            if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != owner
                    or meta.st_nlink != 1 or stat.S_IMODE(meta.st_mode) != 0o644
                    or meta.st_size not in (7, 13)):
                raise PermissionError("unsafe_permission_namespace_selection")
            fd = os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_CLOEXEC)
            try:
                value = os.read(fd, 32)
                after = os.fstat(fd)
                named = os.stat(filename, dir_fd=parent, follow_symlinks=False)
                if ((meta.st_dev, meta.st_ino, meta.st_ctime_ns)
                        != (after.st_dev, after.st_ino, after.st_ctime_ns)
                        or (after.st_dev, after.st_ino, after.st_ctime_ns)
                        != (named.st_dev, named.st_ino, named.st_ctime_ns)):
                    raise PermissionError("permission_namespace_selection_changed")
            finally:
                os.close(fd)
        finally:
            os.close(pin)
    if value == b"legacy\n":
        return "legacy"
    if value == b"protected-v1\n":
        return "protected-v1"
    raise PermissionError("invalid_permission_namespace_selection")


def read_cutover_journal(parent, profile, *, allow_private=False):
    name = profile + ".cutover.json"
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        modes = (0o640, 0o600) if allow_private else (0o640,)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) not in modes or info.st_size > 262144):
            raise PermissionError("unsafe backup migration journal")
        raw = stream.read(262145)
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (info.st_dev, info.st_ino, info.st_ctime_ns) != (
                named.st_dev, named.st_ino, named.st_ctime_ns):
            raise PermissionError("backup migration journal changed")
        try:
            journal = json.loads(raw)
        except ValueError as exc:
            raise PermissionError("invalid backup migration journal") from exc
        if not isinstance(journal, dict) or journal.get("profile") != profile:
            raise PermissionError("invalid backup migration profile")
        identity = journal.get("identity")
        if (not isinstance(identity, list) or len(identity) != 2
                or any(type(value) is not int or value <= 0 for value in identity)
                or (stat.S_IMODE(info.st_mode) == 0o640 and info.st_gid != identity[1])):
            raise PermissionError("invalid backup migration identity")
        return journal


def cutover_layout(parent, journal):
    live = os.stat("backup-create-locks", dir_fd=parent, follow_symlinks=False)
    retained = os.stat("backup-create-locks.ppm-retained", dir_fd=parent, follow_symlinks=False)
    protected = stat.S_ISREG(live.st_mode)
    marker, old = (live, retained) if protected else (retained, live)
    if (not stat.S_ISDIR(old.st_mode) or [old.st_dev, old.st_ino] != journal.get("directory")
            or [old.st_uid, old.st_gid] != journal.get("identity") or old.st_mode & 0o022
            or not stat.S_ISREG(marker.st_mode)
            or [marker.st_dev, marker.st_ino] != journal.get("barrier")
            or marker.st_uid != 0 or marker.st_gid != 0 or marker.st_nlink != 1
            or marker.st_size != 0 or stat.S_IMODE(marker.st_mode) != 0o400):
        raise PermissionError("legacy directory or namespace barrier identity changed")
    return protected


def require_cutover_evidence(profile, state, selected, *, identity=None, locked_inode=None,
                             resolve_identity=None):
    try:
        with _folder(SELECTION_ROOT, 0) as admin:
            journal = read_cutover_journal(admin, profile)
            if journal is None:
                try:
                    os.stat(profile + ".selection", dir_fd=admin, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise PermissionError("explicit backup selection is missing its journal")
    except FileNotFoundError:
        journal = None
    if journal is None:
        if selected != "legacy" or _legacy_without_selection(profile) != "legacy":
            raise PermissionError("backup migration journal is missing")
        try:
            state.lstat()
        except FileNotFoundError:
            return
        with _open_directory(state) as parent:
            try:
                os.stat("backup-create-locks.ppm-retained", dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise PermissionError("retained legacy evidence without migration journal")
    with _open_directory(state) as parent:
        if resolve_identity is not None:
            identity = resolve_identity()
        recorded_identity = journal.get("identity")
        if (journal.get("phase") != "complete" or journal.get("target") != selected
                or journal.get("previous") != "legacy"
                or (identity is not None and list(identity) != recorded_identity)
                or cutover_layout(parent, journal) != (selected == "protected-v1")):
            raise PermissionError("backup migration evidence disagrees with selection")
        expected = journal.get("protected_inode")
        if selected == "protected-v1" or expected is not None:
            with _folder(LOCK_ROOT, 0) as folder:
                info = os.stat(PROFILES[profile], dir_fd=folder, follow_symlinks=False)
                _validate_inode(info, 0, recorded_identity[1])
                if ([info.st_dev, info.st_ino] != expected
                        or (locked_inode is not None and locked_inode != expected)):
                    raise PermissionError("protected backup lock inode changed")
    if selected_backup_namespace(profile) != selected:
        raise PermissionError("backup namespace selection changed")


def observe_protected_namespace(profile: str, *, service_gid: int,
                                directory: Path = LOCK_ROOT,
                                owner: int = 0) -> dict:
    """Metadata-only observation; never contend for the operational lock."""
    from datetime import datetime, timezone
    name = PROFILES[profile]
    directory = Path(directory)
    result = {"policy_version": 1, "scope": profile + ":protected-backup-lock",
              "observed_at": datetime.now(timezone.utc).isoformat(),
              "status": "unknown", "complete": False, "checked": 0,
              "namespace": "protected-v1", "findings": []}
    try:
        _check_location(directory, owner)
        with _folder(directory, owner) as parent:
            pin = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC,
                          dir_fd=parent)
            try:
                meta = os.fstat(pin)
                _validate_inode(meta, owner, service_gid)
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                _validate_inode(named, owner, service_gid)
                if (meta.st_dev, meta.st_ino, meta.st_ctime_ns) != (
                        named.st_dev, named.st_ino, named.st_ctime_ns):
                    raise PermissionError("permission_lock_inode_changed")
                result.update(status="consistent", complete=True, checked=1)
            finally:
                os.close(pin)
    except (PermissionError, FileNotFoundError):
        result.update(status="divergent", reason="protected_namespace_missing_or_unsafe")
        result["findings"].append({"code": "protected_backup_lock_unavailable",
                                   "resource": name})
    except OSError:
        result["reason"] = "protected_namespace_observation_unavailable"
    return result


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
