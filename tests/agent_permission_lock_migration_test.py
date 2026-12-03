"""Disposable tests for the protected backup namespace; never touch /var/lib."""
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents/linux/runtime"))
from permission_lock_migration import (
    migration_preview, prepare_backup_namespace, trusted_backup_lock,
)


@pytest.fixture
def namespace(tmp_path):
    return {"directory": tmp_path / "protected", "owner": os.geteuid(),
            "service_gid": os.getegid()}


def test_prepare_is_idempotent_and_keeps_profiles_separate(namespace):
    path = prepare_backup_namespace("standalone-linux", **namespace)
    before = path.stat()
    assert before.st_mode & 0o777 == 0o640
    assert before.st_size == 0 and before.st_nlink == 1
    assert prepare_backup_namespace("standalone-linux", **namespace) == path
    assert path.stat().st_ino == before.st_ino
    other = prepare_backup_namespace("hybrid-linux", **namespace)
    assert other.stat().st_ino != before.st_ino


def test_read_only_lock_serializes_all_consumers(namespace):
    path = prepare_backup_namespace("standalone-linux", **namespace)
    before = path.stat()
    with trusted_backup_lock("standalone-linux", **namespace):
        with pytest.raises(PermissionError, match="permission_lock_busy"):
            with trusted_backup_lock("standalone-linux", **namespace):
                pytest.fail("concurrent entry")
    with trusted_backup_lock("standalone-linux", **namespace):
        assert path.stat().st_ino == before.st_ino


def test_existing_bad_inode_never_repaired(namespace):
    path = prepare_backup_namespace("standalone-linux", **namespace)
    path.chmod(0o666)
    before = path.stat()
    with pytest.raises(PermissionError):
        prepare_backup_namespace("standalone-linux", **namespace)
    with pytest.raises(PermissionError):
        with trusted_backup_lock("standalone-linux", **namespace):
            pytest.fail("unsafe lock accepted")
    assert path.stat().st_mode == before.st_mode
    assert path.stat().st_ino == before.st_ino


def test_missing_inode_not_created_by_acquisition(namespace):
    prepare_backup_namespace("hybrid-linux", **namespace)
    with pytest.raises(FileNotFoundError):
        with trusted_backup_lock("standalone-linux", **namespace):
            pytest.fail("lock must be provisioned")
    assert not (namespace["directory"] / "standalone-backup.lock").exists()


def test_symlink_and_hardlink_not_followed(namespace, tmp_path):
    path = prepare_backup_namespace("standalone-linux", **namespace)
    path.unlink()
    outside = tmp_path / "sentinel"
    outside.write_text("private")
    path.symlink_to(outside)
    with pytest.raises(PermissionError):
        prepare_backup_namespace("standalone-linux", **namespace)
    path.unlink()
    os.link(outside, path)
    with pytest.raises(PermissionError):
        prepare_backup_namespace("standalone-linux", **namespace)
    assert outside.read_text() == "private"


def test_migration_plan_is_not_admission():
    report = {"scope": "standalone-linux:legacy-backup-create-locks",
              "complete": True, "findings": [{
                  "code": "backup_lock_identity_mismatch",
                  "resource": "backup-create-locks/dayz.lock",
                  "observed": {"uid": 0, "gid": 0, "mode": "0600", "links": 1, "size": 0}}]}
    preview = migration_preview(report)
    assert preview["legacy_findings"][0]["classification"] == "legacy_root_lock"
    assert preview["authorized"] is False
    assert preview["activation"] == "blocked_pending_conventional_cutover"
    report["complete"] = False
    assert migration_preview(report)["observation_complete"] is False


def test_restrictive_umask_does_not_break_new_namespace(namespace):
    previous = os.umask(0o077)
    try:
        path = prepare_backup_namespace("standalone-linux", **namespace)
    finally:
        os.umask(previous)
    assert path.parent.stat().st_mode & 0o777 == 0o755
    assert path.stat().st_mode & 0o777 == 0o640
    with trusted_backup_lock("standalone-linux", **namespace):
        pass


def test_existing_directory_not_repaired(namespace):
    folder = namespace["directory"]
    folder.mkdir(mode=0o700)
    folder.chmod(0o700)
    with pytest.raises(PermissionError):
        prepare_backup_namespace("standalone-linux", **namespace)
    assert folder.stat().st_mode & 0o777 == 0o700
    assert not list(folder.iterdir())
