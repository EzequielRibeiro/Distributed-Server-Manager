#!/usr/bin/env python3
"""Regression: privileged DayZ materialization must not undo live key/mod access."""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
for part in ("agents/linux/runtime", "agents/linux/privileged"):
    path = str(ROOT / part)
    if path not in sys.path:
        sys.path.insert(0, path)

import materialize_instance
import dayz_mod_projection as projection


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_privileged_apply_preserves_agent_keyring_owner_modes_and_inode(tmp_path):
    storage = tmp_path / "pool"
    state = storage / "cli-000001-dayz-002"
    keyring = state / ".dsm" / "dayz-keys"
    keyring.mkdir(parents=True)
    key = keyring / "dayz.bikey"
    key.write_bytes(b"public test key")
    private = state / ".dsm" / "private.json"
    private.write_bytes(b"private")
    keyring.chmod(0o700)
    key.chmod(0o600)
    private.chmod(0o644)
    working = tmp_path / "serverfiles"
    working.mkdir()
    spec = {
        "instance_id": state.name,
        "game_id": "dayz",
        "instance_state_root": str(state),
        "working_directory": str(working),
        "seed_files": [],
        "seed_directories": [],
        "writable_directories": [],
        "bind_paths": [
            {"source": str(keyring), "target": str(working / "keys")},
        ],
    }
    runtime_account = SimpleNamespace(pw_uid=os.getuid() + 1111, pw_gid=os.getgid() + 1111)
    agent_account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
    agent_group = SimpleNamespace(gr_gid=os.getgid())
    directory_inode = keyring.stat().st_ino
    file_inode = key.stat().st_ino

    with mock.patch.object(materialize_instance.os, "chown") as chown, \
         mock.patch.object(materialize_instance.os, "fchown"), \
         mock.patch.object(materialize_instance.pwd, "getpwnam", return_value=agent_account), \
         mock.patch.object(materialize_instance.grp, "getgrnam", return_value=agent_group):
        for _ in range(2):
            materialize_instance._prepare_private_state(spec, runtime_account, storage)

    assert _mode(keyring) == 0o755
    assert _mode(key) == 0o644
    assert _mode(state / ".dsm") == 0o700
    assert _mode(private) == 0o600
    assert keyring.stat().st_ino == directory_inode
    assert key.stat().st_ino == file_inode
    assert key.read_bytes() == b"public test key"
    chown.assert_any_call(keyring, agent_account.pw_uid, agent_group.gr_gid)
    assert not any(
        call.args[0] == keyring and call.args[1] == runtime_account.pw_uid
        for call in chown.call_args_list
    )


def _mod_spec(tmp_path: Path) -> tuple[dict, Path, Path]:
    working = tmp_path / "serverfiles"
    working.mkdir()
    state = tmp_path / "instances" / "cli-000001-dayz-002"
    source = state / "content" / "workshop" / "steam-workshop:2289456201"
    source.mkdir(parents=True)
    alias = f"@dsm-{state.name}-2289456201"
    spec = {
        "instance_id": state.name,
        "game_id": "dayz",
        "instance_state_root": str(state),
        "working_directory": str(working),
        "content_dayz_mod_aliases": [{
            "alias": alias,
            "source": str(source),
            "target": str(working / alias),
        }],
    }
    return spec, source, working / alias


@pytest.fixture
def projection_owner(monkeypatch):
    # Model the protected projection with the test process as its owner.
    monkeypatch.setattr(projection, "_OWNER", os.getuid())
    monkeypatch.setattr(projection, "_check_pool", lambda pool, agent_uid: None)


def test_dayz_workshop_addons_case_alias_is_safe_and_idempotent(tmp_path, projection_owner):
    spec, source, runtime_alias = _mod_spec(tmp_path)
    addons = source / "Addons"
    addons.mkdir()
    pbo = addons / "ns.pbo"
    pbo.write_bytes(b"original mod PBO")
    original_inode = pbo.stat().st_ino

    runtime_alias.symlink_to(source)
    assert projection.prepare_mod_projection(spec, source.parents[3], os.getuid())
    assert projection.sync_working_aliases(spec) == [str(runtime_alias)]
    assert not projection.prepare_mod_projection(spec, source.parents[3], os.getuid())
    assert projection.sync_working_aliases(spec) == []
    [(entry, [(payload, child)])] = projection.mount_entries(spec)

    assert (source / "addons").is_symlink()
    assert os.readlink(source / "addons") == "Addons"
    assert runtime_alias.is_symlink()
    assert runtime_alias.readlink() == entry
    assert not list(entry.iterdir())
    assert child == entry / "addons"
    assert ":" not in str(payload)
    assert (payload / "ns.pbo").read_bytes() == b"original mod PBO"
    assert pbo.stat().st_ino == original_inode
    assert (payload / "ns.pbo").stat().st_ino == original_inode
    assert _mode(source) == 0o755
    assert _mode(projection.projection_root(spec) / "payload") == 0o700


