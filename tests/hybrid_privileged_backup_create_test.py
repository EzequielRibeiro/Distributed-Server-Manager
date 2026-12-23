"""Focused Hybrid live backup contracts in disposable directories."""
from contextlib import nullcontext
import hashlib
import os
from pathlib import Path
import sys
import tarfile
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents/linux/runtime"))
import backup_client
from hybrid_private_storage import canonical_record, targets_private_storage, measure_private_storage, request_storage_usage


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    state = tmp_path / "state"
    root = tmp_path / "private"
    root.mkdir()
    (root / "runtime").mkdir()
    (root / "runtime/world.dat").write_bytes(b"live world fixture")
    dest = state / "backups"
    directory = dest / "instance-one"
    directory.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(backup_client, "STATE_ROOT", state)
    monkeypatch.setattr(backup_client, "BACKUP_ROOT", dest)
    monkeypatch.setattr(backup_client, "backup_create_lock", lambda *a, **k: nullcontext())
    record = {"instance_id": "instance-one", "game_id": "minecraft",
              "runtime_id": "minecraft.java.neoforge",
              "instance_state_root": str(root), "files_root": str(root / "runtime"),
              "storage_limit_bytes": 1024 * 1024}
    policy = {"consistency": "live", "mode": "full", "compression": "gzip"}
    identity = (os.getuid(), os.getgid())
    return record, root, policy, identity, directory


