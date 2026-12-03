"""Versioned, read-only permission observations for Linux Agent Doctor.

The initial policy covers the standalone Agent's legacy backup lock contract.
It does not authorize repair, access to protected content, or maintenance.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import grp
import os
from pathlib import Path
import pwd
import re
import stat

POLICY_VERSION = 1
STANDALONE_STATE = Path("/var/lib/capivara-agent")
MAX_ENTRIES = 1024
LOCK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,190}\.lock\Z")


@contextmanager
def _open_directory(path: Path):
    """Pin each component; reject symlinks, relative paths and traversal."""
    if not path.is_absolute() or ".." in path.parts or path.anchor != "/":
        raise ValueError("unsafe_directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _metadata(info: os.stat_result) -> dict:
    return {"uid": info.st_uid, "gid": info.st_gid,
            "mode": format(stat.S_IMODE(info.st_mode), "04o"),
            "links": info.st_nlink}


def observe_backup_locks(state_root: Path, *, agent_uid: int, agent_gid: int,
                         limit: int = MAX_ENTRIES) -> dict:
    """Observe metadata, not effective access or a privileged admission lock.

    A root-owned 0600 inode conflicts with backup_client._create's current
    unprivileged O_RDWR contract. Never open, truncate, unlink or chown a lock.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_ENTRIES:
        raise ValueError("invalid_observation_limit")
    report = {
        "policy_version": POLICY_VERSION,
        "scope": "standalone-linux:legacy-backup-create-locks",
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
                          or stat.S_IMODE(info.st_mode) != 0o600):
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


def observe_permission_policy() -> dict:
    """Resolve identities locally; never use a standalone contract for hybrid."""
    state = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", str(STANDALONE_STATE)))
    if os.environ.get("CAPIVARA_AGENT_MODE") == "hybrid" or state != STANDALONE_STATE:
        reason = "identity_policy_not_yet_supported"
    else:
        try:
            agent = pwd.getpwnam("capivara-agent")
            group = grp.getgrnam("capivara-agent")
        except KeyError:
            reason = "agent_identity_unavailable"
        else:
            return observe_backup_locks(state, agent_uid=agent.pw_uid,
                                        agent_gid=group.gr_gid)
    return {"policy_version": POLICY_VERSION,
            "scope": "standalone-linux:legacy-backup-create-locks",
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "status": "unknown", "complete": False, "checked": 0,
            "reason": reason, "findings": []}
