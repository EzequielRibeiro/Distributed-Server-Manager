"""Read-only diagnostic of DayZ log accumulation. Never authorizes deletion."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import stat

from dayz_log_retention import _DIR_FLAGS, _ROOT_FLAGS, _MAX_ENTRIES, _kind, plan_dayz_logs

_EXTENSIONS = {".log", ".rpt", ".adm", ".mdmp"}
_LOG_SWITCHES = {"-dologs", "-adminlog", "-netlog", "-freezecheck", "-scriptdebug",
                 "-debug", "-filepatching"}
_DIGITS = re.compile(r"[0-9]+")


def _bucket():
    return {"count": 0, "bytes": 0, "oldest_mtime_ns": None, "newest_mtime_ns": None}


def _add(bucket, info):
    bucket["count"] += 1
    bucket["bytes"] += info.st_size
    stamp = info.st_mtime_ns
    for key, choose in (("oldest_mtime_ns", min), ("newest_mtime_ns", max)):
        previous = bucket[key]
        bucket[key] = stamp if previous is None else choose(previous, stamp)


def summarize_log_generation(instance_root, *, now_ns, startup_args=()):
    """Inventory direct profiles entries, grouping file families without reading contents.

    Startup arguments must be supplied by the trusted runtime adapter. Only
    known flag names are exposed, never credentials or arbitrary arguments.
    Observed modification days are not file creation dates or restart counts.
    Non-matching names remain excluded from retention, even when reported here.
    """
    if type(now_ns) is not int or now_ns <= 0:
        raise ValueError("invalid observation time")
    if isinstance(startup_args, (str, bytes)):
        raise ValueError("startup arguments must be a sequence")
    flags = sorted({arg.split("=", 1)[0].lower() for arg in startup_args
                    if isinstance(arg, str) and arg.split("=", 1)[0].lower() in _LOG_SWITCHES})
    families = defaultdict(_bucket)
    extensions = defaultdict(_bucket)
    modified_days = defaultdict(_bucket)
    scanned = 0
    unmatched = 0
    skipped = 0
    root_fd = os.open(Path(instance_root), _ROOT_FLAGS)
    try:
        profiles_fd = os.open("profiles", _DIR_FLAGS, dir_fd=root_fd)
        try:
            with os.scandir(profiles_fd) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned > _MAX_ENTRIES:
                        raise RuntimeError("log diagnostic exceeds scan limit")
                    suffix = Path(entry.name).suffix.lower()
                    if suffix not in _EXTENSIONS:
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        skipped += 1
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        skipped += 1
                        continue
                    known = _kind(entry.name) is not None
                    if not known:
                        unmatched += 1
                    # Normalize numeric components, retain distinct file families.
                    family = _DIGITS.sub("#", entry.name.lower())
                    _add(families[(family, known)], info)
                    _add(extensions[suffix], info)
                    day = datetime.fromtimestamp(info.st_mtime_ns // 1_000_000_000,
                                                 tz=timezone.utc).date().isoformat()
                    _add(modified_days[(day, suffix)], info)
        finally:
            os.close(profiles_fd)
    finally:
        os.close(root_fd)

    return {"mode": "diagnostic", "observed_at_ns": now_ns,
            "scanned_entries": scanned, "unmatched_log_entries": unmatched,
            "skipped_log_entries": skipped, "observed_log_flags": flags,
            "flags_source": "caller_supplied", "closure_proven": False,
            "extensions": [{"extension": ext, **bucket}
                           for ext, bucket in sorted(extensions.items())],
            "families": [{"family": family, "retention_allowlisted": known, **bucket}
                         for (family, known), bucket in
                         sorted(families.items(), key=lambda item: (-item[1]["count"], item[0]))],
            "modified_days_utc": [{"day": day, "extension": ext, **bucket}
                                  for (day, ext), bucket in sorted(modified_days.items())]}


def preview_retention(instance_root, *, now_ns, overrides=None, investigation_holds=()):
    """Report retention protection reasons without trusting customer closure claims."""
    receipt = plan_dayz_logs(instance_root, now_ns=now_ns, overrides=overrides,
                             investigation_holds=investigation_holds)
    reasons = defaultdict(lambda: {"count": 0, "bytes": 0})
    for row in receipt["protected"]:
        bucket = reasons[row["reason"]]
        bucket["count"] += 1
        bucket["bytes"] += row["bytes"]
    return {"mode": "dry_run", "observed_at_ns": now_ns,
            "matched_entries": receipt["matched_entries"],
            "ignored_entries": receipt["ignored_entries"],
            "candidate_count": receipt["candidate_count"],
            "candidate_bytes": receipt["candidate_bytes"],
            "protected_by_reason": dict(sorted(reasons.items())),
            "execution_authorized": False}