def test_archive_receipt_real_bytes_and_no_lifecycle(fixture):
    record, root, policy, identity, directory = fixture
    (root / "recovery.dat").write_bytes(b"recovery evidence")
    with patch.object(backup_client, "lifecycle") as lifecycle:
        result = backup_client.create_hybrid_live_archive(record, root, policy, identity)
        lifecycle.assert_not_called()
    archive = Path(result["artifact_path"])
    assert archive.parent == directory
    assert result["size_bytes"] == archive.stat().st_size
    assert result["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert result["quota_total_used_bytes"] == len(b"live world fixture") + len(b"recovery evidence")
    assert result["quota_backup_used_bytes"] == archive.stat().st_size
    assert archive.stat().st_mode & 0o777 == 0o600
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        assert not any(m.name.endswith("recovery.dat") for m in members)
        item = next(m for m in members if m.name.lstrip("./") == "world.dat")
        assert tar.extractfile(item).read() == b"live world fixture"


def test_stopped_archive_checks_witness_before_and_after_writing(fixture):
    record, root, policy, identity, directory = fixture
    policy["consistency"] = "stopped"
    calls = []

    def witness():
        calls.append(True)
        if len(calls) == 2:
            raise RuntimeError("stopped witness changed")

    assert backup_client.create_hybrid_live_archive(
        record, root, policy, identity, preflight=True,
    ) == {"preflight": True}
    assert not list(directory.iterdir())
    with pytest.raises(RuntimeError, match="stopped witness changed"):
        backup_client.create_hybrid_live_archive(
            record, root, policy, identity, stopped_check=witness,
        )
    assert len(calls) == 2
    assert not list(directory.iterdir())


def test_overquota_preserves_existing_archive(fixture):
    record, root, policy, identity, directory = fixture
    previous = backup_client.create_hybrid_live_archive(record, root, policy, identity)
    archive = Path(previous["artifact_path"])
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    record["storage_limit_bytes"] = 1
    with pytest.raises(OSError, match="exceeds storage quota"):
        backup_client.create_hybrid_live_archive(record, root, policy, identity)
    assert list(directory.iterdir()) == [archive]
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == digest


def test_reject_stopped_policy_without_game_transition(fixture):
    record, root, policy, identity, directory = fixture
    policy["consistency"] = "stopped"
    with patch.object(backup_client, "lifecycle") as lifecycle:
        with pytest.raises(ValueError, match="live consistency"):
            backup_client.create_hybrid_live_archive(record, root, policy, identity)
        lifecycle.assert_not_called()
    assert not list(directory.iterdir())


def test_unsafe_symlink_source_and_destination_refused(fixture):
    record, root, policy, identity, directory = fixture
    external = root.parent / "outside"
    external.mkdir()
    (external / "sensitive").write_bytes(b"outside fixture")
    link = root / "escape"
    link.symlink_to(external)
    with pytest.raises(OSError):
        backup_client.create_hybrid_live_archive(record, root, policy, identity)
    assert not list(directory.iterdir())
    link.unlink()
    directory.rmdir()
    directory.symlink_to(external)
    with pytest.raises(OSError):
        backup_client.create_hybrid_live_archive(record, root, policy, identity)
    assert (external / "sensitive").read_bytes() == b"outside fixture"


def test_canonical_and_custom_pool_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("CAPIVARA_DSM_ROOT", str(tmp_path))
    instance = "instance-one"
    root = tmp_path / "runtime/hybrid-instance-storage" / instance
    record = {"instance_id": instance, "adapter": "systemd",
              "instance_state_root": str(root), "files_root": str(root / "runtime")}
    assert canonical_record(record, instance)
    assert targets_private_storage(record, root, instance)
    assert not canonical_record(record, "instance-two")
    record["files_root"] = str(root / ".." / "instance-two")
    assert not canonical_record(record, instance)
    assert targets_private_storage(record, root, instance)
    custom = tmp_path / "custom" / instance
    record.update(instance_state_root=str(custom), files_root=str(custom))
    assert not targets_private_storage(record, custom, instance)


def test_installation_is_confined_and_fenced():
    unit = (ROOT / "systemd/dsm-hybrid-agent-backup-create@.service.in").read_text()
    assert "ProtectSystem=strict" in unit
    assert "ReadOnlyPaths=@DSM_ROOT@/runtime/hybrid-instance-storage" in unit
    assert "Environment=DSM928_AGENT_PRIVILEGED_FLOCK=1" in unit
    assert "NoNewPrivileges=true" in unit
    assert "CAPIVARA_AGENT_MODE=hybrid" in unit
    assert "ExecCondition=/usr/bin/python3 -I -B /usr/local/libexec/capivara-dsm-hybrid-private/admission.py" in unit
    assert "CAPIVARA_AGENT_ROOT=/usr/local/libexec/capivara-dsm-hybrid-private/agents/linux" in unit
    assert "ExecStart=/usr/bin/python3 -I -B @DSM_ROOT@/agents/" not in unit
    installer = (ROOT / "installer/install_hybrid_runtime_substrate.sh").read_text()
    assert "CAPIVARA_BACKUP_CREATE_UNIT_TEMPLATE=dsm-hybrid-agent-backup-create@{command_id}.service" in installer
    assert 'backupCreateUnit.test(unit) && verb == "start"' in installer
    assert 'unit.indexOf("dsm-hybrid-agent-backup-create@")' not in installer

def test_private_measurement_counts_real_files_once_and_never_follows_link(tmp_path):
    root = tmp_path / "private"
    root.mkdir()
    (root / "world").write_bytes(b"world")
    (root / "hardlink").hardlink_to(root / "world")
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside")
    assert measure_private_storage(root) == 5
    with pytest.raises(OSError, match="safe observation limit"):
        measure_private_storage(root, max_entries=1)
    (root / "alias").symlink_to(outside)
    with pytest.raises(OSError, match="symlink in managed storage"):
        measure_private_storage(root)


def test_private_measurement_receipt_binding(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    monkeypatch.setenv("CAPIVARA_DSM_ROOT", str(tmp_path))
    monkeypatch.setenv("CAPIVARA_BACKUP_CREATE_UNIT_TEMPLATE",
                       "dsm-hybrid-agent-backup-create@{command_id}.service")
    instance = "instance-one"
    root = tmp_path / "runtime/hybrid-instance-storage" / instance
    state = tmp_path / "state"
    requests = state / "privileged-backup-create"
    requests.mkdir(parents=True)
    record = {"instance_id": instance, "agent_id": "agent-one", "adapter": "systemd",
              "instance_state_root": str(root), "files_root": str(root / "runtime")}
    mismatch = False
    def completed(*args, **kwargs):
        request = next(requests.glob("*.request.json"))
        payload = json.loads(request.read_text())
        assert set(payload) == {"schema_version", "kind", "action", "instance_id", "agent_id", "command_id"}
        assert payload["action"] == "storage_usage"
        from hybrid_private_storage import STORAGE_OBSERVATION_SECONDS, STORAGE_REQUEST_TIMEOUT_SECONDS
        assert STORAGE_OBSERVATION_SECONDS >= 20
        assert kwargs["timeout"] == STORAGE_REQUEST_TIMEOUT_SECONDS
        assert STORAGE_REQUEST_TIMEOUT_SECONDS > STORAGE_OBSERVATION_SECONDS
        payload.update(status="completed", operation={"used_bytes": 123})
        if mismatch:
            payload["instance_id"] = "other"
        result = requests / request.name.replace(".request.json", ".result.json")
        result.write_text(json.dumps(payload))
        result.chmod(0o600)
        return SimpleNamespace(returncode=0)
    with patch("hybrid_private_storage.subprocess.run", side_effect=completed):
        assert request_storage_usage({"agent_id": "agent-one"}, record, state) == 123
        mismatch = True
        assert request_storage_usage({"agent_id": "agent-one"}, record, state) is None
    assert not list(requests.iterdir())


def test_snapshot_activation_and_rollback_are_fail_closed():
    installer = (ROOT / "installer/install_hybrid_runtime_substrate.sh").read_text()
    updater = (ROOT / "update.sh").read_text()
    provisioner = (ROOT / "installer/hybrid_private_snapshot.py").read_text()
    assert 'verify_reviewed_artifact(payload)' in provisioner
    assert 'shutil.copytree(payload / "agents", stage / "agents")' in provisioner
    assert 'shutil.copytree(Path(installed)' not in provisioner
    assert 'admission.py" check "${DSM_ROOT}"' in installer
    assert 'hybrid_private_snapshot}/systemd/dsm-hybrid-agent-backup-create@.service.in' in installer
    rollback = updater[updater.index("\nrollback() {"):]
    for name in ("dsm-hybrid-agent-backup-create@.service",
                 "41-hybrid-backup-create.conf", "49-capivara-hybrid-private-backup.rules"):
        assert name in rollback[:rollback.index("# Reconcile privileged Hybrid substrate")]

@pytest.mark.skipif(os.geteuid() != 0, reason="requires disposable UID 0 fixture")
def test_root_owned_sticky_ancestor_protects_pool_without_disabling_service_writes():
    import pwd
    import subprocess
    import tempfile
    from hybrid_private_storage import verify_private_pool_custody

    account = pwd.getpwnam("nobody")
    with tempfile.TemporaryDirectory(prefix="hybrid-custody-") as name:
        fixture_root = Path(name)
        fixture_root.chmod(0o755)
        parent = fixture_root / "runtime"
        parent.mkdir(mode=0o755)
        os.chown(parent, account.pw_uid, account.pw_gid)
        pool = parent / "hybrid-instance-storage"
        pool.mkdir(mode=0o711)
        with pytest.raises(PermissionError, match="unsafe Hybrid private storage ancestor"):
            verify_private_pool_custody(pool)
        # Execute the exact embedded installer custody step, without running
        # systemctl or modifying the installed DSM.
        import grp
        installer = (ROOT / "installer/install_hybrid_runtime_substrate.sh").read_text()
        code = installer.split("<<'PY_CUSTODY'\n", 1)[1].split("\nPY_CUSTODY", 1)[0]
        subprocess.run([sys.executable, "-I", "-B", "-c", code, str(fixture_root),
                        account.pw_name, grp.getgrgid(account.pw_gid).gr_name], check=True)
        assert parent.stat().st_uid == 0
        assert parent.stat().st_gid == account.pw_gid
        assert parent.stat().st_mode & 0o7777 == 0o1775
        verify_private_pool_custody(pool)
        identity = dict(user=account.pw_uid, group=account.pw_gid, extra_groups=[])
        code = ("from pathlib import Path; import sys; "
                "p=Path(sys.argv[1]); (p/'service-entry').write_text('ok'); "
                "(p/'service-entry').rename(p/'service-renamed')")
        subprocess.run([sys.executable, "-I", "-B", "-c", code, str(parent)],
                       check=True, **identity)
        assert (parent / "service-renamed").read_text() == "ok"
        prior = pool.stat()
        denied = subprocess.run(["mv", str(pool), str(parent / "replaced")],
                                capture_output=True, **identity)
        assert denied.returncode != 0
        assert os.path.samestat(prior, pool.stat())
        parent.chmod(0o0775)
        with pytest.raises(PermissionError, match="unsafe Hybrid private storage ancestor"):
            verify_private_pool_custody(pool)


@pytest.mark.skipif(os.geteuid() != 0, reason="requires disposable UID 0 fixture")
def test_root_owned_sticky_ancestor_dayz_projection_backup(tmp_path, monkeypatch):
    import json
    import pwd

    # The existing privileged CI job selects root_owned_sticky_ancestor tests.
    account = pwd.getpwnam("nobody")
    identity = (account.pw_uid, account.pw_gid)
    # pytest's temporary hierarchy may belong to the invoking unprivileged
    # user; use a separate root-owned path for the real custody check.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="hybrid-dayz-backup-custody-") as name:
        base = Path(name)
        runtime = base / "runtime"
        runtime.mkdir()
        os.chown(runtime, 0, identity[1])
        runtime.chmod(0o1775)
        pool = runtime / "hybrid-instance-storage"
        pool.mkdir(mode=0o711)
        instance = "cli-000001-dayz-001"
        root = pool / instance
        root.mkdir(mode=0o710)
        content = root / "content"
        workshop = content / "workshop"
        source_dir = workshop / "steam-workshop:2289456201"
        for path in (content, workshop, source_dir):
            path.mkdir(mode=0o750)
            os.chown(path, *identity)
        source = source_dir / "mod.cpp"
        source.write_bytes(b"private Workshop payload")
        os.chown(source, *identity)
        source.chmod(0o750)
        generation = "a" * 64
        alias = f"@dsm-{instance}-2289456201"
        projection = pool / ".capivara-dayz-mods" / instance
        target_dir = projection / "payload" / generation / alias
        target_dir.mkdir(parents=True, mode=0o755)
        target = target_dir / "mod.cpp"
        target.hardlink_to(source)
        (projection / "current.json").write_text(json.dumps([generation, {alias: {"mod.cpp": False}}]))
        (projection / "current.json").chmod(0o644)
        dest = base / "backups"
        directory = dest / instance
        directory.mkdir(parents=True, mode=0o700)
        os.chown(dest, *identity)
        os.chown(directory, *identity)
        monkeypatch.setenv("CAPIVARA_DSM_ROOT", str(base))
        monkeypatch.setattr(backup_client, "BACKUP_ROOT", dest)
        monkeypatch.setattr(backup_client, "STATE_ROOT", base)
        monkeypatch.setattr(backup_client, "backup_create_lock", lambda *a, **k: nullcontext())
        record = {"instance_id": instance, "game_id": "dayz", "adapter": "systemd",
                  "instance_state_root": str(root), "files_root": str(root), "storage_limit_bytes": 1024 ** 2}
        policy = {"consistency": "live", "mode": "full", "compression": "gzip"}
        prior = source.stat()
        result = backup_client.create_hybrid_live_archive(record, root, policy, identity)
        archive = Path(result["artifact_path"])
        assert (archive.stat().st_uid, archive.stat().st_gid) == identity
        assert archive.stat().st_mode & 0o777 == 0o600
        with tarfile.open(archive) as tar:
            member = next(item for item in tar.getmembers() if item.name.endswith("mod.cpp"))
            assert member.isfile() and not member.islnk()
            assert tar.extractfile(member).read() == b"private Workshop payload"
        assert backup_client._link_identity(source.stat()) == backup_client._link_identity(prior)
        # An extra link even into a protected fixture is not part of the
        # two-link proof. Failure removes only the incomplete new archive.
        (base / "unexpected").hardlink_to(source)
        with pytest.raises(PermissionError, match="nonpublic hard link"):
            backup_client.create_hybrid_live_archive(record, root, policy, identity)
        assert list(directory.iterdir()) == [archive]
        assert backup_client._digest(archive) == result["sha256"]
