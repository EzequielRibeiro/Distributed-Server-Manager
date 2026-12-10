"""First regression contract for #1178; no root or production data required."""
import os
from pathlib import Path
import sys
from unittest.mock import Mock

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


def test_lock_reuses_inode_and_detects_concurrent_holder(locks):
    from permission_policy import backup_create_lock, require_backup_lock_access
    root, directory = locks
    name = "dayz-002"
    with backup_create_lock(root, name):
        p = directory / (name + ".lock")
        before = p.stat()
        with pytest.raises(PermissionError, match="backup_lock_busy"):
            require_backup_lock_access(root, name)
        assert p.stat().st_ino == before.st_ino
    require_backup_lock_access(root, name)
    assert p.stat().st_ino == before.st_ino


def test_lock_does_not_modify_wrong_mode_or_link(locks, tmp_path):
    from permission_policy import require_backup_lock_access
    root, directory = locks
    p = directory / "x.lock"
    p.touch(mode=0o600)
    p.chmod(0o644)
    before = p.stat()
    with pytest.raises(PermissionError, match="backup_lock_identity_mismatch"):
        require_backup_lock_access(root, "x")
    assert p.stat().st_mode == before.st_mode
    assert p.stat().st_ino == before.st_ino
    outside = tmp_path / "sensitive"
    outside.write_bytes(b"unchanged")
    (directory / "y.lock").symlink_to(outside)
    with pytest.raises(OSError):
        require_backup_lock_access(root, "y")
    os.link(outside, directory / "z.lock")
    with pytest.raises(PermissionError):
        require_backup_lock_access(root, "z")
    assert outside.read_bytes() == b"unchanged"


def test_lock_does_not_relabel_backup_exception(locks):
    from permission_policy import backup_create_lock
    root, _ = locks
    with pytest.raises(PermissionError, match="archive denied"):
        with backup_create_lock(root, "x"):
            raise PermissionError(13, "archive denied")


def test_content_preflight_denies_cleanup_before_stop(tmp_path, monkeypatch):
    from permission_policy import require_content_replace_access
    target = tmp_path / "workshop" / "mod"
    target.mkdir(parents=True)
    nested = target / "Addons"
    nested.mkdir()
    original = os.access
    def deny_nested(path, mode, **kwargs):
        if kwargs.get("dir_fd") is not None:
            info = os.fstat(kwargs["dir_fd"])
            if info.st_ino == nested.stat().st_ino:
                return False
        return original(path, mode, **kwargs)
    monkeypatch.setattr(os, "access", deny_nested)
    with pytest.raises(PermissionError, match="content_cleanup_access_denied"):
        require_content_replace_access(target)
    assert nested.is_dir()


def test_content_preflight_allows_symlink_leaf_without_following(tmp_path):
    from permission_policy import require_content_replace_access
    target = tmp_path / "mod"
    target.mkdir()
    (target / "Addons").symlink_to(tmp_path / "missing")
    require_content_replace_access(target)
    assert (target / "Addons").is_symlink()
    with pytest.raises(PermissionError, match="content_target_symlink"):
        require_content_replace_access(target / "Addons")


def test_content_preflight_limit_is_fail_closed(tmp_path):
    from permission_policy import require_content_replace_access
    target = tmp_path / "mod"
    target.mkdir()
    for name in ("a", "b"):
        (target / name).touch()
    with pytest.raises(PermissionError, match="content_cleanup_observation_limit"):
        require_content_replace_access(target, max_entries=1)


def test_privileged_opener_never_creates_or_replaces_lock(locks, monkeypatch):
    from permission_policy import backup_create_lock, require_backup_lock_access
    root, directory = locks
    identity = (os.geteuid(), os.getegid())
    require_backup_lock_access(root, "existing")
    p = directory / "existing.lock"
    before = p.stat()
    # Exercise the privileged branch in an isolated fixture. The real mixed
    # UID boundary is covered by backup_privileged_create_systemd_e2e.sh.
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with backup_create_lock(root, "existing", existing_identity=identity):
        assert p.stat().st_ino == before.st_ino
    with pytest.raises(FileNotFoundError):
        with backup_create_lock(root, "missing", existing_identity=identity):
            pytest.fail("missing lock must not be created by helper")
    assert not (directory / "missing.lock").exists()
    assert p.stat().st_ino == before.st_ino