def test_dayz_workshop_rejects_unsafe_preexisting_addons_link(tmp_path, projection_owner):
    spec, source, runtime_alias = _mod_spec(tmp_path)
    (source / "Addons").mkdir()
    (source / "addons").symlink_to(tmp_path, target_is_directory=True)

    with pytest.raises(RuntimeError, match="unsafe DayZ addons case alias"):
        projection.prepare_mod_projection(spec, source.parents[3], os.getuid())
    assert not runtime_alias.exists()


def test_dayz_workshop_keeps_existing_lowercase_addons(tmp_path, projection_owner):
    spec, source, runtime_alias = _mod_spec(tmp_path)
    addons = source / "addons"
    addons.mkdir()
    pbo = addons / "test.pbo"
    pbo.write_bytes(b"unchanged")
    projection.prepare_mod_projection(spec, source.parents[3], os.getuid())

    assert addons.is_dir() and not addons.is_symlink()
    assert pbo.read_bytes() == b"unchanged"
    assert not runtime_alias.is_symlink()


def _bind_fixture(tmp_path):
    working = tmp_path / "serverfiles"
    state = tmp_path / "instance"
    working.mkdir()
    source = state / "mpmissions" / "hardcore.namalsk"
    source.mkdir(parents=True)
    (source / "init.c").write_bytes(b"private mission")
    target = working / "mpmissions" / "hardcore.namalsk"
    binding = {"source": str(source), "target": str(target)}
    account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
    group = SimpleNamespace(gr_gid=os.getgid())
    return working, state, source, target, binding, account, group


def test_dayz_bind_target_created_with_agent_access_and_idempotent(tmp_path):
    working, state, source, target, binding, account, group = _bind_fixture(tmp_path)
    original = source.stat()
    materialize_instance._prepare_dayz_bind_target(working, state, binding, account, group)
    inode = target.stat().st_ino
    assert _mode(target) == 0o755
    assert (target.stat().st_uid, target.stat().st_gid) == (account.pw_uid, group.gr_gid)
    assert os.access(target, os.R_OK | os.W_OK | os.X_OK)
    materialize_instance._prepare_dayz_bind_target(working, state, binding, account, group)
    assert target.stat().st_ino == inode
    assert source.stat().st_ino == original.st_ino
    assert _mode(source) == stat.S_IMODE(original.st_mode)
    assert (source / "init.c").read_bytes() == b"private mission"


def test_dayz_bind_target_does_not_reown_provider_payload(tmp_path):
    working, state, source, target, binding, account, group = _bind_fixture(tmp_path)
    target.mkdir(parents=True)
    (target / "init.c").write_bytes(b"provider mission")
    with mock.patch.object(materialize_instance.os, "fchown") as chown:
        materialize_instance._prepare_dayz_bind_target(working, state, binding, account, group)
    chown.assert_not_called()
    assert (target / "init.c").read_bytes() == b"provider mission"


def test_dayz_bind_target_rejects_symlink(tmp_path):
    working, state, source, target, binding, account, group = _bind_fixture(tmp_path)
    target.parent.mkdir()
    target.symlink_to(source, target_is_directory=True)
    with pytest.raises(RuntimeError, match="unsafe DayZ bind path"):
        materialize_instance._prepare_dayz_bind_target(working, state, binding, account, group)


def test_dayz_bind_target_rejects_wrong_pair(tmp_path):
    working, state, source, target, binding, account, group = _bind_fixture(tmp_path)
    binding["target"] = str(working / "keys")
    with pytest.raises(RuntimeError, match="unapproved"):
        materialize_instance._prepare_dayz_bind_target(working, state, binding, account, group)
    assert not (working / "keys").exists()


def test_dayz_bind_target_rejects_same_device_mount(tmp_path):
    working, state, source, target, binding, account, group = _bind_fixture(tmp_path)
    target.mkdir(parents=True)
    with mock.patch.object(materialize_instance, "_bind_mount_id", side_effect=[10, 10, 11]), \
         mock.patch.object(materialize_instance.os, "fchown") as chown:
        with pytest.raises(RuntimeError, match="mount boundary"):
            materialize_instance._prepare_dayz_bind_target(working, state, binding, account, group)
    chown.assert_not_called()


