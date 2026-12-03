"""Versioned Linux permission observations and scoped preventive checks.

Legacy lock coordination is not a privileged authorization boundary.
This module does not repair existing metadata or authorize maintenance.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import grp
import logging
import fcntl
import errno
import os
from pathlib import Path
import pwd
import re
import stat
import time

POLICY_VERSION = 1
STANDALONE_STATE = Path("/var/lib/capivara-agent")
MAX_ENTRIES = 1024
LOCK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,190}\.lock\Z")


@contextmanager
def _open_directory(path: Path, *, readable: bool = True):
    """Pin each component; reject symlinks, relative paths and traversal."""
    if not path.is_absolute() or ".." in path.parts or path.anchor != "/":
        raise ValueError("unsafe_directory")
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for index, component in enumerate(path.parts[1:], 1):
            mode = (os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
                    if readable and index == len(path.parts)-1 else flags)
            child = os.open(component, mode, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _metadata(info: os.stat_result) -> dict:
    return {"uid": info.st_uid, "gid": info.st_gid,
            "mode": format(stat.S_IMODE(info.st_mode), "04o"),
            "links": info.st_nlink, "size": info.st_size}


def observe_backup_locks(state_root: Path, *, agent_uid: int, agent_gid: int,
                         limit: int = MAX_ENTRIES, profile: str = "standalone-linux") -> dict:
    """Observe metadata, not effective access or a privileged admission lock.

    A root-owned 0600 inode conflicts with backup_client._create's current
    unprivileged O_RDWR contract. Never open, truncate, unlink or chown a lock.
    """
    if profile not in ("standalone-linux", "hybrid-linux"):
        raise ValueError("unknown_permission_profile")
    if type(limit) is not int or not 1 <= limit <= MAX_ENTRIES:
        raise ValueError("invalid_observation_limit")
    report = {
        "policy_version": POLICY_VERSION,
        "scope": profile + ":legacy-backup-create-locks",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "status": "unknown",
        "complete": False,
        "checked": 0,
        "findings": [],
    }
    findings = report["findings"]
    directory = Path(state_root) / "backup-create-locks"
    try:
        with _open_directory(directory) as fd:
            info = os.fstat(fd)
            if (info.st_uid != agent_uid or info.st_gid != agent_gid
                    or stat.S_IMODE(info.st_mode) & 0o022
                    or stat.S_IMODE(info.st_mode) & 0o700 != 0o700):
                findings.append({"code": "backup_lock_directory_metadata",
                                 "resource": "backup-create-locks",
                                 "observed": _metadata(info)})
            with os.scandir(fd) as entries:
                for entry in entries:
                    if report["checked"] >= limit:
                        report["reason"] = "observation_limit"
                        break
                    report["checked"] += 1
                    if not LOCK_NAME.fullmatch(entry.name):
                        findings.append({"code": "unexpected_lock_entry",
                                         "resource": "backup-create-locks"})
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        report["reason"] = "entry_unavailable"
                        continue
                    resource = "backup-create-locks/" + entry.name
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        findings.append({"code": "unsafe_backup_lock_inode",
                                         "resource": resource})
                    elif (info.st_uid != agent_uid or info.st_gid != agent_gid
                          or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != 0):
                        findings.append({
                            "code": "backup_lock_identity_mismatch",
                            "resource": resource,
                            "observed": _metadata(info),
                            "expected": {"uid": agent_uid, "gid": agent_gid,
                                         "mode": "0600", "links": 1},
                        })
                else:
                    report["complete"] = "reason" not in report
    except (OSError, ValueError):
        report["reason"] = "lock_directory_unavailable_or_unsafe"
    if findings:
        report["status"] = "divergent"
    elif report["complete"]:
        report["status"] = "consistent"
    return report


def _hybrid_identity(root: Path) -> tuple[int, int]:
    """Read only the two service identity declarations, never source config."""
    fields = {"DSM_USER": [], "DSM_GROUP": []}
    with _open_directory(root / "config") as parent:
        fd = os.open("dsm.conf", os.O_RDONLY | os.O_NOFOLLOW |
                     os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 262144:
                raise ValueError("invalid_hybrid_config")
            for line in stream:
                for key in fields:
                    if line.startswith(key + "="):
                        match = re.fullmatch(key + r'="([A-Za-z_][A-Za-z0-9_.-]*)"\n?', line)
                        if match is None:
                            raise ValueError("invalid_hybrid_identity")
                        fields[key].append(match.group(1))
    if any(len(values) != 1 for values in fields.values()):
        raise ValueError("ambiguous_hybrid_identity")
    uid = pwd.getpwnam(fields["DSM_USER"][0]).pw_uid
    gid = grp.getgrnam(fields["DSM_GROUP"][0]).gr_gid
    if uid == 0 or gid == 0:
        raise ValueError("unsafe_hybrid_identity")
    return uid, gid


def installed_permission_identity(state: Path, profile: str) -> tuple[int, int]:
    if backup_profile(state) != profile:
        raise ValueError("identity_policy_not_yet_supported")
    if profile == "hybrid-linux":
        return _hybrid_identity(Path(os.environ.get("CAPIVARA_DSM_ROOT", "/opt/dsm")))
    uid = pwd.getpwnam("capivara-agent").pw_uid
    gid = grp.getgrnam("capivara-agent").gr_gid
    if uid <= 0 or gid <= 0:
        raise ValueError("unsafe_standalone_identity")
    return uid, gid


RESOURCE_DIRECTORIES = {
    "backup-archives": ("backups", 0o700),
    "restore-operations": ("privileged-backup-restore", 0o700),
    "staging-workspaces": ("instance-workspaces", 0o700),
    "operational-results": ("instance-results", 0o700),
    "shared-game-data": ("game-data", None),
}


def observe_resource_roots(state, uid, gid):
    """Inspect canonical roots without asserting recursive or sandbox access."""
    resources = []
    for resource, (directory, mode) in RESOURCE_DIRECTORIES.items():
        result = {"resource": resource, "status": "unknown", "coverage": "root_metadata",
                  "expected": {"uid": uid, "gid": gid}}
        if mode is not None:
            result["expected"]["mode"] = f"{mode:04o}"
        try:
            with _open_directory(state / directory) as fd:
                info = os.fstat(fd)
                result["observed"] = _metadata(info)
                if ((info.st_uid, info.st_gid) != (uid, gid) or info.st_mode & 0o022
                        or mode is not None and stat.S_IMODE(info.st_mode) != mode):
                    result["status"] = "divergent"
                else:
                    result["status"] = "metadata_observed"
                if (os.geteuid(), os.getegid()) == (uid, gid) and uid != 0:
                    result["coverage"] = "service_root_access"
                    if not os.access(".", os.R_OK | os.W_OK | os.X_OK,
                                     dir_fd=fd, effective_ids=True):
                        result["status"] = "divergent"
                    elif result["status"] == "metadata_observed":
                        result["status"] = "access_verified"
        except (OSError, ValueError):
            pass
        resources.append(result)
    # These trees depend on content/provider or instance-specific identities.
    # The host-root scan does not substitute for their effective-access checks.
    for resource in ("private-instances", "workshop-mods", "dlc", "rollback-trees"):
        resources.append({"resource": resource, "status": "unknown", "coverage": "unverified"})
    return resources


def observe_permission_policy() -> dict:
    """Scope the observation to the installed service identity for each profile."""
    state = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", str(STANDALONE_STATE)))
    profile = "hybrid-linux" if os.environ.get("CAPIVARA_AGENT_MODE") == "hybrid" else "standalone-linux"
    try:
        uid, gid = installed_permission_identity(state, profile)
        from permission_lock_migration import (
            observe_protected_namespace, require_cutover_evidence, selected_backup_namespace,
        )
        selected = selected_backup_namespace(profile)
        if selected == "protected-v1":
            report = observe_protected_namespace(profile, service_gid=gid)
            try:
                require_cutover_evidence(profile, state, selected, identity=(uid, gid))
            except OSError:
                report.update(status="divergent", complete=False, reason="cutover_evidence_unavailable")
                report["findings"] = [{"code": "protected_backup_lock_unavailable",
                                       "resource": profile.split("-", 1)[0] + "-backup.lock"}]
        else:
            require_cutover_evidence(profile, state, selected, identity=(uid, gid))
            report = observe_backup_locks(state, agent_uid=uid, agent_gid=gid, profile=profile)
            report["namespace"] = "legacy"
        report["resources"] = observe_resource_roots(state, uid, gid)
        report["command_version"] = 1
        return report
    except (KeyError, OSError, ValueError, UnicodeError):
        reason = "identity_policy_unavailable"
    return {"policy_version": POLICY_VERSION,
            "scope": profile + ":legacy-backup-create-locks",
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "status": "unknown", "complete": False, "checked": 0,
            "reason": reason, "findings": []}


_periodic_reports = {}


def permission_audit_interval() -> int:
    try:
        return min(1440, max(5, int(os.environ.get("CAPIVARA_PERMISSION_AUDIT_MINUTES", "60"))))
    except ValueError:
        return 60


def immediate_permission_report() -> dict:
    """Read-only command path, independent of opt-in periodic repairs."""
    report = observe_permission_policy()
    report["audit_interval_minutes"] = permission_audit_interval()
    return report


def execute_permission_command(command, ownership_check):
    action = command["action"]
    if action == "audit":
        return immediate_permission_report()
    if action not in {"preview", "apply"}:
        raise ValueError("invalid permission command")
    state = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", str(STANDALONE_STATE)))
    profile = backup_profile(state)
    results = []
    for item in command["targets"][:16]:
        resource = item["resource"]
        instance = resource.removeprefix("backup-create-locks/").removesuffix(".lock")
        result = {"resource": resource, "status": "blocked"}
        if profile and resource == f"backup-create-locks/{instance}.lock":
            try:
                ownership_check(instance)
                repair = reconcile_legacy_lock(
                    state, profile, instance, apply=action == "apply", preview_token=item.get("token"),
                )
                if action == "preview" and repair["eligible"]:
                    result.update(status="eligible", token=repair["token"],
                                  previous=repair["previous"])
                elif action == "apply" and repair["validated"]:
                    result["status"] = "validated"
            except (LookupError, OSError, ValueError):
                pass
        results.append(result)
    report = immediate_permission_report()
    report["command_results"] = results
    report["validated_repairs"] = [item["resource"] for item in results if item["status"] == "validated"]
    return report


def periodic_permission_report(agent_id: str, *, owned_instances=()) -> dict:
    """Cache a bounded audit independently of the heartbeat frequency."""
    interval = permission_audit_interval()
    now = time.monotonic()
    cached = _periodic_reports.get(agent_id)
    if cached and now < cached[0]:
        return cached[1]
    report = observe_permission_policy()
    if owned_instances and os.environ.get("CAPIVARA_PERMISSION_AUTO_REPAIR") == "1":
        repairs = reconcile_agent_locks(report, owned_instances, apply=True)
        validated = [item["resource"] for item in repairs if item.get("changed") and item.get("validated")]
        if validated:
            report = observe_permission_policy()
            report["validated_repairs"] = validated
        for item in repairs:
            logging.getLogger(__name__).info("permission reconciliation agent=%s receipt=%s", agent_id, item)
    report["audit_interval_minutes"] = interval
    _periodic_reports[agent_id] = (now + interval * 60, report)
    return report


def reconcile_legacy_lock(state: Path, profile: str, instance_id: str, *, apply: bool, preview_token=None) -> dict:
    """Reconcile one deterministic service-owned mode drift under its own flock."""
    from permission_lock_migration import require_cutover_evidence, selected_backup_namespace
    name = instance_id + ".lock"
    if not LOCK_NAME.fullmatch(name):
        raise ValueError("unsafe backup lock identifier")
    uid, gid = installed_permission_identity(state, profile)
    if uid <= 0 or (os.geteuid(), os.getegid()) != (uid, gid):
        raise PermissionError("run reconciliation as the installed Agent service identity")
    if selected_backup_namespace(profile) != "legacy":
        raise PermissionError("legacy repair is unavailable on the selected namespace")
    require_cutover_evidence(profile, state, "legacy", identity=(uid, gid))
    with _open_directory(state / "backup-create-locks") as parent:
        directory = os.fstat(parent)
        if (directory.st_uid, directory.st_gid) != (uid, gid) or directory.st_mode & 0o022:
            raise PermissionError("unsafe backup lock directory")
        pin = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
        try:
            before = os.fstat(pin)
            mode = stat.S_IMODE(before.st_mode)
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != 0
                    or (before.st_uid, before.st_gid) != (uid, gid) or mode not in (0o400, 0o640, 0o600)):
                raise PermissionError("lock metadata requires administrative review")
            fd = os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                token = (before.st_dev, before.st_ino, before.st_ctime_ns)
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                current = os.fstat(fd)
                if any((item.st_dev, item.st_ino, item.st_ctime_ns) != token for item in (named, current)):
                    raise PermissionError("backup lock changed during reconciliation")
                if mode != 0o600 and "system.posix_acl_access" in os.listxattr(fd):
                    raise PermissionError("backup lock ACL requires administrative review")
                evidence = ":".join(str(value) for value in token)
                if (preview_token is not None and preview_token != evidence
                        and not (mode == 0o600 and preview_token.split(":")[:2] == evidence.split(":")[:2])):
                    raise PermissionError("backup lock preview is stale")
                if apply:
                    require_cutover_evidence(profile, state, "legacy", identity=(uid, gid))
                    if selected_backup_namespace(profile) != "legacy":
                        raise PermissionError("backup namespace changed before reconciliation")
                    if mode != 0o600:
                        os.fchmod(fd, 0o600)
                    try:
                        os.fsync(fd)
                        opened = os.open(f"/proc/self/fd/{pin}", os.O_RDWR | os.O_CLOEXEC)
                        try:
                            after = os.fstat(opened)
                            named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                            if (not _lock_metadata_matches(after, uid, gid)
                                    or (after.st_dev, after.st_ino) != (named.st_dev, named.st_ino)):
                                raise PermissionError("backup lock verification failed")
                        finally:
                            os.close(opened)
                    except OSError:
                        if mode != 0o600:
                            os.fchmod(fd, mode)
                            os.fsync(fd)
                        raise
                    _periodic_reports.clear()
                return {"resource": "backup-create-locks/" + name, "previous": _metadata(before),
                        "expected_mode": "0600", "changed": apply and mode != 0o600,
                        "validated": apply, "eligible": mode != 0o600, "token": evidence}
            finally:
                os.close(fd)
        finally:
            os.close(pin)


def reconcile_agent_locks(report, owned_instances, *, apply):
    """Run a bounded reconciliation of known, owned legacy lock discrepancies."""
    if report.get("namespace") != "legacy" or not report.get("complete"):
        return []
    state = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", str(STANDALONE_STATE)))
    profile = backup_profile(state)
    if report.get("scope") != f"{profile}:legacy-backup-create-locks":
        return []
    owned = set(owned_instances)
    results = []
    for entry in report["findings"]:
        expected = entry.get("expected") or {}
        observed = entry.get("observed") or {}
        resource = entry["resource"]
        instance = resource.removeprefix("backup-create-locks/").removesuffix(".lock")
        if (entry["code"] != "backup_lock_identity_mismatch" or instance not in owned
                or observed.get("mode") not in {"0400", "0640"}
                or observed.get("uid") != expected.get("uid")
                or observed.get("gid") != expected.get("gid")):
            continue
        if len(results) == 16:
            break
        try:
            results.append(reconcile_legacy_lock(state, profile, instance, apply=apply))
        except (OSError, ValueError):
            results.append({"resource": resource, "changed": False, "validated": False,
                            "reason": "reconciliation_blocked"})
    return results


def _lock_metadata_matches(info, uid, gid):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and info.st_uid == uid and info.st_gid == gid
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size == 0)


@contextmanager
def _legacy_backup_create_lock(state_root: Path, instance_id: str, *,
                       existing_identity: tuple[int, int] | None = None,
                       nonblocking: bool = False):
    """Use the existing per-instance inode; the root helper must never create it.

    All legacy callers remain in the same lock namespace. Agent-owned storage
    can be changed by the Agent and is NOT a root trust or isolation boundary.
    No ownership changes, unlink, truncation, or privileged writes to an inode.
    """
    name = instance_id + ".lock"
    if not LOCK_NAME.fullmatch(name):
        raise ValueError("unsafe backup lock identifier")
    directory = Path(state_root) / "backup-create-locks"
    if existing_identity is None:
        if Path(state_root) == STANDALONE_STATE and os.geteuid() == 0:
            raise PermissionError("standalone backup lock must be created by Agent")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        uid, gid = os.geteuid(), os.getegid()
    else:
        uid, gid = existing_identity
        if os.geteuid() != 0:
            raise PermissionError("privileged backup lock opener requires root")
    with _open_directory(directory) as parent:
        info = os.fstat(parent)
        if (info.st_uid != uid or info.st_gid != gid
                or stat.S_IMODE(info.st_mode) & 0o022):
            raise PermissionError("backup_lock_directory_metadata: " + instance_id)
        common = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        fd = None
        try:
            if existing_identity is None:
                try:
                    fd = os.open(name, common | os.O_RDWR | os.O_CREAT | os.O_EXCL,
                                 0o600, dir_fd=parent)
                except FileExistsError:
                    fd = os.open(name, common | os.O_RDWR, dir_fd=parent)
            else:
                # Inspect the pinned inode before opening it as root. Never
                # open a device/FIFO or resolve an Agent-controlled link.
                pin = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC,
                              dir_fd=parent)
                try:
                    pinned = os.fstat(pin)
                    if not _lock_metadata_matches(pinned, uid, gid):
                        raise PermissionError("backup_lock_identity_mismatch: " + instance_id)
                    fd = os.open(f"/proc/self/fd/{pin}",
                                 os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
                    actual = os.fstat(fd)
                    if (actual.st_dev, actual.st_ino) != (pinned.st_dev, pinned.st_ino):
                        raise PermissionError("backup_lock_inode_changed: " + instance_id)
                finally:
                    os.close(pin)
            opened = os.fstat(fd)
            if not _lock_metadata_matches(opened, uid, gid):
                raise PermissionError("backup_lock_identity_mismatch: " + instance_id)
            fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if ((opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
                    or not _lock_metadata_matches(current, uid, gid)):
                raise PermissionError("backup_lock_inode_changed: " + instance_id)
        except BlockingIOError as exc:
            if fd is not None:
                os.close(fd)
            raise PermissionError("backup_lock_busy: " + instance_id) from exc
        except BaseException as exc:
            if fd is not None:
                os.close(fd)
            if isinstance(exc, PermissionError) and exc.errno == errno.EACCES:
                raise PermissionError("backup_lock_access_denied: " + instance_id) from exc
            raise
        try:
            yield
        finally:
            os.close(fd)


def backup_profile(state_root: Path) -> str | None:
    """Recognize installed state roots, not arbitrary command-supplied paths."""
    state = Path(state_root)
    hybrid = os.environ.get("CAPIVARA_AGENT_MODE") == "hybrid"
    if state == STANDALONE_STATE:
        if hybrid:
            raise PermissionError("backup_profile_state_mismatch")
        return "standalone-linux"
    root = Path(os.environ.get("CAPIVARA_DSM_ROOT", "/opt/dsm"))
    if root.is_absolute() and state == root / "runtime/hybrid-agent-state":
        if not hybrid:
            raise PermissionError("backup_profile_state_mismatch")
        return "hybrid-linux"
    return None


@contextmanager
def backup_create_lock(state_root: Path, instance_id: str, *,
                       existing_identity: tuple[int, int] | None = None,
                       nonblocking: bool = False):
    """One dispatch for normal backup, privileged helper and update preflight.

    Root selects the installed contract outside Agent-writable state. No
    fallback on protected acquisition error. Activation requires a separate
    conventional maintenance cutover with every old consumer drained.
    """
    if not LOCK_NAME.fullmatch(instance_id + ".lock"):
        raise ValueError("unsafe backup lock identifier")
    from permission_lock_migration import require_cutover_evidence, selected_backup_namespace, trusted_backup_lock
    profile = backup_profile(state_root)
    selected = selected_backup_namespace(profile) if profile else None
    if profile:
        require_cutover_evidence(profile, state_root, selected)
    if selected == "protected-v1":
        uid, gid = installed_permission_identity(state_root, profile)
        if uid <= 0 or gid <= 0:
            raise PermissionError("invalid_backup_service_identity")
        if existing_identity is not None:
            if (profile != "standalone-linux" or os.geteuid() != 0
                    or existing_identity != (uid, gid)):
                raise PermissionError("backup_privileged_identity_mismatch")
        elif os.geteuid() != uid or os.getegid() != gid:
            raise PermissionError("backup_service_identity_mismatch")
        with trusted_backup_lock(profile, service_gid=gid) as locked_inode:
            require_cutover_evidence(profile, state_root, selected,
                                     identity=(uid, gid), locked_inode=locked_inode)
            yield
        return
    with _legacy_backup_create_lock(state_root, instance_id,
                                    existing_identity=existing_identity,
                                    nonblocking=nonblocking):
        if profile:
            if selected_backup_namespace(profile) != "legacy":
                raise PermissionError("backup namespace changed while acquiring legacy lock")
            require_cutover_evidence(profile, state_root, selected)
        yield


def require_backup_lock_access(state_root: Path, instance_id: str) -> None:
    """Acquire/release before game stop; actual operation reacquires and checks."""
    with backup_create_lock(state_root, instance_id, nonblocking=True):
        pass


def require_directory_access(path: Path, mode: int) -> int:
    """Check effective access to the pinned directory in this mount namespace."""
    with _open_directory(path) as fd:
        if not os.access(".", mode, dir_fd=fd, effective_ids=True):
            raise PermissionError(f"effective directory access denied: {path}")
        return os.fstat(fd).st_dev


def require_replacement_access(target: Path, incoming: Path) -> None:
    """Check both sides of an atomic swap, including future rollback cleanup."""
    require_content_replace_access(target)
    require_content_replace_access(incoming)
    target_device = require_directory_access(target.parent, os.W_OK | os.X_OK)
    if require_directory_access(incoming, os.R_OK | os.W_OK | os.X_OK) != target_device:
        raise PermissionError("replacement tree is on a different filesystem")


def require_content_replace_access(target: Path, *, max_entries: int = 100000,
                                   reject_pending_content: bool = False) -> None:
    """Check current identity can remove the old tree before stopping a game.

    No destructive probes, permission changes or traversal through symlinks.
    This is a bounded access snapshot, not a promise against concurrent drift.
    """
    if type(max_entries) is not int or not 1 <= max_entries <= 100000:
        raise ValueError("invalid content preflight bound")
    target = Path(target)
    uid = os.geteuid()
    count = 0

    def writable_directory(fd, resource):
        if not os.access(".", os.R_OK | os.W_OK | os.X_OK,
                         dir_fd=fd, effective_ids=True):
            raise PermissionError("content_cleanup_access_denied: " + resource)

    def sticky_check(parent, info, resource):
        if parent.st_mode & stat.S_ISVTX and uid not in (0, parent.st_uid, info.st_uid):
            raise PermissionError("content_cleanup_sticky_directory: " + resource)

    with _open_directory(target.parent) as parent:
        writable_directory(parent, "content_parent")
        parent_info = os.fstat(parent)
        try:
            info = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        sticky_check(parent_info, info, "content_target")
        if stat.S_ISLNK(info.st_mode):
            raise PermissionError("content_target_symlink")
        if not stat.S_ISDIR(info.st_mode):
            if not stat.S_ISREG(info.st_mode):
                raise PermissionError("content_target_unsupported_type")
            return

    def walk(fd, depth):
        nonlocal count
        if depth > 128:
            raise PermissionError("content_cleanup_depth_limit")
        info = os.fstat(fd)
        writable_directory(fd, "content_directory")
        with os.scandir(fd) as entries:
            for entry in entries:
                count += 1
                if count > max_entries:
                    raise PermissionError("content_cleanup_observation_limit")
                if reject_pending_content and entry.name.endswith(".c4-old"):
                    raise PermissionError("unfinished content transaction detected (.c4-old)")
                child = entry.stat(follow_symlinks=False)
                sticky_check(info, child, "content_entry")
                if child.st_dev != info.st_dev:
                    raise PermissionError("content_cleanup_filesystem_boundary")
                if stat.S_ISDIR(child.st_mode):
                    sub = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY |
                                  os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                    try:
                        pinned = os.fstat(sub)
                        if (pinned.st_dev, pinned.st_ino) != (child.st_dev, child.st_ino):
                            raise PermissionError("content_cleanup_inode_changed")
                        walk(sub, depth + 1)
                    finally:
                        os.close(sub)
                elif not (stat.S_ISREG(child.st_mode) or stat.S_ISLNK(child.st_mode)):
                    raise PermissionError("content_cleanup_unsupported_type")
                # Symlink leaves are unlinked by rmtree, never traversed.

    with _open_directory(target) as fd:
        pinned = os.fstat(fd)
        if (pinned.st_dev, pinned.st_ino) != (info.st_dev, info.st_ino):
            raise PermissionError("content_target_inode_changed")
        if pinned.st_dev != parent_info.st_dev:
            raise PermissionError("content_cleanup_filesystem_boundary")
        walk(fd, 0)
