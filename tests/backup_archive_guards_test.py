"""Regression tests for fail-closed backup archive handling."""
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import nullcontext

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents" / "linux" / "runtime"))
import backup_client as backup


class BackupArchiveGuards(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(backup, "STATE_ROOT", Path(state)))
    def test_empty_selection_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "file.txt").write_text("ok")
            with self.assertRaisesRegex(ValueError, "no paths"):
                backup._selected(root, {"mode": "full", "exclude_paths": ["."]})
            with self.assertRaisesRegex(ValueError, "no paths"):
                backup._selected(root, {"mode": "full", "include_paths": ["missing"]})

    def test_agent_rejects_queued_retention_delete_without_opt_in(self):
        with (
            patch.dict(backup.os.environ, {}, clear=True),
            patch.object(backup, "_owned") as owned,
            patch.object(backup, "_artifact") as artifact,
        ):
            with self.assertRaisesRegex(ValueError, "automatic backup deletion is disabled"):
                backup._delete(
                    {"agent_id": "test"},
                    {"instance_id": "instance", "backup_id": "old", "reason": "age_retention"},
                )
            owned.assert_not_called()
            artifact.assert_not_called()

    def test_explicit_customer_delete_keeps_authorized_manual_semantics(self):
        # The Controller's customer workspace uses reason="customer".
        # This fixture tests an already-absent file: no real backup is removed.
        with (
            patch.dict(backup.os.environ, {}, clear=True),
            patch.object(backup, "_owned", return_value=({}, Path("."))),
            patch.object(backup, "_artifact", side_effect=FileNotFoundError),
        ):
            result = backup._delete(
                {"agent_id": "test"}, {
                    "instance_id": "test",
                    "backup_id": "already-absent",
                    "reason": "customer",
                },
            )
        self.assertTrue(result["already_absent"])

    def test_legacy_delete_without_reason_is_blocked(self):
        with patch.dict(backup.os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "automatic backup deletion is disabled"):
                backup._delete({"agent_id": "test"}, {"instance_id": "test", "backup_id": "old"})

    def test_privileged_restore_rejects_manifest_list_before_systemd(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            archive = Path(temp) / "list-manifest.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                for name, payload in ((backup.MANIFEST_NAME, b'[]'), ("world.dat", b"payload")):
                    info = tarfile.TarInfo(name)
                    info.size = len(payload)
                    tar.addfile(info, io.BytesIO(payload))
            with (
                patch.object(backup, "_owned", return_value=({}, root)),
                patch.object(backup, "_artifact", return_value=archive),
                patch.object(backup.subprocess, "run") as systemctl,
            ):
                with self.assertRaisesRegex(ValueError, "unsupported backup manifest"):
                    backup._restore_via_privileged_helper(
                        {"agent_id": "test"},
                        {"command_id": "test", "instance_id": "test", "backup_id": "test"},
                        "capivara-restore@{command_id}.service",
                    )
                systemctl.assert_not_called()

    def test_manifest_only_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "empty.tar.gz"
            with tarfile.open(path, "w:gz") as tar:
                payload = b"{}"
                info = tarfile.TarInfo(backup.MANIFEST_NAME)
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            with self.assertRaisesRegex(ValueError, "no instance files"):
                backup._validate_archive_payload(path)

    def test_real_archive_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            (root / "config.cfg").write_text("ok")
            archive = Path(temp) / "valid.tar.gz"
            backup._create_archive(root, [root], archive, "gzip", {"kind": "CapivaraInstanceBackup"})
            backup._validate_archive_payload(archive)

    def test_truncated_archive_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "broken.tar.gz"
            with tarfile.open(path, "w:gz") as tar:
                payload = b"hello" * 200
                info = tarfile.TarInfo("config.cfg")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            data = path.read_bytes()
            path.write_bytes(data[: max(1, len(data) // 2)])
            with self.assertRaises((tarfile.TarError, EOFError, OSError)):
                backup._validate_archive_payload(path)


    def test_privileged_restore_rejects_empty_before_systemd(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            archive = Path(temp) / "empty.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                payload = b'{"kind":"CapivaraInstanceBackup","backup_format":"capivara-instance"}'
                info = tarfile.TarInfo(backup.MANIFEST_NAME)
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            with (
                patch.object(backup, "_owned", return_value=({}, root)),
                patch.object(backup, "_artifact", return_value=archive),
                patch.object(backup.subprocess, "run") as systemctl,
            ):
                with self.assertRaisesRegex(ValueError, "no instance files"):
                    backup._restore_via_privileged_helper(
                        {"agent_id": "test"},
                        {"command_id": "test", "instance_id": "test", "backup_id": "test"},
                        "capivara-restore@{command_id}.service",
                    )
                systemctl.assert_not_called()


    def test_privileged_restore_rejects_missing_manifest_before_systemd(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            archive = Path(temp) / "missing-manifest.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                payload = b"world data"
                info = tarfile.TarInfo("world.dat")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            with (
                patch.object(backup, "_owned", return_value=({}, root)),
                patch.object(backup, "_artifact", return_value=archive),
                patch.object(backup.subprocess, "run") as systemctl,
            ):
                with self.assertRaisesRegex(ValueError, "manifest is missing"):
                    backup._restore_via_privileged_helper(
                        {"agent_id": "test"},
                        {"command_id": "test", "instance_id": "test", "backup_id": "test"},
                        "capivara-restore@{command_id}.service",
                    )
                systemctl.assert_not_called()


    def test_privileged_restore_rejects_incompatible_game_before_systemd(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            archive = Path(temp) / "wrong-game.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                manifest = b'{"kind":"CapivaraInstanceBackup","backup_format":"capivara-instance","game_id":"minecraft"}'
                info = tarfile.TarInfo(backup.MANIFEST_NAME)
                info.size = len(manifest)
                tar.addfile(info, io.BytesIO(manifest))
                payload = b"world data"
                info = tarfile.TarInfo("world.dat")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            with (
                patch.object(backup, "_owned", return_value=({"game_id": "dayz"}, root)),
                patch.object(backup, "_artifact", return_value=archive),
                patch.object(backup.subprocess, "run") as systemctl,
            ):
                with self.assertRaisesRegex(ValueError, "incompatible"):
                    backup._restore_via_privileged_helper(
                        {"agent_id": "test"},
                        {"command_id": "test", "instance_id": "test", "backup_id": "test"},
                        "capivara-restore@{command_id}.service",
                    )
                systemctl.assert_not_called()


    def test_archive_traversal_rejected_during_preflight(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "traversal.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                payload = b"bad"
                info = tarfile.TarInfo("../outside.txt")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            with self.assertRaisesRegex(ValueError, "unsafe path"):
                backup._validate_archive_payload(archive)


    def test_stopped_backup_empty_selection_never_stops_game(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            (root / "server.cfg").write_text("ok")
            with (
                patch.object(backup, "_owned", return_value=({"instance_id": "test"}, root)),
                patch.object(backup, "lifecycle") as lifecycle,
                patch.object(backup, "status") as status,
                patch.object(backup, "BACKUP_ROOT", Path(temp) / "backups"),
            ):
                with self.assertRaisesRegex(ValueError, "no paths"):
                    backup._create(
                        {"agent_id": "test"},
                        {"instance_id": "test", "policy": {
                            "mode": "full", "consistency": "stopped",
                            "include_paths": ["nonexistent"],
                        }},
                    )
                lifecycle.assert_not_called()
                status.assert_not_called()


    def test_direct_restore_missing_manifest_never_stops_game(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            (root / "server.cfg").write_text("existing")
            archive = Path(temp) / "missing-manifest.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                payload = b"world data"
                info = tarfile.TarInfo("world.dat")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            with (
                patch.object(backup, "_owned", return_value=({}, root)),
                patch.object(backup, "_artifact", return_value=archive),
                patch.object(backup, "status", return_value={"observed_state": "running"}),
                patch.object(backup, "lifecycle") as lifecycle,
            ):
                with self.assertRaisesRegex(ValueError, "manifest is missing"):
                    backup._restore_direct(
                        {"agent_id": "test"},
                        {"instance_id": "test", "backup_id": "test"},
                    )
                lifecycle.assert_not_called()
                self.assertEqual((root / "server.cfg").read_text(), "existing")


class DayZProjectionBackupGuards(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.instance = "cli-000001-dayz-001"
        self.pool = self.base / "runtime/hybrid-instance-storage"
        self.root = self.pool / self.instance
        self.mod = self.root / "content/workshop/steam-workshop:2289456201"
        self.mod.mkdir(parents=True)
        self.alias = f"@dsm-{self.instance}-2289456201"
        self.generation = "a" * 64
        self.projection = self.pool / ".capivara-dayz-mods" / self.instance
        self.projected = self.projection / "payload" / self.generation / self.alias
        self.projected.mkdir(parents=True)
        self.publish({self.alias: {"mod.cpp": False, "addons": True}})
        self.source = self.mod / "mod.cpp"
        self.source.write_bytes(b"protected workshop fixture")
        self.source.chmod(0o750)
        self.target = self.projected / "mod.cpp"
        self.target.hardlink_to(self.source)
        self.identity = (os.getuid(), os.getgid())
        # Exercise real O_NOFOLLOW, inode identities, links, archives and modes
        # as the ordinary CI user. Only the privileged pool/owner fixture is
        # simulated here; the existing systemd suite tests real UID 0 custody.
        if os.geteuid() != 0:
            self.enterContext(patch.object(backup, "_PROJECTION_OWNER", os.getuid()))
            self.enterContext(patch.object(backup, "verify_private_pool_custody"))
        self.enterContext(patch.dict(os.environ, {"CAPIVARA_DSM_ROOT": str(self.base)}))
        state = self.base / "backup-state"
        dest = state / "backups"
        self.archive_dir = dest / self.instance
        self.archive_dir.mkdir(parents=True, mode=0o700)
        self.enterContext(patch.object(backup, "STATE_ROOT", state))
        self.enterContext(patch.object(backup, "BACKUP_ROOT", dest))
        self.enterContext(patch.object(backup, "backup_create_lock", return_value=nullcontext()))
        self.record = {"instance_id": self.instance, "adapter": "systemd", "game_id": "dayz",
                       "instance_state_root": str(self.root), "files_root": str(self.root),
                       "storage_limit_bytes": 1024 * 1024}
        self.policy = {"consistency": "live", "mode": "full", "compression": "gzip"}

    def publish(self, layout, generation=None):
        path = self.projection / "current.json"
        path.write_text(json.dumps([generation or self.generation, layout]))
        path.chmod(0o644)

    def create(self):
        return backup.create_hybrid_live_archive(self.record, self.root, self.policy, self.identity)

    def reject(self):
        with self.assertRaises((PermissionError, OSError, ValueError)):
            self.create()
        self.assertEqual(list(self.archive_dir.iterdir()), [])

    def test_117_protected_links_archived_as_regular_files_without_metadata_change(self):
        source_addons = self.mod / "Addons"
        source_addons.mkdir()
        target_addons = self.projected / "addons"
        target_addons.mkdir()
        for i in range(116):
            src = source_addons / f"file-{i}.pbo"
            src.write_bytes(f"fixture-{i}".encode())
            src.chmod(0o750)
            (target_addons / src.name).hardlink_to(src)
        prior = {str(f): backup._link_identity(f.stat()) for f in self.mod.rglob("*") if f.is_file()}
        with patch.object(backup, "lifecycle") as lifecycle:
            result = self.create()
            lifecycle.assert_not_called()
        archive = Path(result["artifact_path"])
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        self.assertEqual(backup._digest(archive), result["sha256"])
        backup._validate_archive_payload(archive)
        with tarfile.open(archive, "r:gz") as tar:
            files = [m for m in tar.getmembers() if m.isfile() and m.name != backup.MANIFEST_NAME]
            self.assertEqual(len(files), 117)
            self.assertTrue(all(m.isfile() and not m.islnk() for m in files))
            self.assertEqual(tar.extractfile(next(m for m in files if m.name.endswith("mod.cpp"))).read(),
                             b"protected workshop fixture")
        self.assertEqual(prior, {str(f): backup._link_identity(f.stat()) for f in self.mod.rglob("*") if f.is_file()})

    def test_partial_selection_preserves_same_proof(self):
        self.policy.update(mode="partial", include_paths=[self.source.relative_to(self.root).as_posix()])
        result = self.create()
        with tarfile.open(result["artifact_path"]) as tar:
            self.assertEqual(tar.extractfile(self.source.relative_to(self.root).as_posix()).read(),
                             b"protected workshop fixture")

    def test_non_dayz_keeps_generic_rejection(self):
        self.record["game_id"] = "minecraft"
        self.reject()

    def test_noncanonical_record_keeps_generic_rejection(self):
        self.record["adapter"] = "custom"
        self.reject()

    def test_additional_external_link_denied(self):
        (self.base / "external").hardlink_to(self.source)
        self.reject()

    def test_only_external_link_not_projection_denied(self):
        self.target.unlink()
        (self.base / "external").hardlink_to(self.source)
        self.reject()

    def test_wrong_projection_inode_denied(self):
        self.target.unlink()
        (self.base / "external").hardlink_to(self.source)
        self.target.write_bytes(b"wrong inode")
        self.reject()

    def test_other_instance_projection_denied(self):
        other = self.projection.with_name("another-instance")
        self.projection.rename(other)
        self.reject()

    def test_stale_generation_denied(self):
        self.publish({self.alias: {"mod.cpp": False}}, generation="b" * 64)
        self.reject()

    def test_unlisted_alias_denied(self):
        self.publish({"@dsm-other-2289456201": {"mod.cpp": False}})
        self.reject()

    def test_unlisted_projected_file_denied(self):
        self.publish({self.alias: {"another.cpp": False}})
        self.reject()

    def test_projection_symlink_denied(self):
        actual = self.target.with_name("actual")
        self.target.rename(actual)
        self.target.symlink_to(actual.name)
        self.reject()

    def test_manifest_symlink_denied(self):
        actual = self.projection / "not-current.json"
        manifest = self.projection / "current.json"
        manifest.rename(actual)
        manifest.symlink_to(actual.name)
        self.reject()

    def test_unprotected_source_denied(self):
        self.source.chmod(0o770)
        self.reject()

    def test_unprotected_source_directory_denied(self):
        self.mod.chmod(0o775)
        self.reject()

    def test_unprotected_projection_directory_denied(self):
        self.projected.chmod(0o775)
        self.reject()

    def test_unrelated_private_hardlink_denied_even_with_valid_projection(self):
        outside_content = self.root / "private.dat"
        outside_content.write_bytes(b"not Workshop")
        outside_content.chmod(0o600)
        (self.base / "external").hardlink_to(outside_content)
        self.reject()

    def test_changed_projection_during_archive_rejected_and_previous_preserved(self):
        previous = Path(self.create()["artifact_path"])
        digest = backup._digest(previous)
        addfile = tarfile.TarFile.addfile

        def change_projection(archive, item, fileobj=None):
            addfile(archive, item, fileobj)
            if item.name.endswith("mod.cpp"):
                self.target.unlink()

        with patch.object(tarfile.TarFile, "addfile", change_projection):
            with self.assertRaises(OSError):
                self.create()
        self.assertEqual(list(self.archive_dir.iterdir()), [previous])
        self.assertEqual(backup._digest(previous), digest)

    def test_manifest_changed_during_archive_rejected(self):
        addfile = tarfile.TarFile.addfile

        def change_manifest(archive, item, fileobj=None):
            addfile(archive, item, fileobj)
            if item.name.endswith("mod.cpp"):
                self.publish({self.alias: {"mod.cpp": False}}, generation="b" * 64)

        with patch.object(tarfile.TarFile, "addfile", change_manifest):
            self.reject()


if __name__ == "__main__":
    unittest.main()
