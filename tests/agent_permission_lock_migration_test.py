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


def test_selection_receipt_missing_legacy_invalid_blocks(tmp_path):
    from permission_lock_migration import selected_backup_namespace
    folder = tmp_path / "selection"
    args = {"directory": folder, "owner": os.geteuid()}
    assert selected_backup_namespace("standalone-linux", **args) == "legacy"
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    receipt = folder / "standalone-linux.selection"
    receipt.write_bytes(b"protected-v1\n")
    receipt.chmod(0o644)
    assert selected_backup_namespace("standalone-linux", **args) == "protected-v1"
    assert selected_backup_namespace("hybrid-linux", **args) == "legacy"
    receipt.chmod(0o666)
    with pytest.raises(PermissionError):
        selected_backup_namespace("standalone-linux", **args)
    receipt.chmod(0o644)
    receipt.write_bytes(b"unknown-mode\n")
    with pytest.raises(PermissionError):
        selected_backup_namespace("standalone-linux", **args)


def test_selection_symlink_never_legacy(tmp_path):
    from permission_lock_migration import selected_backup_namespace
    folder = tmp_path / "selection"
    folder.mkdir()
    folder.chmod(0o755)
    receipt = folder / "standalone-linux.selection"
    receipt.symlink_to(tmp_path / "missing")
    with pytest.raises(PermissionError):
        selected_backup_namespace("standalone-linux", directory=folder, owner=os.geteuid())


def test_protected_route_does_not_touch_legacy_inode(tmp_path, monkeypatch):
    import permission_policy as policy
    import permission_lock_migration as migration
    from types import SimpleNamespace
    from contextlib import contextmanager
    from unittest.mock import Mock
    root = tmp_path / "state"
    monkeypatch.setattr(policy, "STANDALONE_STATE", root)
    monkeypatch.delenv("CAPIVARA_AGENT_MODE", raising=False)
    monkeypatch.setattr(migration, "selected_backup_namespace", lambda _: "protected-v1")
    monkeypatch.setattr(policy.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=1234))
    monkeypatch.setattr(policy.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=1235))
    monkeypatch.setattr(policy.os, "geteuid", lambda: 1234)
    monkeypatch.setattr(policy.os, "getegid", lambda: 1235)
    legacy = Mock(side_effect=AssertionError("legacy must not run"))
    monkeypatch.setattr(policy, "_legacy_backup_create_lock", legacy)
    calls = []
    @contextmanager
    def acquire(profile, *, service_gid):
        calls.append((profile, service_gid))
        yield
    monkeypatch.setattr(migration, "trusted_backup_lock", acquire)
    monkeypatch.setattr(migration, "require_cutover_evidence", lambda *_, **__: None)
    policy.require_backup_lock_access(root, "dayz-002")
    assert calls == [("standalone-linux", 1235)]
    legacy.assert_not_called()
    def unavailable(*a, **kw):
        raise FileNotFoundError("missing protected inode")
    monkeypatch.setattr(migration, "trusted_backup_lock", unavailable)
    with pytest.raises(FileNotFoundError, match="missing protected inode"):
        policy.require_backup_lock_access(root, "dayz-002")
    legacy.assert_not_called()


def test_privileged_protected_route_identity_binding(tmp_path, monkeypatch):
    import permission_policy as policy
    import permission_lock_migration as migration
    from types import SimpleNamespace
    from contextlib import contextmanager
    root = tmp_path / "state"
    monkeypatch.setattr(policy, "STANDALONE_STATE", root)
    monkeypatch.delenv("CAPIVARA_AGENT_MODE", raising=False)
    monkeypatch.setattr(migration, "selected_backup_namespace", lambda _: "protected-v1")
    monkeypatch.setattr(policy.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=1234))
    monkeypatch.setattr(policy.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=1235))
    monkeypatch.setattr(policy.os, "geteuid", lambda: 0)
    @contextmanager
    def acquire(profile, *, service_gid):
        assert (profile, service_gid) == ("standalone-linux", 1235)
        yield
    monkeypatch.setattr(migration, "trusted_backup_lock", acquire)
    monkeypatch.setattr(migration, "require_cutover_evidence", lambda *_, **__: None)
    with policy.backup_create_lock(root, "dayz", existing_identity=(1234, 1235)):
        pass
    with pytest.raises(PermissionError, match="identity_mismatch"):
        with policy.backup_create_lock(root, "dayz", existing_identity=(4321, 1235)):
            pytest.fail("wrong identity accepted")


