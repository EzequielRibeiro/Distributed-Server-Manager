"""Deferred, fail-closed Linux cleanup of a proven recovered Server Pack candidate.

The recovery helper records custody only. The later reconciler, after lifecycle
convergence and under the instance lock, may retire byte-identical staging.
A changed candidate or absent independent backup is never silently discarded.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path

from permission_policy import _open_directory
from minecraft_serverpack_finalization_checkpoint import _json_file, _remove_managed_tree
from minecraft_serverpack_migration_swap import _tree_hash

JOURNAL = "minecraft-serverpack-migration.json"
RECEIPT = "minecraft-serverpack-recovered-cleanup.json"
CANDIDATES = ("runtime.migration-failed", "runtime.migration-stage")
HEX = re.compile(r"[0-9a-f]{64}")


def _require(value, message):
    if not value:
        raise RuntimeError(message)


def _stat(parent, name):
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _identity(info):
    return [info.st_dev, info.st_ino]


def _write(parent, name, raw, mode=0o644):
    temp = ".recovered-cleanup-" + uuid.uuid4().hex
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 mode, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), mode)
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(temp, dir_fd=parent)
        except FileNotFoundError:
            pass


def _persist(parent, receipt):
    _write(parent, RECEIPT, json.dumps(receipt, sort_keys=True).encode())


def _archive(root, digest):
    _require(isinstance(digest, str) and HEX.fullmatch(digest), "invalid recovery digest")
    return root / ".dsm" / "migration-history" / ("recovered-" + digest[:24])


def _custody(parent):
    info = os.fstat(parent)
    _require(info.st_uid == 0 and not info.st_mode & 0o022, "unsafe recovery archive custody")


def _read_receipt(archive):
    receipt, _ = _json_file(archive / RECEIPT, trusted_receipt=True)
    info = (archive / RECEIPT).lstat()
    _require(info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o644,
             "recovery cleanup receipt must be root-issued")
    return receipt


def record_recovered_candidate(root, *, instance_id, agent_id):
    """Called only after the inactive-game swap helper proved original bytes."""
    root = Path(root)
    _require(os.geteuid() == 0 and instance_id and agent_id, "privileged recovery identity required")
    control = root / ".dsm"
    journal, raw = _json_file(control / JOURNAL)
    _require(journal.get("phase") == "recovered" and
             HEX.fullmatch(str(journal.get("staged_tree_sha256") or "")) and
             HEX.fullmatch(str(journal.get("migration_plan_sha256") or "")),
             "unverified recovered journal")
    digest = hashlib.sha256(raw).hexdigest()
    archive = _archive(root, digest)
    with _open_directory(root) as parent, _open_directory(control) as ctl:
        candidates = [(name, _stat(parent, name)) for name in CANDIDATES]
        candidates = [(name, info) for name, info in candidates if info is not None]
        _require(len(candidates) <= 1 and _stat(parent, "runtime.migration-rollback") is None,
                 "ambiguous recovered payload")
        name, info = candidates[0] if candidates else (None, None)
        if info is not None:
            _require(stat.S_ISDIR(info.st_mode) and info.st_dev == os.fstat(parent).st_dev,
                     "unsafe recovered candidate")
        try:
            os.mkdir("migration-history", 0o755, dir_fd=ctl)
            os.fsync(ctl)
        except FileExistsError:
            pass
        with _open_directory(archive.parent) as history:
            try:
                os.mkdir(archive.name, 0o755, dir_fd=history)
                os.fsync(history)
            except FileExistsError:
                pass
            with _open_directory(archive) as custody:
                _custody(custody)
                data = {"schema_version": 1, "instance_id": instance_id, "agent_id": agent_id,
                        "journal_sha256": digest, "root_identity": _identity(os.fstat(parent)),
                        "candidate": name, "tree_identity": _identity(info) if info else None,
                        "tree_ctime_ns": info.st_ctime_ns if info else None,
                        "state": "pending" if info else "completed"}
                if _stat(custody, RECEIPT) is not None:
                    _require(_read_receipt(archive) == data, "recovery receipt conflict")
                else:
                    existing = os.listdir(custody)
                    if existing == [JOURNAL]:
                        _, previous = _json_file(archive / JOURNAL)
                        _require(previous == raw and (archive / JOURNAL).lstat().st_uid == 0,
                                 "unattested recovery archive already exists")
                    else:
                        _require(not existing, "unattested recovery archive already exists")
                        _write(custody, JOURNAL, raw)
                    _persist(custody, data)
    return digest


def cleanup_due(root, recovery):
    """Cheap read-only scheduling check; root helper revalidates everything."""
    digest = (recovery.get("recovery") or {}).get("cleanup_journal_sha256")
    if not isinstance(digest, str) or not HEX.fullmatch(digest):
        return False
    root = Path(root)
    try:
        receipt = _read_receipt(_archive(root, digest))
        if receipt.get("state") == "retained_changed":
            return False
        if receipt.get("state") != "completed":
            return True
        _, live = _json_file(root / ".dsm" / JOURNAL)
        return hashlib.sha256(live).hexdigest() == digest
    except (OSError, ValueError, RuntimeError):
        return False


def archive_due(root, recovery):
    """Only the exact recovered journal may be retired before game startup."""
    digest = (recovery.get("recovery") or {}).get("cleanup_journal_sha256")
    if not isinstance(digest, str) or not HEX.fullmatch(digest):
        return False
    try:
        receipt = _read_receipt(_archive(Path(root), digest))
        _, live = _json_file(Path(root) / ".dsm" / JOURNAL)
        return receipt.get("journal_sha256") == digest and hashlib.sha256(live).hexdigest() == digest
    except (OSError, ValueError, RuntimeError):
        return False


def cleanup_recovered_candidate(root, *, instance_id, agent_id, recovery, attest_backup=None,
                                archive_only=False):
    """Only on a later healthy reconcile; caller holds instance and backup locks."""
    root = Path(root)
    proof = recovery.get("recovery") or {}
    digest = proof.get("cleanup_journal_sha256")
    _require(os.geteuid() == 0 and recovery.get("status") == "recovered"
             and recovery.get("operation") == "minecraft_serverpack_migration"
             and recovery.get("instance_id") == instance_id and recovery.get("agent_id") == agent_id
             and proof.get("manual_recovery_required") is False,
             "durable recovered operation required")
    archive = _archive(root, digest)
    control = root / ".dsm"
    with (_open_directory(root) as parent, _open_directory(control) as ctl,
          _open_directory(archive) as custody):
        _custody(custody)
        receipt = _read_receipt(archive)
        journal, raw = _json_file(archive / JOURNAL)
        name = receipt.get("candidate")
        state = receipt.get("state")
        _require(receipt.get("schema_version") == 1 and receipt.get("instance_id") == instance_id
                 and receipt.get("agent_id") == agent_id and receipt.get("journal_sha256") == digest
                 and receipt.get("root_identity") == _identity(os.fstat(parent))
                 and hashlib.sha256(raw).hexdigest() == digest and journal.get("phase") == "recovered"
                 and (name in CANDIDATES or (name is None and state == "completed"))
                 and state in {"pending", "deleting", "completed", "retained_changed"},
                 "recovery cleanup identity mismatch")
        live = _stat(ctl, JOURNAL)
        if live is not None:
            _, current = _json_file(control / JOURNAL)
            _require(hashlib.sha256(current).hexdigest() == digest, "another migration is active")
        _require(_stat(ctl, ".minecraft-serverpack-migration.json.tmp") is None
                 and _stat(parent, "runtime.migration-rollback") is None
                 and all(_stat(parent, other) is None for other in CANDIDATES if other != name),
                 "active or ambiguous migration artifacts")
        if archive_only:
            # The root-issued archive already contains the exact raw journal.
            # Retire only the live metadata now; leave all payload bytes intact.
            if live is not None:
                _require(os.path.samestat(live, _stat(ctl, JOURNAL)), "recovery journal replaced")
                os.unlink(JOURNAL, dir_fd=ctl)
                os.fsync(ctl)
            return {"status": "archived", "journal_sha256": digest}
        source, retired = (_stat(parent, name), _stat(custody, name)) if name else (None, None)
        _require(not (source and retired), "two recovered candidate locations")
        if state == "deleting":
            _require(source is None, "retired recovery candidate reappeared at source")
        if state == "completed":
            _require(source is None and retired is None, "recovered payload reappeared")
        elif state == "retained_changed":
            return {"status": "retained_changed", "journal_sha256": digest}
        else:
            tree = source or retired
            if tree is not None:
                _require(stat.S_ISDIR(tree.st_mode) and _identity(tree) == receipt.get("tree_identity"),
                         "recovered candidate identity changed")
            else:
                _require(state == "deleting", "recovered candidate vanished before authorization")
            backup = journal.get("backup") or {}
            _require(callable(attest_backup), "independent backup verification required")
            actual = attest_backup(backup.get("backup_id"), instance_id)
            _require(actual.get("integrity_verified") is True and all(
                actual.get(key) == backup.get(key) for key in ("backup_id", "sha256", "size_bytes")),
                "independent recovery backup mismatch")
            if state == "pending":
                if source is not None:
                    _require(source.st_ctime_ns == receipt.get("tree_ctime_ns"), "recovered candidate changed")
                    if _tree_hash(root / name) != journal.get("staged_tree_sha256"):
                        receipt["state"] = "retained_changed"
                        _persist(custody, receipt)
                        return {"status": "retained_changed", "journal_sha256": digest}
                    current = _stat(parent, name)
                    _require(current is not None and os.path.samestat(source, current)
                             and current.st_ctime_ns == source.st_ctime_ns,
                             "recovered candidate changed before retirement")
                    # Never relocate a tree containing a mount, even if its
                    # content appears to match the candidate checkpoint.
                    with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
                        for line in mounts:
                            field = line.split()[4]
                            mounted = Path(re.sub(r"\\([0-7]{3})", lambda x: chr(int(x[1], 8)), field))
                            _require(not mounted.is_relative_to(root / name), "mounted recovery candidate")
                    os.rename(name, name, src_dir_fd=parent, dst_dir_fd=custody)
                    os.fsync(parent)
                    os.fsync(custody)
                retired = _stat(custody, name)
                _require(retired is not None and _identity(retired) == receipt["tree_identity"],
                         "recovered candidate changed during retirement")
                if _tree_hash(archive / name) != journal.get("staged_tree_sha256"):
                    receipt["state"] = "retained_changed"
                    _persist(custody, receipt)
                    return {"status": "retained_changed", "journal_sha256": digest}
                receipt["state"] = "deleting"
                _persist(custody, receipt)
            if _stat(custody, name) is not None:
                _require(_identity(_stat(custody, name)) == receipt["tree_identity"],
                         "recovered candidate identity changed before deletion")
                _remove_managed_tree(custody, archive / name)
            receipt["state"] = "completed"
            _persist(custody, receipt)
        if live is not None:
            _require(os.path.samestat(live, _stat(ctl, JOURNAL)), "recovery journal replaced")
            os.unlink(JOURNAL, dir_fd=ctl)
            os.fsync(ctl)
        return {"status": "cleaned", "journal_sha256": digest}
