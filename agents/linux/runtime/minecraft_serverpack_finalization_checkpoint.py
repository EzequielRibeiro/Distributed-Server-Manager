"""Read-only verification of a committed Server Pack migration across a crash.

The outer scheduler must hold runtime_lock.instance_lock. Never guess a
history directory by probing multiple migrations: use the durable archive
checkpoint which was fsynced before the first filesystem rename.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any

from permission_policy import _open_directory

_RECEIPT = "minecraft-serverpack-finalization-receipt.json"
_ROLLBACK = "runtime.migration-rollback"


class CheckpointVerificationError(RuntimeError):
    pass


def _json_file(path: Path, *, trusted_receipt: bool = False) -> tuple[dict[str, Any], bytes]:
    try:
        with _open_directory(path.parent) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or not 0 < info.st_size <= 1024 * 1024):
                    raise CheckpointVerificationError("journal missing or unsafe")
                if trusted_receipt and (info.st_uid, stat.S_IMODE(info.st_mode)) not in {
                    (os.geteuid(), 0o600), (0, 0o644),
                }:
                    raise CheckpointVerificationError("untrusted durable finalization receipt")
                raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise CheckpointVerificationError("journal exceeds safe size")
        value = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise CheckpointVerificationError("journal unreadable") from exc
    if not isinstance(value, dict):
        raise CheckpointVerificationError("journal is not a mapping")
    return value, raw


def discover_committed_checkpoint(
    root: Path, *, plan_sha256: str, loader_version: str,
    instance_id: str | None = None, agent_id: str | None = None,
) -> dict[str, Any]:
    """Identify active or archived committed journal, without modifying files.

    An archived journal must match the durable checkpoint digest and live
    rollback directory must not be present. This is NOT proof of a successful
    service restart; the Agent must check that separately.
    """
    root = Path(root)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise CheckpointVerificationError("invalid instance root")
    control = root / ".dsm"
    if control.is_symlink() or not control.is_dir():
        raise CheckpointVerificationError("invalid control directory")
    active = control / "minecraft-serverpack-migration.json"
    checkpoint = control / "minecraft-serverpack-archive-checkpoint.json"
    history = control / "migration-history"
    if active.is_symlink() or checkpoint.is_symlink() or history.is_symlink():
        raise CheckpointVerificationError("unsafe migration path")
    if not loader_version or not isinstance(plan_sha256, str) or len(plan_sha256) != 64 or any(
        x not in "0123456789abcdef" for x in plan_sha256
    ):
        raise CheckpointVerificationError("invalid migration identity")
    saved = None
    if checkpoint.exists():
        saved, _ = _json_file(checkpoint)
        digest = saved.get("sha256")
        if (saved.get("schema_version") != 1 or not isinstance(digest, str)
                or len(digest) != 64 or any(x not in "0123456789abcdef" for x in digest)):
            raise CheckpointVerificationError("invalid archive checkpoint")
    if active.exists():
        journal, raw = _json_file(active)
        digest = hashlib.sha256(raw).hexdigest()
        if saved and digest != saved["sha256"]:
            raise CheckpointVerificationError("active journal disagrees with archived checkpoint")
        location = "active"
    else:
        if not saved or not history.is_dir():
            raise CheckpointVerificationError("committed journal not found")
        digest = saved["sha256"]
        archive = history / digest[:24]
        if archive.is_symlink() or not archive.is_dir():
            raise CheckpointVerificationError("unsafe archive directory")
        journal, raw = _json_file(archive / "minecraft-serverpack-migration.json")
        if hashlib.sha256(raw).hexdigest() != digest:
            raise CheckpointVerificationError("archived journal SHA mismatch")
        live_rollback = root / _ROLLBACK
        if live_rollback.exists() or live_rollback.is_symlink():
            raise CheckpointVerificationError("rollback remains outside archive")
        rollback = archive / "runtime.migration-rollback"
        if rollback.is_symlink() or (rollback.exists() and not rollback.is_dir()):
            raise CheckpointVerificationError("unsafe archived rollback")
        if not rollback.exists():
            _validate_receipt(archive / _RECEIPT, instance_id=instance_id, agent_id=agent_id,
                              digest=digest, plan=plan_sha256, loader=loader_version)
        location = "archived"
    if (journal.get("phase") != "committed"
            or journal.get("migration_plan_sha256") != plan_sha256
            or journal.get("target_loader_version") != loader_version):
        raise CheckpointVerificationError("committed journal identity mismatch")
    return {"status": location, "sha256": digest, "journal": journal}



def _validate_receipt(path, *, instance_id, agent_id, digest, plan, loader):
    if not instance_id or not agent_id:
        raise CheckpointVerificationError("archived rollback missing and completion identity unavailable")
    receipt, _ = _json_file(path, trusted_receipt=True)
    if (receipt.get("schema_version") not in {1, 2}
            or receipt.get("instance_id") != instance_id or receipt.get("agent_id") != agent_id
            or receipt.get("journal_sha256") != digest or receipt.get("migration_plan_sha256") != plan
            or receipt.get("target_loader_version") != loader
            or not receipt.get("provisioning_id")
            or receipt.get("observed_state") not in {"running", "stopped"}
            or not re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("backup_sha256") or ""))):
        raise CheckpointVerificationError("invalid durable finalization receipt")
    if receipt["schema_version"] == 2:
        identity = receipt.get("rollback_identity")
        if (not isinstance(identity, list) or len(identity) != 2
                or any(type(value) is not int or value < 0 for value in identity)
                or receipt.get("cleanup_state") not in {"pending", "completed"}):
            raise CheckpointVerificationError("invalid rollback cleanup identity")
    return receipt


def _persist_cleanup_receipt(parent, archive, data):
    fd, temp = tempfile.mkstemp(prefix=".finalization-receipt-", dir=archive)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if os.geteuid() == 0:
                os.fchmod(stream.fileno(), 0o644)
            json.dump(data, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(Path(temp).name, _RECEIPT, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        Path(temp).unlink(missing_ok=True)


def cleanup_finalized_rollback(root, *, operation, provisioning):
    """Only for newly attested completions, while holding the instance lock.

    Persist the receipt before the first unlink. A retry can finish a partial
    tree removal without treating missing files as evidence of success.
    """
    detail = provisioning.get("minecraft_serverpack_migration") or {}
    final = detail.get("finalization") or {}
    backup = detail.get("backup") or {}
    instance_id = operation.get("instance_id")
    agent_id = operation.get("agent_id")
    plan = operation.get("migration_plan_sha256")
    loader = detail.get("target_loader_version")
    digest = final.get("sha256")
    observed = final.get("observed_state")
    if (operation.get("operation") != "minecraft_serverpack_migration"
            or operation.get("status") != "completed" or provisioning.get("status") != "completed"
            or not instance_id or not agent_id or provisioning.get("instance_id") != instance_id
            or not provisioning.get("provisioning_id") or detail.get("status") != "completed"
            or detail.get("migration_plan_sha256") != plan
            or final.get("cleanup_attested") is not True
            or final.get("status") not in {"archived", "already_archived"}
            or observed not in {"running", "stopped"}
            or observed != provisioning.get("observed_state")
            or not re.fullmatch(r"[a-f0-9]{64}", str(backup.get("sha256") or ""))):
        raise CheckpointVerificationError("cleanup requires durable completion with backup attestation")
    checkpoint = discover_committed_checkpoint(
        root, plan_sha256=plan, loader_version=loader, instance_id=instance_id, agent_id=agent_id,
    )
    if (checkpoint["status"] != "archived" or checkpoint["sha256"] != digest
            or checkpoint["journal"].get("backup", {}).get("sha256") != backup["sha256"]):
        raise CheckpointVerificationError("cleanup checkpoint does not match the completed operation")
    archive = Path(root) / ".dsm" / "migration-history" / digest[:24]
    path = archive / _RECEIPT
    data = {"schema_version": 1, "instance_id": instance_id, "agent_id": agent_id,
            "provisioning_id": provisioning["provisioning_id"], "journal_sha256": digest,
            "migration_plan_sha256": plan, "target_loader_version": loader,
            "observed_state": observed, "backup_sha256": backup["sha256"]}
    with _open_directory(archive) as parent:
        owner = os.fstat(parent)
        if owner.st_uid != os.geteuid() or owner.st_mode & 0o022:
            raise CheckpointVerificationError("migration archive is outside Agent write custody")
        try:
            tree = os.stat(_ROLLBACK, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            tree = None
        if tree is not None and (not stat.S_ISDIR(tree.st_mode) or tree.st_dev != owner.st_dev):
            raise CheckpointVerificationError("unsafe rollback cleanup tree")
        if path.exists() or path.is_symlink():
            prior = _validate_receipt(path, instance_id=instance_id, agent_id=agent_id,
                                      digest=digest, plan=plan, loader=loader)
            if any(prior.get(key) != value for key, value in data.items() if key != "schema_version"):
                raise CheckpointVerificationError("cleanup receipt refers to another completion")
            if prior["schema_version"] == 1:
                if tree is not None:
                    raise CheckpointVerificationError("legacy cleanup receipt lacks rollback identity")
                return archive
            data = prior
            if data["cleanup_state"] == "completed":
                if tree is not None:
                    raise CheckpointVerificationError("rollback reappeared after completed cleanup")
                return archive
            if tree is not None and data["rollback_identity"] != [tree.st_dev, tree.st_ino]:
                raise CheckpointVerificationError("rollback identity changed during cleanup")
        else:
            if tree is None:
                raise CheckpointVerificationError("rollback missing before cleanup admission")
            data.update(schema_version=2, rollback_identity=[tree.st_dev, tree.st_ino],
                        cleanup_state="pending")
            _persist_cleanup_receipt(parent, archive, data)
        if tree is not None:
            current = os.stat(_ROLLBACK, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(current, tree):
                raise CheckpointVerificationError("rollback identity changed before removal")
            _remove_managed_tree(parent, archive / _ROLLBACK)
        data["cleanup_state"] = "completed"
        _persist_cleanup_receipt(parent, archive, data)
    return archive


def _remove_managed_tree(parent, path):
    if not shutil.rmtree.avoids_symlink_attacks:
        raise CheckpointVerificationError("safe filesystem cleanup unavailable")
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
            for line in mounts:
                field = line.split()[4]
                mounted = Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), field))
                if mounted.is_relative_to(path):
                    raise CheckpointVerificationError("mounted path in migration tree")
    except (OSError, IndexError) as exc:
        raise CheckpointVerificationError("migration mount inventory unavailable") from exc
    shutil.rmtree(path.name, dir_fd=parent)
    os.fsync(parent)


def cleanup_finalized_staging(root, archive, *, transaction):
    """Move the attested input stage into root custody before removing it."""
    from backup_storage_accounting import managed_storage_receipt

    root = Path(root)
    stage = root / ".dsm" / "pr855-serverpack-stage"
    retired = archive / ".completed-serverpack-stage"
    with (_open_directory(root) as root_fd, _open_directory(stage.parent) as parent,
          _open_directory(archive) as custody):
        guard = os.fstat(custody)
        if os.geteuid() != 0 or guard.st_uid != 0 or guard.st_mode & 0o022:
            raise CheckpointVerificationError("unsafe staging removal custody")
        try:
            info = os.stat(retired.name, dir_fd=custody, follow_symlinks=False)
            moved = True
        except FileNotFoundError:
            try:
                info = os.stat(stage.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return
            moved = False
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or managed_storage_receipt(parent, root, stage, os.fstat(root_fd), info,
                                           allow_partial=moved, transaction=transaction) is None):
            raise CheckpointVerificationError("staging tree lacks trusted transaction custody")
        if not moved:
            os.rename(stage.name, retired.name, src_dir_fd=parent, dst_dir_fd=custody)
            actual = os.stat(retired.name, dir_fd=custody, follow_symlinks=False)
            if not os.path.samestat(info, actual):
                raise CheckpointVerificationError("staging identity changed during retirement")
            os.fsync(parent)
            os.fsync(custody)
        _remove_managed_tree(custody, retired)
