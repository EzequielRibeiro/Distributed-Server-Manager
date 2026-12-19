"""Explicit root admission of historical Minecraft recovery storage.

Classification only, never cleanup authorization. A pinned operator-reviewed
journal digest and tree digest are mandatory; no receipt is reconstructed
from names, sizes or the historical backup claim alone.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import time
from pathlib import Path

from backup_storage_accounting import _physical_files, stamp_managed_storage
from minecraft_serverpack_finalization_checkpoint import _json_file
from permission_policy import _open_directory

HEX = re.compile(r"[0-9a-f]{64}")
JOURNAL = "minecraft-serverpack-migration.json"


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_ctime_ns, info.st_mtime_ns, info.st_nlink)


def _verified_tree_hash(tree, cutoff):
    """Use the swap journal hash format, with no symlinks or stale file reads."""
    digest = hashlib.sha256()
    count = 0
    total = 0
    with _open_directory(tree) as tree_fd:
        root_info = os.fstat(tree_fd)
        _require(root_info.st_ctime_ns <= cutoff, "recovery tree changed after admission started")
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
            _require(not mount.is_relative_to(tree), "mounted recovery tree")
        files = sorted(_physical_files(tree, directory_fd=tree_fd, allow_shared_hardlinks=True,
                                       include_links=True), key=lambda entry: entry[0])
        for path, info in files:
            _require(info.st_ctime_ns <= cutoff, "recovery file changed after admission started")
            with _open_directory(path.parent) as parent:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=parent)
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    _require(stat.S_ISREG(opened.st_mode) and _signature(info) == _signature(opened),
                             "recovery file identity changed")
                    content = hashlib.file_digest(stream, "sha256").digest()
                    _require(_signature(opened) == _signature(os.fstat(stream.fileno())),
                             "recovery file changed during validation")
            rel = path.relative_to(tree).as_posix().encode("utf-8")
            digest.update(len(rel).to_bytes(4, "big")); digest.update(rel); digest.update(content)
            count += 1
            total += info.st_size
        _require(count > 0 and _signature(root_info) == _signature(tree.lstat()),
                 "empty or replaced recovery tree")
    return digest.hexdigest(), count, total


def admit_legacy_history(root, *, journal_sha256, tree_sha256, operation_status):
    """Caller holds the installed per-instance lock and privileged admission."""
    _require(os.geteuid() == 0, "legacy recovery classification requires root")
    _require(isinstance(journal_sha256, str) and HEX.fullmatch(journal_sha256)
             and isinstance(tree_sha256, str) and HEX.fullmatch(tree_sha256),
             "exact reviewed journal and tree SHA-256 required")
    _require(operation_status in {"completed", "recovered"}, "operation is not terminal")
    root = Path(root)
    control = root / ".dsm"
    history = control / "migration-history"
    cutoff = time.time_ns()
    for directory in (root, control, history):
        with _open_directory(directory):
            pass
    for path in (root / "runtime.migration-stage", root / "runtime.migration-rollback",
                 root / "runtime.migration-failed", control / JOURNAL,
                 control / ".minecraft-serverpack-migration.json.tmp",
                 control / ".minecraft-serverpack-archive-checkpoint.tmp"):
        _require(not os.path.lexists(path), "active migration evidence blocks legacy admission")
    checkpoint, _ = _json_file(control / "minecraft-serverpack-archive-checkpoint.json")
    pinned = checkpoint.get("sha256")
    _require(checkpoint.get("schema_version") == 1 and isinstance(pinned, str)
             and HEX.fullmatch(pinned), "invalid active checkpoint")
    pinned_journal, pinned_raw = _json_file(history / pinned[:24] / JOURNAL)
    _require(hashlib.sha256(pinned_raw).hexdigest() == pinned and
             pinned_journal.get("phase") == "committed", "active checkpoint mismatch")
    matches = [history / name for name in (journal_sha256[:24], "recovered-" + journal_sha256[:24])
               if os.path.lexists(history / name)]
    _require(len(matches) == 1, "ambiguous or missing legacy archive")
    archive = matches[0]
    journal, raw = _json_file(archive / JOURNAL)
    _require(hashlib.sha256(raw).hexdigest() == journal_sha256, "legacy journal digest mismatch")
    if archive.name == journal_sha256[:24] and journal.get("phase") == "committed":
        role = "runtime.migration-rollback"
        expected = journal.get("original_tree_sha256")
    elif archive.name == "recovered-" + journal_sha256[:24] and journal.get("phase") == "recovered":
        role = "runtime.migration-failed"
        expected = journal.get("staged_tree_sha256")
        proof, _ = _json_file(archive / "recovery-proof.json")
        _require(proof.get("journal_sha256") == journal_sha256
                 and proof.get("original_runtime_sha256") == journal.get("original_tree_sha256")
                 and proof.get("candidate_sha256") == tree_sha256,
                 "legacy recovery proof mismatch")
    else:
        raise RuntimeError("legacy journal phase and archive identity disagree")
    _require(expected == tree_sha256, "reviewed tree digest differs from journal")
    tree = archive / role
    actual, count, total = _verified_tree_hash(tree, cutoff)
    _require(actual == tree_sha256, "legacy recovery tree digest mismatch")
    _, raw_after = _json_file(archive / JOURNAL)
    _require(raw_after == raw, "legacy journal changed during validation")
    stamp_managed_storage(root, tree, transaction="legacy-recovery:" + journal_sha256 + ":" + tree_sha256,
                          verified_before_ns=cutoff)
    return {"status": "classified", "history_id": archive.name, "files": count, "logical_bytes": total,
            "journal_sha256": journal_sha256, "tree_sha256": tree_sha256,
            "deletion_authorized": False, "independent_backup_verified": False}


def admit_registered_history(config, instance_id, *, journal_sha256, tree_sha256):
    """Administrative entrypoint: use the registered pool and standard fences."""
    from instance_runtime import _owned
    from storage_pools import resolve_storage_pool
    from runtime_lock import instance_lock
    from runtime_operations import read_operation
    from game_uptime_privileged_admission import (
        require_privileged_mutation_admission, shared_privileged_helper_lock,
    )
    _require(os.geteuid() == 0, "legacy recovery classification requires root")
    with shared_privileged_helper_lock(), instance_lock(instance_id, "legacy_recovery_classification"):
        require_privileged_mutation_admission()
        record = _owned(config, instance_id)
        _require(record.get("instance_id") == instance_id and
                 record.get("environment_id") == "minecraft.java.neoforge" and
                 record.get("game_id") == "minecraft", "owned Minecraft NeoForge instance required")
        pool = resolve_storage_pool(config, record.get("storage_pool_id"))
        root = Path(str(record.get("instance_state_root") or ""))
        _require(root.is_absolute() and root == Path(pool["root_path"]) / instance_id,
                 "registered storage pool mismatch")
        operation = read_operation(instance_id) or {}
        _require(operation.get("instance_id") == instance_id and
                 operation.get("agent_id") == config.get("agent_id"), "operation identity mismatch")
        return admit_legacy_history(root, journal_sha256=journal_sha256, tree_sha256=tree_sha256,
                                    operation_status=operation.get("status"))
