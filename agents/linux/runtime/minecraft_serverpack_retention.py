"""Read-only retention preview for archived Minecraft migration evidence.

Never delete, relocate, or exclude bytes from quota. A historical receipt
alone is not proof that an independent backup still exists. The caller
holds the existing per-instance lock for a consistent administrative
review; this preview is not authorization for a later mutation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from permission_policy import _open_directory
from minecraft_serverpack_finalization_checkpoint import _validate_receipt, CheckpointVerificationError

_JOURNAL = "minecraft-serverpack-migration.json"
_CHECKPOINT = "minecraft-serverpack-archive-checkpoint.json"
_HASH = re.compile(r"[0-9a-f]{64}")
_ARCHIVE = re.compile(r"[0-9a-f]{24}")
_BACKUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,190}")


def _read_json(folder, name):
    with _open_directory(folder) as parent:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 1024 * 1024:
                raise OSError("unsafe migration retention receipt")
            raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("migration retention receipt exceeds bound")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid migration retention receipt")
    return value, hashlib.sha256(raw).hexdigest()


def _exists(path):
    # A broken link also blocks retention.
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _directory(path):
    with _open_directory(path):
        pass


def _cleanup_status(entry, journal, digest, instance_id, agent_id):
    rollback = entry / "runtime.migration-rollback"
    if _exists(rollback):
        _directory(rollback)
        return "retained"
    # An absent payload is not proof of cleanup. Accept only the durable
    # finalization receipt bound to the journal and trusted Agent identity.
    if not _HASH.fullmatch(str(journal.get("migration_plan_sha256") or "")) or not journal.get("target_loader_version"):
        raise CheckpointVerificationError("invalid cleanup journal identity")
    receipt = _validate_receipt(
        entry / "minecraft-serverpack-finalization-receipt.json",
        instance_id=instance_id, agent_id=agent_id, digest=digest,
        plan=journal.get("migration_plan_sha256"), loader=journal.get("target_loader_version"),
    )
    backup = journal.get("backup") or {}
    if not _HASH.fullmatch(str(backup.get("sha256") or "")) or receipt["backup_sha256"] != backup["sha256"]:
        raise CheckpointVerificationError("cleanup backup identity mismatch")
    return "cleanup_pending" if receipt.get("cleanup_state") == "pending" else "cleaned"


def preview(root: Path, backup_root: Path, instance_id: str, *, operation_status: str,
            agent_id: str | None = None) -> dict[str, Any]:
    """Classify evidence only; never return a deletion-authorized path.

    The pinned current checkpoint is mandatory. Even a present backup file
    is only a candidate for independent integrity and restore verification.
    Recovered or ambiguous histories remain protected. Keep archived journal
    metadata for finalization reconciliation, irrespective of payload age.
    """
    if not _BACKUP.fullmatch(instance_id):
        raise ValueError("invalid retention instance identity")
    root, backup_root = Path(root), Path(backup_root)
    control = root / ".dsm"
    history = control / "migration-history"
    _directory(root)
    _directory(control)
    _directory(history)
    _directory(backup_root)
    backup_dir = backup_root / instance_id
    if _exists(backup_dir):
        _directory(backup_dir)
    if operation_status not in {"completed", "recovered"}:
        return {"status": "blocked", "reason": "operation_not_terminal", "histories": []}
    if any(_exists(p) for p in (control / _JOURNAL,
                               control / ".minecraft-serverpack-migration.json.tmp",
                               control / ".minecraft-serverpack-archive-checkpoint.tmp",
                               root / "runtime.migration-stage",
                               root / "runtime.migration-rollback",
                               root / "runtime.migration-failed")):
        return {"status": "blocked", "reason": "active_migration_evidence", "histories": []}
    saved, _ = _read_json(control, _CHECKPOINT)
    digest = saved.get("sha256")
    if saved.get("schema_version") != 1 or not isinstance(digest, str) or not _HASH.fullmatch(digest):
        raise ValueError("invalid active archive checkpoint")
    active = digest[:24]
    current, actual = _read_json(history / active, _JOURNAL)
    if actual != digest or current.get("phase") != "committed":
        raise ValueError("active checkpoint journal mismatch")
    active_cleanup = _cleanup_status(history / active, current, digest, instance_id, agent_id)
    items = []
    with _open_directory(history) as fd:
        names = sorted(os.listdir(fd))
    if len(names) > 1024:
        raise ValueError("migration history inventory exceeds bound")
    for name in names:
        entry = history / name
        item = {"history_id": name, "disposition": "preserve", "reason": "unverified_history",
                "backup_present": False, "deletion_authorized": False}
        items.append(item)
        try:
            _directory(entry)
            journal, sha = _read_json(entry, _JOURNAL)
            phase = journal.get("phase")
            item["phase"] = phase
            item["loader_version"] = journal.get("target_loader_version")
            if name == active:
                item["reason"] = "active_checkpoint"
                item["payload_state"] = active_cleanup
            elif phase == "recovered":
                if name != "recovered-" + sha[:24]:
                    continue
                item["reason"] = "recovered_migration"
                failed = entry / "runtime.migration-failed"
                if _exists(failed):
                    _directory(failed)
                    item["payload_state"] = "retained"
                else:
                    item["payload_state"] = "unproven_missing"
            elif phase != "committed" or not _ARCHIVE.fullmatch(name) or sha[:24] != name:
                continue
            else:
                item["payload_state"] = _cleanup_status(entry, journal, sha, instance_id, agent_id)
                item["reason"] = ("independent_backup_missing" if item["payload_state"] == "retained"
                                  else "finalization_receipt_present")
            evidence = journal.get("backup")
            if not isinstance(evidence, dict) or evidence.get("integrity_verified") is not True:
                continue
            bid = evidence.get("backup_id")
            if not isinstance(bid, str) or not _BACKUP.fullmatch(bid):
                continue
            item["backup_id"] = bid
            for suffix in (".tar.gz", ".tgz", ".tar"):
                artifact = backup_dir / (bid + suffix)
                try:
                    meta = artifact.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_size == evidence.get("size_bytes") and meta.st_size > 0:
                    item["backup_present"] = True
            if item["reason"] == "independent_backup_missing" and item["backup_present"]:
                item["reason"] = "independent_backup_requires_verification"
                item["disposition"] = "review_only"
        except (OSError, ValueError, TypeError, CheckpointVerificationError):
            item["reason"] = "unsafe_or_unreadable_history"
    return {"status": "reviewed", "checkpoint_history_id": active, "histories": items,
            "automatic_deletion": False, "quota_exclusion": False,
            "staging_preserved": _exists(control / "pr855-serverpack-stage")}
