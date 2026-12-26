#!/usr/bin/env python3
"""Windows Agent backup must operate on instance-private state."""

from __future__ import annotations

import importlib.util
import os
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _load_backup_client():
    module_path = ROOT / "agents/windows/runtime/backup_client.py"

    runtime_stub = types.ModuleType("instance_runtime")
    runtime_stub.get_instance = lambda instance_id: None
    runtime_stub.lifecycle = lambda config, instance_id, action: {}
    runtime_stub.status = lambda config, instance_id: {
        "observed_state": "stopped"
    }

    sentinel = object()
    previous = sys.modules.get("instance_runtime", sentinel)

    try:
        sys.modules["instance_runtime"] = runtime_stub

        spec = importlib.util.spec_from_file_location(
            "capivara_windows_backup_client_root_test",
            module_path,
        )

        if spec is None or spec.loader is None:
            raise RuntimeError(
                f"unable to load backup client from {module_path}"
            )

        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    finally:
        if previous is sentinel:
            sys.modules.pop("instance_runtime", None)
        else:
            sys.modules["instance_runtime"] = previous


backup_client = _load_backup_client()


class WindowsBackupClientInstanceRootTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

        self.shared = self.root / "shared-game-content"
        self.private = self.root / "instance-private"

        self.shared.mkdir()
        self.private.mkdir()

        (self.shared / "shared-only.txt").write_text(
            "shared-sentinel",
            encoding="utf-8",
        )

        (self.private / "save.txt").write_text(
            "private-before",
            encoding="utf-8",
        )

        self.record = {
            "instance_id": "instance-safe",
            "agent_id": "agent-safe",
            "game_id": "dayz",
            "runtime_id": "dayz.stable",

            # Provider/game content shared between instances.
            "path": str(self.shared),
            "working_directory": str(self.shared),

            # Canonical instance-private state.
            "files_root": str(self.private),
            "instance_state_root": str(self.private),
        }

        self.config = {
            "agent_id": "agent-safe",
        }

        self.old_backup_root = backup_client.BACKUP_ROOT
        self.old_result_root = backup_client.RESULT_ROOT

        backup_client.BACKUP_ROOT = self.root / "backups"
        backup_client.RESULT_ROOT = self.root / "backup-results"

    def tearDown(self):
        backup_client.BACKUP_ROOT = self.old_backup_root
        backup_client.RESULT_ROOT = self.old_result_root
        self.temp.cleanup()

    def command(self):
        return {
            "command_id": "windows-backup-command-safe",
            "instance_id": "instance-safe",
            "action": "create",
            "policy": {
                "mode": "full",
                "consistency": "live",
                "compression": "none",
                "retention_count": 3,
            },
        }

    def test_backup_root_prefers_files_root(self):
        with patch.object(
            backup_client,
            "get_instance",
            return_value=self.record,
        ):
            _, selected = backup_client._owned(
                self.config,
                "instance-safe",
            )

        self.assertEqual(selected, self.private.resolve())
        self.assertNotEqual(selected, self.shared.resolve())

    def test_age_retention_policy_never_count_prunes_at_agent(self):
        command = self.command()
        command["policy"]["keep_single_operational"] = False
        command["policy"]["retention_count"] = 1
        command["policy"]["retention_days"] = 14
        with patch.object(backup_client, "get_instance", return_value=self.record):
            first = backup_client._create(self.config, command)
            second = backup_client._create(self.config, command)
        self.assertTrue(Path(first["artifact_path"]).exists())
        self.assertTrue(Path(second["artifact_path"]).exists())

    def test_age_retention_refuses_backup_when_storage_is_low(self):
        command = self.command()
        command["policy"]["keep_single_operational"] = True
        with patch.object(backup_client, "get_instance", return_value=self.record):
            first = backup_client._create(self.config, command)
            command["policy"]["retention_days"] = 14
            with patch.object(backup_client.shutil, "disk_usage") as disk:
                disk.return_value = type("Disk", (), {"free": 1024 ** 3})()
                with self.assertRaisesRegex(OSError, "capacity preflight failed"):
                    backup_client._create(self.config, command)
        self.assertTrue(Path(first["artifact_path"]).is_file())
        files = list((self.root / "backups" / "instance-safe").glob("*.tar*"))
        self.assertEqual([Path(first["artifact_path"])], files)

    def test_failed_creation_does_not_leave_partial_archive(self):
        command = self.command()
        command["policy"]["keep_single_operational"] = True
        with patch.object(backup_client, "get_instance", return_value=self.record):
            prior = backup_client._create(self.config, command)
            def fail_mid_write(root, paths, destination, compression, manifest):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"incomplete archive")
                raise PermissionError("failed during archive read")
            with patch.object(backup_client, "_create_archive", side_effect=fail_mid_write):
                with self.assertRaises(PermissionError):
                    backup_client._create(self.config, command)
        archived = list((self.root / "backups" / "instance-safe").glob("*.tar*"))
        self.assertEqual([Path(prior["artifact_path"])], archived)

    def test_create_does_not_archive_shared_game_content(self):
        with patch.object(
            backup_client,
            "get_instance",
            return_value=self.record,
        ):
            created = backup_client._create(
                self.config,
                self.command(),
            )

        artifact = Path(created["artifact_path"])
        self.assertTrue(artifact.is_file())

        with tarfile.open(artifact, "r:*") as archive:
            names = {
                name.lstrip("./")
                for name in archive.getnames()
            }

        self.assertIn("save.txt", names)
        self.assertNotIn("shared-only.txt", names)

    def test_restore_replaces_only_private_state(self):
        with patch.object(
            backup_client,
            "get_instance",
            return_value=self.record,
        ):
            created = backup_client._create(
                self.config,
                self.command(),
            )

        (self.private / "save.txt").write_text(
            "private-after",
            encoding="utf-8",
        )

        (self.shared / "shared-only.txt").write_text(
            "shared-still-safe",
            encoding="utf-8",
        )

        with (
            patch.object(
                backup_client,
                "get_instance",
                return_value=self.record,
            ),
            patch.object(
                backup_client,
                "status",
                return_value={"observed_state": "stopped"},
            ),
        ):
            backup_client._restore(
                self.config,
                {
                    "instance_id": "instance-safe",
                    "backup_id": created["backup_id"],
                },
            )

        self.assertEqual(
            (self.private / "save.txt").read_text(
                encoding="utf-8",
            ),
            "private-before",
        )

        self.assertEqual(
            (self.shared / "shared-only.txt").read_text(
                encoding="utf-8",
            ),
            "shared-still-safe",
        )

    def test_unsupported_checkpoint_retention_is_rejected(self):
        with patch.dict(os.environ, {"DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "1"}):
            with self.assertRaisesRegex(PermissionError, "not supported"):
                backup_client._delete(self.config, {"instance_id": "instance-safe", "backup_id": "old",
                    "reason": "game_update_checkpoint_retention"})

    def test_delete_missing_artifact_is_idempotent(self):
        with patch.object(
            backup_client,
            "get_instance",
            return_value=self.record,
        ):
            deleted = backup_client._delete(
                self.config,
                {
                    "instance_id": "instance-safe",
                    "backup_id": "already-gone",
                    "reason": "manual",
                },
            )

        self.assertTrue(deleted["already_absent"])
        self.assertIsNone(deleted["artifact_path"])

    def test_retention_deletes_only_after_verified_successor(self):
        with patch.object(backup_client, "get_instance", return_value=self.record), \
                patch.dict(os.environ, {"DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "1"}):
            prior = backup_client._create(self.config, self.command())
            replacement = backup_client._create(self.config, self.command())
            successor = Path(replacement["artifact_path"])
            old = Path(prior["artifact_path"])
            receipt = {key: replacement[key] for key in ("backup_id", "size_bytes", "sha256")}
            command = {"instance_id": "instance-safe", "backup_id": prior["backup_id"],
                       "reason": "operational_retention", "policy": {"retention_replacement": receipt}}
            for invalid in (
                {**receipt, "backup_id": prior["backup_id"]},
                {**receipt, "backup_id": "missing"},
                {**receipt, "size_bytes": receipt["size_bytes"] + 1},
                {**receipt, "sha256": "0" * 64},
            ):
                with self.subTest(invalid=invalid):
                    with self.assertRaises((PermissionError, FileNotFoundError)):
                        backup_client._delete(self.config, {**command, "policy": {"retention_replacement": invalid}})
                    self.assertTrue(old.exists())
            # A matching checksum alone is insufficient: reject a broken tar.
            data = successor.read_bytes()
            successor.write_bytes(b"not a backup archive")
            invalid = {"backup_id": receipt["backup_id"], "size_bytes": successor.stat().st_size,
                       "sha256": backup_client._digest(successor)}
            with self.assertRaises(tarfile.TarError):
                backup_client._delete(self.config, {**command, "policy": {"retention_replacement": invalid}})
            self.assertTrue(old.exists())
            successor.write_bytes(data)
            result = backup_client._delete(self.config, command)
            self.assertFalse(result["already_absent"])
            self.assertFalse(old.exists())
            self.assertTrue(successor.exists())

    def test_legacy_path_only_record_remains_supported(self):
        legacy = {
            "instance_id": "legacy-instance",
            "agent_id": "agent-safe",
            "path": str(self.private),
        }

        with patch.object(
            backup_client,
            "get_instance",
            return_value=legacy,
        ):
            _, selected = backup_client._owned(
                self.config,
                "legacy-instance",
            )

        self.assertEqual(
            selected,
            self.private.resolve(),
        )


if __name__ == "__main__":
    unittest.main()
