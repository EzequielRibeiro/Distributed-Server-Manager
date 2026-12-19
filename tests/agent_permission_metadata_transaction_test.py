"""Permission-preserving manifest rollback in disposable service-owned storage."""
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents/linux/runtime"))
from server_update_transaction import prepare_staging, restore_files, snapshot_files
import maintenance_game_update as maintenance


def test_manifest_round_trip_mode_owner_group_and_user_xattr(tmp_path):
    manifest = tmp_path / "appmanifest_123.acf"
    manifest.write_bytes(b"original")
    manifest.chmod(0o640)
    os.setxattr(manifest, "user.dsm-test", b"original metadata")
    before = snapshot_files([manifest])
    serialized = maintenance._encode_snapshot(before)
    decoded = maintenance._decode_snapshot(serialized)
    assert decoded == before
    manifest.write_bytes(b"replacement")
    manifest.chmod(0o666)
    os.setxattr(manifest, "user.dsm-test", b"changed")
    restore_files(decoded)
    assert snapshot_files([manifest]) == before


def test_real_posix_acl_round_trip(tmp_path):
    if not shutil.which("setfacl"):
        pytest.skip("setfacl unavailable")
    manifest = tmp_path / "appmanifest_123.acf"
    manifest.write_bytes(b"before")
    manifest.chmod(0o600)
    other_uid = 65534 if os.getuid() != 65534 else 65533
    subprocess.run(["setfacl", "-m", f"u:{other_uid}:r--", str(manifest)], check=True)
    before = snapshot_files([manifest])
    assert "system.posix_acl_access" in before[str(manifest)].xattrs
    subprocess.run(["setfacl", "-b", str(manifest)], check=True)
    manifest.write_bytes(b"after")
    restore_files(before)
    assert snapshot_files([manifest]) == before


def test_legacy_checkpoint_existing_file_fails_closed_before_rollback(tmp_path, monkeypatch):
    target = tmp_path / "serverfiles"
    target.mkdir()
    checkpoint = {"state": "prepared", "target": str(target), "previous": None,
                  "affected_instances": ["dayz-002"], "provider_snapshot": {
                      str(target / "appmanifest.acf"): {
                          "existed": True, "data": "YQ==", "mode": 384}}}
    monkeypatch.setattr(maintenance, "_load", lambda *_: (checkpoint, tmp_path / "tx.json"))
    monkeypatch.setattr(maintenance, "_context", lambda *_: ("dayz-002", {}, {}))
    monkeypatch.setattr(maintenance, "_local_agent_config", lambda *_: {})
    monkeypatch.setattr(maintenance, "_all_stopped", lambda *_: None)
    swap = Mock()
    monkeypatch.setattr(maintenance, "rollback", swap)
    with pytest.raises(maintenance.MaintenanceGameUpdateError, match="permission checkpoint"):
        maintenance._rollback_transaction_locked({}, "tx")
    swap.assert_not_called()


def test_symlink_and_hardlink_manifest_refused(tmp_path):
    source = tmp_path / "private"
    source.write_bytes(b"private")
    link = tmp_path / "appmanifest.acf"
    link.symlink_to(source)
    with pytest.raises(PermissionError):
        snapshot_files([link])
    link.unlink()
    os.link(source, link)
    with pytest.raises(PermissionError):
        snapshot_files([link])
    assert source.read_bytes() == b"private"


def test_restore_refuses_replaced_symlink(tmp_path):
    manifest = tmp_path / "appmanifest.acf"
    manifest.write_bytes(b"old")
    snapshot = snapshot_files([manifest])
    manifest.unlink()
    other = tmp_path / "private"
    other.write_bytes(b"protected")
    manifest.symlink_to(other)
    with pytest.raises(PermissionError):
        restore_files(snapshot)
    assert manifest.is_symlink()
    assert other.read_bytes() == b"protected"


def test_failed_metadata_apply_preserves_current_file(tmp_path, monkeypatch):
    manifest = tmp_path / "appmanifest.acf"
    manifest.write_bytes(b"old")
    os.setxattr(manifest, "user.dsm-test", b"old")
    receipt = snapshot_files([manifest])
    manifest.write_bytes(b"current")
    def fail(*args, **kwargs):
        raise PermissionError("simulated metadata rejection")
    monkeypatch.setattr(os, "setxattr", fail)
    with pytest.raises(PermissionError):
        restore_files(receipt)
    assert manifest.read_bytes() == b"current"
    assert list(tmp_path.iterdir()) == [manifest]


def test_staging_private_at_start_of_copy(tmp_path, monkeypatch):
    target = tmp_path / "serverfiles"
    target.mkdir(mode=0o755)
    (target / "server.bin").write_bytes(b"original")
    copy = shutil.copytree
    def check(src, dst, **kwargs):
        if Path(src) == target:
            assert stat.S_IMODE(Path(dst).stat().st_mode) == 0o700
        return copy(src, dst, **kwargs)
    monkeypatch.setattr(shutil, "copytree", check)
    old = os.umask(0)
    try:
        staged = prepare_staging(target)
    finally:
        os.umask(old)
    assert (staged / "server.bin").read_bytes() == b"original"
    assert staged.stat().st_mode & 0o777 == target.stat().st_mode & 0o777


def test_snapshot_absent_parent_not_created_on_rollback(tmp_path):
    target = tmp_path / "missing" / "appmanifest.acf"
    receipt = snapshot_files([target])
    restore_files(receipt)
    assert not target.parent.exists()