@pytest.mark.skipif(os.geteuid() != 0, reason="real ownership regression requires isolated root fixture")
def test_dayz_legacy_empty_root_placeholder_is_repaired_without_source_change(tmp_path):
    working, state, source, target, binding, account, group = _bind_fixture(tmp_path)
    account = SimpleNamespace(pw_uid=12345, pw_gid=12345)
    group = SimpleNamespace(gr_gid=12345)
    target.mkdir(parents=True)
    target.chmod(0o755)
    os.chown(working, account.pw_uid, group.gr_gid)
    os.chown(target.parent, account.pw_uid, group.gr_gid)
    before = target.stat()
    private = source.stat()
    materialize_instance._prepare_dayz_bind_target(working, state, binding, account, group)
    after = target.stat()
    assert (after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode)) == (12345, 12345, 0o755)
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert source.stat().st_uid == private.st_uid
    assert (source / "init.c").read_bytes() == b"private mission"


def test_managed_dayz_materializer_routes_keyring_through_bind_policy(tmp_path):
    storage = tmp_path / "pool"
    state = storage / "instance"
    state.mkdir(parents=True)
    agent_state = tmp_path / "agent"
    working = agent_state / "game-data" / "dayz" / "serverfiles"
    working.mkdir(parents=True)
    binding = {"source": str(state / ".dsm" / "dayz-keys"),
               "target": str(working / "keys")}
    spec = {"instance_id": state.name, "game_id": "dayz",
            "instance_state_root": str(state), "working_directory": str(working),
            "bind_paths": [binding]}
    account = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
    group = SimpleNamespace(gr_gid=os.getgid())
    with mock.patch.object(materialize_instance, "STATE_DIR", agent_state), \
         mock.patch.object(materialize_instance.os, "chown"), \
         mock.patch.object(materialize_instance.pwd, "getpwnam", return_value=account), \
         mock.patch.object(materialize_instance.grp, "getgrnam", return_value=group), \
         mock.patch.object(materialize_instance, "_prepare_dayz_bind_target",
                           wraps=materialize_instance._prepare_dayz_bind_target) as prepare:
        materialize_instance._prepare_private_state(spec, account, storage)
        prepare.assert_called_once_with(working, state, binding, account, group)
    assert _mode(working / "keys") == 0o755
    assert _mode(state / ".dsm" / "dayz-keys") == 0o755


def test_dayz_projection_refresh_and_disable_are_instance_scoped(tmp_path, projection_owner):
    spec, source, alias = _mod_spec(tmp_path)
    pool = source.parents[3]
    pbo = source / "test.pbo"
    pbo.write_bytes(b"first")
    other = alias.with_name("@dsm-other-123")
    other.symlink_to(source)
    projection.prepare_mod_projection(spec, pool, os.getuid())
    projection.sync_working_aliases(spec)
    [(_, [(first, _)])] = projection.mount_entries(spec)

    pbo.unlink()
    pbo.write_bytes(b"next")
    assert projection.prepare_mod_projection(spec, pool, os.getuid())
    [(_, [(second, _)])] = projection.mount_entries(spec)
    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"next"
    projection.prune_projection(spec, pool, os.getuid())
    assert not first.exists()

    disabled = {**spec, "content_dayz_mod_aliases": []}
    assert projection.sync_working_aliases(disabled) == [str(alias)]
    projection.prune_projection(disabled, pool, os.getuid())
    assert not projection.projection_root(spec).exists()
    assert other.is_symlink() and pbo.read_bytes() == b"next"


def test_dayz_projection_rejects_linked_source_ancestor_and_tampered_alias(tmp_path, projection_owner):
    spec, source, alias = _mod_spec(tmp_path)
    alias.symlink_to(tmp_path)
    with pytest.raises(RuntimeError, match="unsafe existing DayZ Workshop alias"):
        projection.sync_working_aliases(spec)
    assert alias.readlink() == tmp_path

    workshop = source.parent
    moved = workshop.with_name("moved")
    workshop.rename(moved)
    workshop.symlink_to(moved, target_is_directory=True)
    with pytest.raises(OSError):
        projection.prepare_mod_projection(spec, source.parents[3], os.getuid())


