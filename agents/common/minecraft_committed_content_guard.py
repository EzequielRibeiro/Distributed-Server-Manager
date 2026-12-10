"""Fail-closed protection for content sync while Server Pack swap is unarchived.

An outstanding committed/swap journal owns the runtime's managed content.
The materializer must never mutate it via a second content-activation path.
No journal means the normal projection/upgrade path is unchanged.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path


class MinecraftCommittedContentGuardError(RuntimeError):
    pass


def _completed_cleanup(root, archive, journal, digest):
    """A missing rollback is valid only with root-issued completion evidence."""
    receipt = archive / "minecraft-serverpack-finalization-receipt.json"
    try:
        if not hasattr(os, "O_NOFOLLOW"):
            return False
        fd = os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o644 or not 0 < info.st_size <= 1024 * 1024):
                return False
            value = json.loads(stream.read(1024 * 1024 + 1))
        data = json.loads(journal.read_bytes())
        backup = (data.get("backup") or {}).get("sha256")
        plan = data.get("migration_plan_sha256")
        return (isinstance(value, dict) and data.get("phase") == "committed"
                and re.fullmatch(r"[0-9a-f]{64}", str(backup or "")) is not None
                and re.fullmatch(r"[0-9a-f]{64}", str(plan or "")) is not None
                and value.get("schema_version") in {1, 2}
                and (value["schema_version"] == 1 or (
                    value.get("cleanup_state") == "completed"
                    and isinstance(value.get("rollback_identity"), list)
                    and len(value["rollback_identity"]) == 2
                    and all(type(n) is int and n >= 0 for n in value["rollback_identity"])))
                and value.get("journal_sha256") == digest and value.get("instance_id") == root.name
                and bool(value.get("agent_id")) and bool(value.get("provisioning_id"))
                and value.get("observed_state") in {"running", "stopped"}
                and value.get("migration_plan_sha256") == plan
                and bool(data.get("target_loader_version"))
                and value.get("target_loader_version") == data.get("target_loader_version")
                and value.get("backup_sha256") == backup)
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def refuse_content_sync_during_serverpack_transaction(instance_root: Path) -> None:
    """Check only transaction metadata; does not open or mutate runtime files."""
    root = Path(instance_root)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise MinecraftCommittedContentGuardError("unsafe Minecraft instance root for content sync")
    control = root / ".dsm"
    if control.is_symlink() or (control.exists() and not control.is_dir()):
        raise MinecraftCommittedContentGuardError("unsafe Minecraft migration control directory")
    if not control.exists():
        return
    journal = control / "minecraft-serverpack-migration.json"
    temp = control / ".minecraft-serverpack-migration.json.tmp"
    checkpoint = control / "minecraft-serverpack-archive-checkpoint.json"
    for entry in (journal, temp, checkpoint):
        if entry.is_symlink():
            raise MinecraftCommittedContentGuardError("unsafe Server Pack transaction evidence")
    archive_temp = control / ".minecraft-serverpack-archive-checkpoint.tmp"
    if archive_temp.is_symlink() or archive_temp.exists() or temp.exists():
        raise MinecraftCommittedContentGuardError("unfinished Server Pack journal or archive checkpoint")
    if checkpoint.exists():
        if not checkpoint.is_file():
            raise MinecraftCommittedContentGuardError("unsafe archival checkpoint")
        try:
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            sha = saved["sha256"]
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise MinecraftCommittedContentGuardError("unreadable archival checkpoint") from exc
        if (not isinstance(saved, dict) or saved.get("schema_version") != 1
                or not isinstance(sha, str) or len(sha) != 64
                or any(char not in "0123456789abcdef" for char in sha)):
            raise MinecraftCommittedContentGuardError("invalid archival checkpoint")
        # The checkpoint intentionally survives a successful archive. Only the
        # fully moved historical journal and rollback prove finalization.
        history = control / "migration-history"
        archived = history / sha[:24]
        historical_journal = archived / "minecraft-serverpack-migration.json"
        retained = archived / "runtime.migration-rollback"
        old_rollback = root / "runtime.migration-rollback"
        if (history.is_symlink() or archived.is_symlink()
                or historical_journal.is_symlink() or retained.is_symlink()
                or old_rollback.is_symlink()):
            raise MinecraftCommittedContentGuardError("unsafe archival evidence")
        if journal.exists() or journal.is_symlink():
            raise MinecraftCommittedContentGuardError("Server Pack archival is still pending")
        if (not historical_journal.is_file() or old_rollback.exists()
                or hashlib.sha256(historical_journal.read_bytes()).hexdigest() != sha
                or (not retained.is_dir() and (retained.exists()
                    or not _completed_cleanup(root, archived, historical_journal, sha)))):
            raise MinecraftCommittedContentGuardError("Server Pack archival is incomplete")
        return
    if not journal.exists():
        return
    if not journal.is_file():
        raise MinecraftCommittedContentGuardError("Server Pack transaction journal is not a regular file")
    try:
        data = json.loads(journal.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MinecraftCommittedContentGuardError("unreadable Server Pack transaction journal") from exc
    if (not isinstance(data, dict) or data.get("kind") != "CapivaraMinecraftServerPackMigrationSwap"
            or data.get("phase") not in {"prepared", "swapping", "swapped", "recovering", "recovered", "committed"}):
        raise MinecraftCommittedContentGuardError("invalid Server Pack transaction journal")
    # Until a committed swap has been safely archived, content activation must
    # not add/remove/overwrite any managed mod or override file.
    raise MinecraftCommittedContentGuardError(
        "Server Pack transaction must be explicitly finalized or recovered before content sync"
    )