def test_content_activation_preflight_does_not_call_lifecycle(tmp_path, monkeypatch):
    import content_client
    from unittest.mock import Mock
    target = tmp_path / "mod"
    target.mkdir()
    lifecycle = Mock()
    monkeypatch.setattr(content_client.instance_runtime, "lifecycle", lifecycle)
    def deny(_):
        raise PermissionError("content_cleanup_access_denied")
    monkeypatch.setattr(content_client, "require_content_replace_access", deny)
    with pytest.raises(PermissionError, match="content_cleanup_access_denied"):
        content_client._activate_target({}, "dayz-002", target, None)
    lifecycle.assert_not_called()
    assert target.is_dir()
    assert not target.with_name("mod.c4-old").exists()


def test_hybrid_resolves_configured_service_identity(tmp_path, monkeypatch):
    import permission_policy as policy
    import permission_lock_migration as migration
    monkeypatch.setattr(migration, "selected_backup_namespace", lambda _: "legacy")
    from types import SimpleNamespace
    root = tmp_path / "dsm"
    state = root / "runtime/hybrid-agent-state"
    locks = state / "backup-create-locks"
    locks.mkdir(parents=True)
    config = root / "config"
    config.mkdir()
    (config / "dsm.conf").write_text('DSM_USER="service_test"\nDSM_GROUP="group_test"\n')
    monkeypatch.setenv("CAPIVARA_AGENT_MODE", "hybrid")
    monkeypatch.setenv("CAPIVARA_DSM_ROOT", str(root))
    monkeypatch.setenv("CAPIVARA_AGENT_STATE_DIR", str(state))
    monkeypatch.setattr(policy.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid()))
    monkeypatch.setattr(policy.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=os.getgid()))
    if os.getuid() == 0 or os.getgid() == 0:
        pytest.skip("requires non-root service fixture")
    (locks / "dayz.lock").touch(mode=0o600)
    result = policy.observe_permission_policy()
    assert result["scope"] == "hybrid-linux:legacy-backup-create-locks"
    assert result["status"] == "consistent"
    with (config / "dsm.conf").open("a") as f:
        f.write('DSM_USER="duplicate"\n')
    assert policy.observe_permission_policy()["status"] == "unknown"


def test_reconcile_service_owned_lock_in_place(locks, monkeypatch):
    import permission_policy as policy
    import permission_lock_migration as migration
    state, directory = locks
    file = directory / "dayz.lock"
    file.touch()
    file.chmod(0o400)
    before = file.stat()
    monkeypatch.setattr(policy, "installed_permission_identity", lambda *args: (os.geteuid(), os.getegid()))
    monkeypatch.setattr(migration, "selected_backup_namespace", lambda _: "legacy")
    preview = policy.reconcile_legacy_lock(state, "standalone-linux", "dayz", apply=False)
    assert preview["eligible"]
    assert file.stat().st_mode & 0o777 == 0o400
    with pytest.raises(PermissionError, match="preview is stale"):
        policy.reconcile_legacy_lock(state, "standalone-linux", "dayz", apply=True, preview_token="0:0:0")
    assert file.stat().st_mode & 0o777 == 0o400
    result = policy.reconcile_legacy_lock(state, "standalone-linux", "dayz", apply=True,
                                          preview_token=preview["token"])
    assert result["changed"] and result["validated"]
    assert file.stat().st_mode & 0o777 == 0o600
    assert file.stat().st_ino == before.st_ino
    replay = policy.reconcile_legacy_lock(state, "standalone-linux", "dayz", apply=True,
                                          preview_token=preview["token"])
    assert not replay["changed"] and replay["validated"]
    os.link(file, directory / "other.lock")
    with pytest.raises(PermissionError):
        policy.reconcile_legacy_lock(state, "standalone-linux", "dayz", apply=True)



