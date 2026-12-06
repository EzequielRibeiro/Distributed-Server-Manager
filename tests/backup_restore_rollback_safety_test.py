#!/usr/bin/env python3
"""Fail-closed backup restore regression coverage."""
from __future__ import annotations

import sys
import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents/linux/runtime"))
import backup_client


class RestoreRollbackSafetyTest(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(backup_client, "STATE_ROOT", Path(state)))
    @staticmethod
    def _valid_archive(path):
        with tarfile.open(path, "w") as archive:
            for name, payload in (
                (backup_client.MANIFEST_NAME, b'{"kind":"CapivaraInstanceBackup","backup_format":"capivara-instance"}'),
                ("world.dat", b"restored"),
            ):
                entry = tarfile.TarInfo(name)
                entry.size = len(payload)
                archive.addfile(entry, io.BytesIO(payload))

    def test_preexisting_previous_is_preserved_without_stopping(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            previous = Path(temp) / "instance.c5-previous"
            previous.mkdir()
            sentinel = previous / "world.dat"
            sentinel.write_text("keep")
            with (
                patch.object(backup_client, "_owned", return_value=({}, root)),
                patch.object(backup_client, "_artifact", return_value=Path(temp) / "backup.tar"),
                patch.object(backup_client, "status", return_value={"observed_state": "running"}),
                patch.object(backup_client, "lifecycle") as lifecycle,
            ):
                with self.assertRaisesRegex(RuntimeError, "pre-existing recovery"):
                    backup_client._restore_direct({}, {"instance_id": "test", "backup_id": "test"})
                lifecycle.assert_not_called()
            self.assertEqual(sentinel.read_text(), "keep")
            self.assertTrue(root.exists())

    def test_staging_permission_denied_keeps_game_running(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            (root / "world.dat").write_text("original")
            archive = Path(temp) / "backup.tar"
            self._valid_archive(archive)
            with (
                patch.object(backup_client, "_owned", return_value=({}, root)),
                patch.object(backup_client, "_artifact", return_value=archive),
                patch.object(backup_client, "status", return_value={"observed_state": "running"}),
                patch.object(backup_client.tempfile, "mkdtemp",
                             side_effect=PermissionError("adjacent parent inaccessible")),
                patch.object(backup_client, "lifecycle") as lifecycle,
            ):
                with self.assertRaisesRegex(PermissionError, "parent inaccessible"):
                    backup_client._restore_direct({}, {"instance_id": "test", "backup_id": "test"})
                lifecycle.assert_not_called()
            self.assertEqual((root / "world.dat").read_text(), "original")

    def test_partial_swap_restores_original_if_activation_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            (root / "world.dat").write_text("original")
            self._valid_archive(Path(temp) / "backup.tar")
            original_replace = backup_client.os.replace
            calls = []

            def replace(src, dst):
                calls.append((Path(src), Path(dst)))
                if len(calls) == 2:
                    raise OSError("activation failed")
                return original_replace(src, dst)

            with (
                patch.object(backup_client, "_owned", return_value=({}, root)),
                patch.object(backup_client, "_artifact", return_value=Path(temp) / "backup.tar"),
                patch.object(backup_client, "status", return_value={"observed_state": "stopped"}),
                patch.object(backup_client, "_validate_archive_payload"),
                patch.object(backup_client, "_safe_extract", return_value=None),
                patch.object(backup_client.os, "replace", side_effect=replace),
            ):
                with self.assertRaisesRegex(OSError, "activation failed"):
                    backup_client._restore_direct({}, {"instance_id": "test", "backup_id": "test"})
            self.assertEqual((root / "world.dat").read_text(), "original")
            self.assertFalse((Path(temp) / "instance.c5-previous").exists())


    def test_restart_failure_restores_original_and_reports_recovery_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            (root / "world.dat").write_text("original")
            self._valid_archive(Path(temp) / "backup.tar")
            starts = []

            def lifecycle(_config, _instance, action):
                if action == "start":
                    starts.append(action)
                    raise RuntimeError("start unavailable")

            with (
                patch.object(backup_client, "_owned", return_value=({}, root)),
                patch.object(backup_client, "_artifact", return_value=Path(temp) / "backup.tar"),
                patch.object(backup_client, "status", return_value={"observed_state": "running"}),
                patch.object(backup_client, "lifecycle", side_effect=lifecycle),
                patch.object(backup_client, "_validate_archive_payload"),
                patch.object(backup_client, "_safe_extract", return_value=None),
            ):
                with self.assertRaisesRegex(RuntimeError, "restart recovery failed"):
                    backup_client._restore_direct({}, {"instance_id": "test", "backup_id": "test"})

            self.assertEqual(len(starts), 2)
            self.assertEqual((root / "world.dat").read_text(), "original")
            self.assertFalse((Path(temp) / "instance.c5-previous").exists())


    def test_privileged_staging_preserves_original_uid_gid(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            original = base / "instance"
            original.mkdir()
            stage = base / "stage"
            stage.mkdir()
            nested = stage / "mpmissions"
            nested.mkdir()
            world = nested / "world.dat"
            world.write_text("unchanged")
            expected = original.stat()
            with (
                patch.object(backup_client.os, "geteuid", return_value=0),
                patch.object(backup_client.os, "chown") as chown,
            ):
                backup_client._preserve_restored_owner(stage, original)
            self.assertEqual(
                {call.args[0] for call in chown.call_args_list},
                {stage, nested, world},
            )
            for call in chown.call_args_list:
                self.assertEqual(call.args[1:], (expected.st_uid, expected.st_gid))
            self.assertEqual(world.read_text(), "unchanged")
            self.assertEqual(stage.stat().st_mode & 0o7777, original.stat().st_mode & 0o7777)

    def test_dayz_restore_keeps_workshop_agent_owned_and_runtime_readonly(self):
        import os
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            original = base / "instance"
            original.mkdir(mode=0o710)
            stage = base / "stage"
            stage.mkdir()
            mod = stage / "content/workshop/steam-workshop:2289456201"
            addons = mod / "Addons"
            addons.mkdir(parents=True)
            pbo = addons / "namalsk.pbo"
            pbo.write_bytes(b"original PBO")
            pbo.chmod(0o666)
            alias = mod / "addons"
            alias.symlink_to("Addons")
            mission = stage / "mpmissions"
            mission.mkdir()
            save = mission / "world.dat"
            save.write_bytes(b"save")
            runtime_uid = original.stat().st_uid
            agent_uid = runtime_uid + 1
            agent_gid = original.stat().st_gid + 1
            def account(name):
                return SimpleNamespace(pw_uid=runtime_uid if name == "capivara-instance" else agent_uid)
            record = {"game_id": "dayz", "instance_state_root": str(original)}
            with (
                patch.object(backup_client.os, "geteuid", return_value=0),
                patch.object(backup_client.pwd, "getpwnam", side_effect=account),
                patch.object(backup_client.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=agent_gid)),
                patch.object(backup_client.os, "chown") as chown,
            ):
                backup_client._preserve_restored_owner(stage, original, {alias}, record=record)
            owners = {call.args[0]: call.args[1:] for call in chown.call_args_list}
            for path in (stage / "content", mod.parent, mod, addons, pbo):
                self.assertEqual(owners[path], (agent_uid, agent_gid))
                self.assertFalse(path.stat().st_mode & 0o022)
            for path in (stage, mission, save):
                self.assertEqual(owners[path], (runtime_uid, original.stat().st_gid))
            self.assertNotIn(alias, owners)
            self.assertEqual(os.readlink(alias), "Addons")
            self.assertEqual(pbo.read_bytes(), b"original PBO")
            self.assertEqual(pbo.stat().st_mode & 0o777, 0o644)

    def test_unprivileged_staging_does_not_attempt_chown(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            original = base / "instance"
            original.mkdir()
            stage = base / "stage"
            stage.mkdir()
            with (
                patch.object(backup_client.os, "geteuid", return_value=1000),
                patch.object(backup_client.os, "chown") as chown,
            ):
                backup_client._preserve_restored_owner(stage, original)
            chown.assert_not_called()


    def test_cleanup_failure_does_not_rollback_successful_activation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            (root / "world.dat").write_text("original")
            previous = Path(temp) / "instance.c5-previous"
            self._valid_archive(Path(temp) / "backup.tar")
            rmtree = backup_client.shutil.rmtree

            def remove(path, *args, **kwargs):
                if Path(path) == previous:
                    raise OSError("cleanup unavailable")
                return rmtree(path, *args, **kwargs)

            with (
                patch.object(backup_client, "_owned", return_value=({}, root)),
                patch.object(backup_client, "_artifact", return_value=Path(temp) / "backup.tar"),
                patch.object(backup_client, "status", return_value={"observed_state": "stopped"}),
                patch.object(backup_client, "_validate_archive_payload"),
                patch.object(backup_client, "_safe_extract", return_value=None),
                patch.object(backup_client.shutil, "rmtree", side_effect=remove),
                patch.object(backup_client, "_digest", return_value="test"),
            ):
                result = backup_client._restore_direct(
                    {}, {"instance_id": "test", "backup_id": "test"}
                )
            self.assertEqual(result["backup_id"], "test")
            self.assertTrue(root.exists())
            self.assertTrue(previous.exists())
            self.assertEqual((previous / "world.dat").read_text(), "original")


    def test_extraction_failure_leaves_original_instance_running(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            root.mkdir()
            sentinel = root / "world.dat"
            sentinel.write_text("original")
            self._valid_archive(Path(temp) / "backup.tar")
            actions = []
            def lifecycle(_config, _instance, action):
                actions.append(action)
            with (
                patch.object(backup_client, "_owned", return_value=({}, root)),
                patch.object(backup_client, "_artifact", return_value=Path(temp) / "backup.tar"),
                patch.object(backup_client, "status", return_value={"observed_state": "running"}),
                patch.object(backup_client, "lifecycle", side_effect=lifecycle),
                patch.object(backup_client, "_validate_archive_payload"),
                patch.object(backup_client, "_safe_extract", side_effect=ValueError("damaged archive")),
            ):
                with self.assertRaisesRegex(ValueError, "damaged archive"):
                    backup_client._restore_direct({}, {"instance_id": "test", "backup_id": "test"})
            self.assertEqual(actions, [])
            self.assertEqual(sentinel.read_text(), "original")


if __name__ == "__main__":
    unittest.main()