def test_dayz_unit_mounts_private_writable_root_and_readonly_children(tmp_path, projection_owner, monkeypatch):
    from materializers import systemd

    spec, source, alias = _mod_spec(tmp_path)
    (source / "Addons").mkdir()
    (source / "Addons" / "test.pbo").write_bytes(b"test")
    (source / "mod info.cpp").touch()
    spec.update(agent_id="agent", runtime_id="runtime", user="capivara-instance",
                executable="/bin/true", arguments=[f"-mod={alias.name}"])
    monkeypatch.setattr(systemd.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=1234, pw_gid=1235))
    monkeypatch.setenv("CAPIVARA_INSTANCE_SYSTEMD_DIR", str(tmp_path))
    unit_path = systemd.unit_path_for_spec(spec)
    unit_path.write_text(systemd.render_unit({**spec, "content_dayz_mod_aliases": []}))
    assert systemd.SystemdMaterializer().inspect(spec)["owned"]
    assert not systemd.SystemdMaterializer().inspect(spec)["matches"]

    projection.prepare_mod_projection(spec, source.parents[3], os.getuid())
    unit = systemd.render_unit(spec)
    assert "steam-workshop:" not in unit
    assert "rw,nosuid,nodev,noexec,mode=0700,uid=1234,gid=1235" in unit
    assert unit.count("TemporaryFileSystem=") == 1
    assert unit.count("BindReadOnlyPaths=") == 2
    assert "/addons:" in unit and "/mod info.cpp:" in unit
    assert str(alias) not in unit
    assert f'"-mod={alias.name}"' in unit

def test_dayz_projection_refuses_running_instance_before_any_mutation(tmp_path, monkeypatch):
    spec, source, alias = _mod_spec(tmp_path)
    spec["user"] = "capivara-instance"
    alias.symlink_to(source)
    monkeypatch.setattr(materialize_instance, "_instance_storage_root", lambda *args: source.parents[3])
    monkeypatch.setattr(materialize_instance, "_dayz_projection_inactive", lambda spec: False)
    with pytest.raises(RuntimeError, match="require an inactive instance"):
        materialize_instance._reconcile_dayz_mod_projection(spec, {})
    assert alias.readlink() == source
    assert not projection.projection_root(spec).exists()


def test_dayz_projection_cleanup_removes_legacy_alias_when_disabled(tmp_path, monkeypatch):
    spec, source, alias = _mod_spec(tmp_path)
    alias.symlink_to(source)
    other = alias.with_name("@dsm-other-123")
    other.symlink_to(source)
    spec["content_dayz_mod_aliases"] = []
    monkeypatch.setattr(materialize_instance, "_instance_storage_root", lambda *args: source.parents[3])
    monkeypatch.setattr(materialize_instance, "_dayz_projection_inactive", lambda spec: True)
    assert materialize_instance._reconcile_dayz_mod_projection(spec, {}) == [str(alias)]
    assert not alias.is_symlink()
    assert other.is_symlink()
    assert source.is_dir()

@pytest.fixture
def hybrid_projection_pool(monkeypatch):
    root = Path("/opt/dsm-hybrid-test")
    runtime = root / "runtime"
    pool = runtime / "hybrid-instance-storage"
    monkeypatch.setenv("CAPIVARA_AGENT_ROOT", str(root / "agents/linux"))
    monkeypatch.setenv("CAPIVARA_AGENT_STATE_DIR", str(runtime / "hybrid-agent-state"))
    metadata = {
        path: SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
        for path in (*pool.parents, pool)
    }
    metadata[runtime].st_mode = stat.S_IFDIR | 0o1775
    metadata[pool].st_mode = stat.S_IFDIR | 0o711
    return pool, metadata


def _check_projection_metadata(pool, metadata):
    original = Path.lstat

    def lstat(path, *args, **kwargs):
        if path in metadata:
            return metadata[path]
        return original(path, *args, **kwargs)

    with mock.patch.object(Path, "lstat", lstat):
        projection._check_pool(pool, 12345)


def test_dayz_projection_accepts_installer_hybrid_sticky_runtime(hybrid_projection_pool):
    pool, metadata = hybrid_projection_pool
    _check_projection_metadata(pool, metadata)


@pytest.mark.parametrize(("component", "mode", "uid"), [
    ("runtime", stat.S_IFDIR | 0o775, 0),     # no sticky bit
    ("runtime", stat.S_IFDIR | 0o1777, 0),    # world-writable
    ("runtime", stat.S_IFDIR | 0o1775, 12345),  # service-owned parent
    ("runtime", stat.S_IFLNK | 0o1775, 0),    # symlink
    ("pool", stat.S_IFDIR | 0o731, 0),         # writable pool
    ("pool", stat.S_IFDIR | 0o711, 12345),     # service-owned pool
    ("pool", stat.S_IFLNK | 0o711, 0),         # symlink
    ("root", stat.S_IFDIR | 0o1775, 0),        # sticky exception cannot move up
    ("root", stat.S_IFDIR | 0o755, 12345),     # service could replace runtime
])
def test_dayz_projection_rejects_unsafe_hybrid_ancestor(
    hybrid_projection_pool, component, mode, uid,
):
    pool, metadata = hybrid_projection_pool
    path = {"runtime": pool.parent, "pool": pool, "root": pool.parent.parent}[component]
    metadata[path] = SimpleNamespace(st_uid=uid, st_mode=mode)
    with pytest.raises(RuntimeError, match="unsafe DayZ projection storage ancestor") as exc:
        _check_projection_metadata(pool, metadata)
    assert str(exc.value).endswith(str(path))