def test_protected_observation_does_not_contend(namespace):
    from permission_lock_migration import observe_protected_namespace
    path = prepare_backup_namespace("standalone-linux", **namespace)
    with trusted_backup_lock("standalone-linux", **namespace):
        report = observe_protected_namespace("standalone-linux", **namespace)
        assert report["status"] == "consistent"
        assert report["scope"] == "standalone-linux:protected-backup-lock"
    path.chmod(0o666)
    assert observe_protected_namespace("standalone-linux", **namespace)["status"] == "divergent"


def test_hybrid_route_uses_configured_group(tmp_path, monkeypatch):
    import permission_policy as policy
    import permission_lock_migration as migration
    from contextlib import contextmanager
    root = tmp_path / "dsm"
    state = root / "runtime/hybrid-agent-state"
    monkeypatch.setenv("CAPIVARA_DSM_ROOT", str(root))
    monkeypatch.setenv("CAPIVARA_AGENT_MODE", "hybrid")
    monkeypatch.setattr(migration, "selected_backup_namespace", lambda _: "protected-v1")
    monkeypatch.setattr(policy, "_hybrid_identity", lambda _: (1234, 1235))
    monkeypatch.setattr(policy.os, "geteuid", lambda: 1234)
    monkeypatch.setattr(policy.os, "getegid", lambda: 1235)
    @contextmanager
    def acquire(profile, *, service_gid):
        assert (profile, service_gid) == ("hybrid-linux", 1235)
        yield
    monkeypatch.setattr(migration, "trusted_backup_lock", acquire)
    monkeypatch.setattr(migration, "require_cutover_evidence", lambda *_, **__: None)
    policy.require_backup_lock_access(state, "minecraft")
    monkeypatch.delenv("CAPIVARA_AGENT_MODE")
    with pytest.raises(PermissionError, match="profile_state_mismatch"):
        policy.require_backup_lock_access(state, "minecraft")


def test_prepared_profile_blocks_fallback_when_receipt_is_missing(tmp_path, monkeypatch):
    import permission_lock_migration as migration
    root = tmp_path / "prepared"
    root.mkdir(mode=0o755)
    root.chmod(0o755)
    monkeypatch.setattr(migration, "LOCK_ROOT", root)
    monkeypatch.setattr(migration, "SELECTION_ROOT", tmp_path / "selection")
    monkeypatch.setattr(migration, "_directory_info",
                        lambda info, owner, mode=None: None)
    assert migration.selected_backup_namespace("standalone-linux", directory=migration.SELECTION_ROOT) == "legacy"
    (root / "standalone-backup.lock").touch()
    with pytest.raises(PermissionError, match="selection_missing_for_prepared_profile"):
        migration.selected_backup_namespace("standalone-linux", directory=migration.SELECTION_ROOT)
    assert migration.selected_backup_namespace("hybrid-linux", directory=migration.SELECTION_ROOT) == "legacy"


def test_protected_installation_rejects_older_package_manifest():
    from permission_lock_migration import require_package_contract

    require_package_contract({}, "legacy")
    with pytest.raises(PermissionError, match="verified protected-v1"):
        require_package_contract({}, "protected-v1")
    candidate = {"backup_lock_contract": "protected-v1", "required_files": []}
    with pytest.raises(PermissionError, match="verified protected-v1"):
        require_package_contract(candidate, "protected-v1")