def test_content_permission_block_retains_installed_state_and_backs_off(monkeypatch):
    import content_client

    monkeypatch.setattr(content_client.time, "time", lambda: 1000)
    monkeypatch.setattr(content_client, "OPERATIONAL_RETRY_SECONDS", 60)
    previous = {"desired_revision": 2, "desired_checksum": "new", "applied_revision": 1,
                "applied_checksum": "old", "permission_attempts": 2,
                "installed_version": "last-good", "managed_path": "/fixture/mod"}
    report = content_client._content_permission_block(
        previous, instance_id="dayz", content_id="vpp", revision=2, checksum="new",
        error=PermissionError("unfinished content transaction detected (.c4-old)"), source={})
    assert report["applied_revision"] == 1
    assert report["installed_version"] == "last-good"
    assert report["readiness"] == "permission_preflight_blocked"
    assert report["operational_retry_after_epoch"] == 1240



def test_resource_roots_distinguish_metadata_from_unverified_access(tmp_path, monkeypatch):
    import permission_policy as policy

    (tmp_path / "backups").mkdir(mode=0o700)
    (tmp_path / "instance-workspaces").mkdir(mode=0o755)
    (tmp_path / "instance-workspaces").chmod(0o755)
    (tmp_path / "privileged-backup-restore").symlink_to(tmp_path / "backups", target_is_directory=True)
    rows = {row["resource"]: row for row in policy.observe_resource_roots(tmp_path, os.getuid(), os.getgid())}
    if os.geteuid() != 0:
        assert rows["backup-archives"]["status"] == "access_verified"
        assert rows["backup-archives"]["coverage"] == "service_root_access"
        monkeypatch.setattr(policy.os, "access", lambda *args, **kwargs: False)
        denied = {row["resource"]: row for row in policy.observe_resource_roots(
            tmp_path, os.getuid(), os.getgid(),
        )}
        assert denied["backup-archives"]["status"] == "divergent"
    else:
        assert rows["backup-archives"]["status"] == "metadata_observed"
    assert rows["staging-workspaces"]["status"] == "divergent"
    assert rows["restore-operations"]["status"] == "unknown"
    assert rows["private-instances"]["coverage"] == "unverified"


def test_vpp_staging_permission_and_recovery_marker_block_before_stop(tmp_path, monkeypatch):
    import content_client

    target = tmp_path / "@VPPAdminTools"
    target.mkdir()
    (target / "last-good.pbo").write_bytes(b"last known good")
    incoming = tmp_path / "payload"
    incoming.mkdir()
    blocked = incoming / "Addons"
    blocked.mkdir()
    original = os.access

    def access(path, mode, **kwargs):
        fd = kwargs.get("dir_fd")
        if fd is not None and os.fstat(fd).st_ino == blocked.stat().st_ino:
            return False
        return original(path, mode, **kwargs)

    lifecycle = Mock()
    monkeypatch.setattr(content_client.instance_runtime, "lifecycle", lifecycle)
    monkeypatch.setattr(os, "access", access)
    with pytest.raises(content_client.ContentPermissionPreflightError, match="content_cleanup_access_denied"):
        content_client._activate_target({}, "dayz", target, incoming)
    recovery = target.with_name(target.name + ".c4-old")
    recovery.symlink_to(tmp_path / "missing")
    with pytest.raises(content_client.ContentPermissionPreflightError, match="unfinished content transaction"):
        content_client._activate_target({}, "dayz", target, incoming)
    lifecycle.assert_not_called()
    assert (target / "last-good.pbo").read_bytes() == b"last known good"
    assert recovery.is_symlink()