@pytest.mark.parametrize(("variable", "value"), [
    ("CAPIVARA_AGENT_ROOT", "/opt/capivara-agent"),
    ("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent"),
])
def test_dayz_projection_rejects_sticky_runtime_outside_hybrid_service(
    hybrid_projection_pool, monkeypatch, variable, value,
):
    pool, metadata = hybrid_projection_pool
    monkeypatch.setenv(variable, value)
    with pytest.raises(RuntimeError, match="unsafe DayZ projection storage ancestor") as exc:
        _check_projection_metadata(pool, metadata)
    assert str(exc.value).endswith(str(pool.parent))


def test_dayz_projection_rejects_noncanonical_hybrid_pool(hybrid_projection_pool):
    pool, metadata = hybrid_projection_pool
    other = pool.with_name("other-storage")
    metadata[other] = metadata.pop(pool)
    with pytest.raises(RuntimeError, match="unsafe DayZ projection storage ancestor") as exc:
        _check_projection_metadata(other, metadata)
    assert str(exc.value).endswith(str(pool.parent))


def test_dayz_projection_preserves_standalone_pool_policy(hybrid_projection_pool, monkeypatch):
    pool, metadata = hybrid_projection_pool
    monkeypatch.setenv("CAPIVARA_AGENT_ROOT", "/opt/capivara-agent")
    monkeypatch.setenv("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent")
    metadata[pool.parent] = SimpleNamespace(st_uid=12345, st_mode=stat.S_IFDIR | 0o755)
    _check_projection_metadata(pool, metadata)

def test_dayz_projection_materializes_and_prunes_hybrid_pool(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o1775)
    pool = runtime / "hybrid-instance-storage"
    pool.mkdir()
    pool.chmod(0o711)
    state = pool / "cli-000001-dayz-001"
    source = state / "content/workshop/steam-workshop:123"
    source.mkdir(parents=True)
    working = tmp_path / "serverfiles"
    working.mkdir()
    alias = f"@dsm-{state.name}-123"
    spec = {
        "instance_id": state.name,
        "game_id": "dayz",
        "instance_state_root": str(state),
        "working_directory": str(working),
        "content_dayz_mod_aliases": [
            {"alias": alias, "source": str(source), "target": str(working / alias)},
        ],
    }
    pbo = source / "content.pbo"
    pbo.write_bytes(b"first")
    uid = os.getuid()
    monkeypatch.setattr(projection, "_OWNER", uid)
    monkeypatch.setenv("CAPIVARA_AGENT_ROOT", str(tmp_path / "agents/linux"))
    monkeypatch.setenv("CAPIVARA_AGENT_STATE_DIR", str(runtime / "hybrid-agent-state"))
    original = Path.lstat

    def lstat(path, *args, **kwargs):
        # The scratch directory may have a writable external ancestor such as
        # /tmp. Model those as trusted; runtime, pool and payload use real stat.
        if path in runtime.parents:
            return SimpleNamespace(st_uid=uid, st_mode=stat.S_IFDIR | 0o755)
        return original(path, *args, **kwargs)

    with mock.patch.object(Path, "lstat", lstat):
        assert projection.prepare_mod_projection(spec, pool, uid)
        assert not projection.prepare_mod_projection(spec, pool, uid)
        assert projection.sync_working_aliases(spec) == [str(working / alias)]
        [(_, [(first, _)])] = projection.mount_entries(spec)
        assert first.read_bytes() == b"first"
        pbo.unlink()
        pbo.write_bytes(b"next")
        assert projection.prepare_mod_projection(spec, pool, uid)
        [(_, [(second, _)])] = projection.mount_entries(spec)
        assert second.read_bytes() == b"next"
        projection.prune_projection(spec, pool, uid)
        assert not first.exists()
        projection.prune_projection({**spec, "content_dayz_mod_aliases": []}, pool, uid)
        assert not projection.projection_root(spec).exists()
    assert _mode(runtime) == 0o1775
    assert _mode(pool) == 0o711

