"""Read-only DayZ log-retention inventory and planning (Linux).

No unlink, rename, compression, scheduler, or privilege escalation is provided
here. A trusted runtime adapter must independently prove closed identities and
supply investigation holds before a future executor can act. Age alone does
not establish that a log is closed. Filename allowlist is intentionally narrow.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import os
from pathlib import Path
import re
import stat

DEFAULT_RETENTION = {
    "log": (7, 100),
    "rpt": (7, 50),
    "adm": (30, None),
    "mdmp": (3, 5),
}
_NAME = re.compile(
    r"DayZServer(?:_x64)?_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})\.(log|rpt|adm|mdmp)",
    re.IGNORECASE,
)
_MAX_ENTRIES = 50000
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# The private instance root is intentionally search-only for the Agent (0710).
# Pin it without listing it; only the fixed profiles child needs read access.
_ROOT_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _kind(name):
    match = _NAME.fullmatch(name)
    if not match:
        return None
    try:
        datetime.strptime(match[1], "%Y-%m-%d_%H-%M-%S")
    except ValueError:
        return None
    return match[2].lower()


def _policy(overrides):
    result = dict(DEFAULT_RETENTION)
    if overrides is not None:
        if not isinstance(overrides, dict) or set(overrides) - set(result):
            raise ValueError("unknown log retention policy")
        result.update(overrides)
    for days, count in result.values():
        if type(days) is not int or not 1 <= days <= 3650:
            raise ValueError("invalid retention days")
        if count is not None and (type(count) is not int or not 1 <= count <= 50000):
            raise ValueError("invalid retention count")
    return result


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def plan_dayz_logs(instance_root, *, now_ns, closed_identities=(), investigation_holds=(),
                  administrative_retention_authorized=False, overrides=None):
    """Return a bounded, deterministic dry-run receipt, never mutate files.

    instance_root must come from a trusted instance record, not a customer path.
    closed_identities must come from independent closure evidence, not mtime.
    By default ADM is protected regardless of age; holds use exact filenames.
    No candidate is executable authorization; any future executor must
    revalidate path, inode, closure, holds and approved policy immediately.
    """
    if type(now_ns) is not int or now_ns <= 0:
        raise ValueError("invalid observation time")
    policy = _policy(overrides)
    closed = set(closed_identities)
    holds = set(investigation_holds)
    rows = []
    ignored = 0
    root_fd = os.open(Path(instance_root), _ROOT_FLAGS)
    try:
        profiles_fd = os.open("profiles", _DIR_FLAGS, dir_fd=root_fd)
        try:
            with os.scandir(profiles_fd) as entries:
                for index, entry in enumerate(entries):
                    if index >= _MAX_ENTRIES:
                        raise RuntimeError("log inventory exceeds scan limit; no plan returned")
                    kind = _kind(entry.name)
                    if not kind:
                        ignored += 1
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        ignored += 1
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        ignored += 1
                        continue
                    identity = _identity(info)
                    reason = None
                    if entry.name in holds:
                        reason = "investigation_hold"
                    elif kind == "adm" and administrative_retention_authorized is not True:
                        reason = "administrative_log_protected"
                    elif info.st_mtime_ns > now_ns or info.st_ctime_ns > now_ns:
                        reason = "future_timestamp"
                    elif identity not in closed:
                        reason = "closure_unproven"
                    rows.append({"name": entry.name, "kind": kind, "bytes": info.st_size,
                                 "identity": identity, "mtime_ns": info.st_mtime_ns,
                                 "reason": reason})
        finally:
            os.close(profiles_fd)
    finally:
        os.close(root_fd)

    groups = defaultdict(list)
    for row in rows:
        if row["reason"] is None:
            groups[row["kind"]].append(row)
    for kind, group in groups.items():
        days, count = policy[kind]
        # Preserve newest files inside the count window, unless aged out.
        group.sort(key=lambda row: (-row["mtime_ns"], row["name"]))
        for index, row in enumerate(group):
            expired = now_ns - row["mtime_ns"] >= days * 86400 * 1_000_000_000
            excess = count is not None and index >= count
            row["reason"] = ("age_and_count" if expired and excess else
                             "age" if expired else "count" if excess else "within_retention")
    rows.sort(key=lambda row: (row["kind"], -row["mtime_ns"], row["name"]))
    candidates = [row for row in rows if row["reason"] in {"age", "count", "age_and_count"}]
    return {
        "mode": "dry_run", "observed_at_ns": now_ns, "ignored_entries": ignored,
        "matched_entries": len(rows), "candidate_count": len(candidates),
        "candidate_bytes": sum(row["bytes"] for row in candidates),
        "candidates": candidates,
        "protected": [row for row in rows if row["reason"] not in {"age", "count", "age_and_count"}],
    }
