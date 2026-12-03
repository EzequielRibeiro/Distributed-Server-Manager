"""First regression contract for #1178; no root or production data required."""
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents/linux/runtime"))
from permission_policy import observe_backup_locks, observe_permission_policy


@pytest.fixture
def locks(tmp_path):
    root = tmp_path / "state"
    directory = root / "backup-create-locks"
    directory.mkdir(parents=True, mode=0o700)
    return root, directory


def audit(root, **kw):
    return observe_backup_locks(root, agent_uid=os.getuid(), agent_gid=os.getgid(), **kw)


def test_correct_lock_is_consistent_and_not_changed(locks):
    root, directory = locks
    p = directory / "cli-000001-dayz-002.lock"
    p.touch(mode=0o600)
    before = p.stat()
    result = audit(root)
    after = p.stat()
    assert result["status"] == "consistent"
    assert result["complete"] and result["checked"] == 1
    assert (before.st_ino, before.st_mode, before.st_mtime_ns) == (
        after.st_ino, after.st_mode, after.st_mtime_ns)


def test_wrong_identity_is_reported_without_repair(locks):
    root, directory = locks
    p = directory / "cli-000001-dayz-002.lock"
    p.touch(mode=0o600)
    before = p.stat()
    result = observe_backup_locks(root, agent_uid=os.getuid()+1,
                                  agent_gid=os.getgid())
    assert result["status"] == "divergent"
    mismatch = next(f for f in result["findings"]
                    if f["code"] == "backup_lock_identity_mismatch")
    assert mismatch["observed"]["uid"] == before.st_uid
    assert p.stat().st_uid == before.st_uid


def test_wrong_mode_reported(locks):
    root, directory = locks
    p = directory / "x.lock"
    p.touch(mode=0o600)
    p.chmod(0o644)
    assert audit(root)["findings"][0]["code"] == "backup_lock_identity_mismatch"
    assert p.stat().st_mode & 0o777 == 0o644


def test_symlink_and_hardlink_are_not_followed(locks, tmp_path):
    root, directory = locks
    outside = tmp_path / "outside"
    outside.write_bytes(b"private")
    (directory / "symbolic.lock").symlink_to(outside)
    os.link(outside, directory / "hard.lock")
    result = audit(root)
    assert result["status"] == "divergent"
    assert {f["code"] for f in result["findings"]} == {"unsafe_backup_lock_inode"}
    assert outside.read_bytes() == b"private"


def test_symlink_ancestor_is_unknown(locks, tmp_path):
    root, _ = locks
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    result = audit(alias)
    assert result["status"] == "unknown" and not result["complete"]


def test_bounded_observation_not_claimed_complete(locks):
    root, directory = locks
    for i in range(3):
        (directory / f"{i}.lock").touch(mode=0o600)
    report = audit(root, limit=2)
    assert report["checked"] == 2
    assert report["status"] == "unknown" and not report["complete"]


def test_hybrid_not_claimed_healthy(monkeypatch):
    monkeypatch.setenv("CAPIVARA_AGENT_MODE", "hybrid")
    assert observe_permission_policy()["status"] == "unknown"
