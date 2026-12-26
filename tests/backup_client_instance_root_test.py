#!/usr/bin/env python3
"""Regression tests for instance-private Universal Smart Backup roots."""

from __future__ import annotations

import importlib.util
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _load_backup_client():
    module_path = ROOT / "agents/linux/runtime/backup_client.py"
    # Load the runtime's local accounting dependency in isolated imports.
    if str(module_path.parent) not in sys.path:
        sys.path.insert(0, str(module_path.parent))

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
            "capivara_linux_backup_client_root_test",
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


class BackupClientInstanceRootTest(unittest.TestCase):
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

            # Shared provider/game content.
            "path": str(self.shared),
            "working_directory": str(self.shared),

            # Canonical instance-private state.
            "files_root": str(self.private),
            "instance_state_root": str(self.private),
            "storage_limit_bytes": 128 * 1024 * 1024,
        }

        self.config = {
            "agent_id": "agent-safe",
        }

        self.old_backup_root = backup_client.BACKUP_ROOT
        self.old_result_root = backup_client.RESULT_ROOT
        self.old_state_root = backup_client.STATE_ROOT
        backup_client.STATE_ROOT = self.root / "agent-state"

        backup_client.BACKUP_ROOT = self.root / "backups"
        backup_client.RESULT_ROOT = self.root / "backup-results"

    def tearDown(self):
        backup_client.BACKUP_ROOT = self.old_backup_root
        backup_client.RESULT_ROOT = self.old_result_root
        backup_client.STATE_ROOT = self.old_state_root
        self.temp.cleanup()

    def command(self):
        return {
            "command_id": "backup-command-safe",
            "instance_id": "instance-safe",
            "action": "create",
            "policy": {
                "mode": "full",
                "consistency": "live",
                "compression": "none",
                "retention_count": 3,
            },
        }

    def test_shared_update_persists_legacy_quotas_only_after_full_validation(self):
        from instance_runtime import register_instance

        config = self.config
        affected = ["instance-safe", "instance-other"]
        records = {iid: {"instance_id": iid, "agent_id": config["agent_id"]} for iid in affected}
        quotas = {affected[0]: 32212254720, affected[1]: 42949672960}
        with (patch.object(backup_client, "_owned", side_effect=lambda _, iid: (records[iid], self.private)),
              patch("instance_runtime.register_instance", wraps=register_instance) as persist,
              patch("instance_runtime.INSTANCE_DIR", self.root / "runtime-instances")):
            with self.assertRaisesRegex(OSError, "quota is unavailable for instance-other"):
                backup_client.persist_update_storage_limits(
                    config, affected, {"_storage_limits_bytes": {affected[0]: quotas[affected[0]]}},
                )
            persist.assert_not_called()
            backup_client.persist_update_storage_limits(config, affected, {"_storage_limits_bytes": quotas})
            self.assertEqual({call.args[0]["instance_id"]: call.args[0]["storage_limit_bytes"]
                              for call in persist.call_args_list}, quotas)

    def test_backup_root_prefers_files_root_over_shared_runtime_path(self):
        with patch.object(
            backup_client,
            "get_instance",
            return_value=self.record,
        ):
            record, selected = backup_client._owned(
                self.config,
                "instance-safe",
            )

        self.assertEqual(record["instance_id"], "instance-safe")
        self.assertEqual(selected, self.private.resolve())
        self.assertNotEqual(selected, self.shared.resolve())

    def test_create_archives_private_state_not_shared_game_content(self):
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

    def test_dayz_workshop_addons_alias_is_safe_and_not_double_counted(self):
        workshop = self.private / "content" / "workshop" / "steam-workshop:2289456201"
        addons = workshop / "Addons"
        addons.mkdir(parents=True)
        payload = b"namalsk-test-payload"
        (addons / "namalsk_data.pbo").write_bytes(payload)
        (workshop / "addons").symlink_to("Addons", target_is_directory=True)

        expected_private_bytes = (self.private / "save.txt").stat().st_size + len(payload)
        snapshot = backup_client.quota_snapshot(self.record, backup_client.BACKUP_ROOT)
        self.assertEqual(expected_private_bytes, snapshot["instance_used_bytes"])
        self.assertEqual(0, snapshot["backup_used_bytes"])

        with patch.object(backup_client, "get_instance", return_value=self.record):
            created = backup_client._create(self.config, self.command())

        with tarfile.open(created["artifact_path"], "r:*") as archive:
            members = archive.getmembers()
            names = {item.name.lstrip("./") for item in members}
            self.assertIn(
                "content/workshop/steam-workshop:2289456201/Addons/namalsk_data.pbo",
                names,
            )
            self.assertFalse(any(item.issym() or item.islnk() for item in members))
            self.assertNotIn(
                "content/workshop/steam-workshop:2289456201/addons",
                names,
            )

    def test_restore_reconstructs_only_archived_dayz_compatibility_alias(self):
        workshop = self.private / "content" / "workshop" / "steam-workshop:2289461232"
        payload = workshop / "Addons" / "fixture.pbo"
        payload.parent.mkdir(parents=True)
        payload.write_bytes(b"fixture")
        alias = workshop / "addons"
        alias.symlink_to("Addons")

        with (
            patch.object(backup_client, "get_instance", return_value=self.record),
            patch.object(backup_client, "status", return_value={"observed_state": "stopped"}),
        ):
            created = backup_client._create(self.config, self.command())
            alias.unlink()
            backup_client._restore_direct(self.config, {
                "instance_id": self.record["instance_id"],
                "backup_id": created["backup_id"],
            })

        self.assertEqual(str(alias.readlink()), "Addons")
        self.assertEqual(payload.read_bytes(), b"fixture")
        with self.assertRaises(ValueError):
            backup_client._restore_workshop_aliases(self.private, {
                "dayz_workshop_addons_aliases": ["outside/addons"],
            }, self.record)

    def test_unsafe_workshop_link_still_blocks_backup(self):
        workshop = self.private / "content" / "workshop" / "steam-workshop:2289461232"
        workshop.mkdir(parents=True)
        (workshop / "addons").symlink_to(
            self.shared, target_is_directory=True
        )
        with self.assertRaisesRegex(OSError, "symlink in managed storage tree"):
            backup_client.quota_snapshot(self.record, backup_client.BACKUP_ROOT)
        with patch.object(backup_client, "get_instance", return_value=self.record):
            with self.assertRaisesRegex(OSError, "symlink in managed storage tree"):
                backup_client._create(self.config, self.command())

    def test_single_operational_defers_pruning_until_controller_ack(self):
        command = self.command()
        command["policy"]["keep_single_operational"] = True
        command["policy"]["retention_count"] = 1
        with patch.object(backup_client, "get_instance", return_value=self.record):
            first = backup_client._create(self.config, command)
            second = backup_client._create(self.config, command)
        self.assertTrue(Path(first["artifact_path"]).is_file())
        self.assertTrue(Path(second["artifact_path"]).is_file())
        self.assertNotEqual(first["backup_id"], second["backup_id"])

    def test_age_retention_policy_never_count_prunes_at_agent(self):
        command = self.command()
        command["policy"]["keep_single_operational"] = False
        command["policy"]["retention_count"] = 1
        command["policy"]["retention_days"] = 14
        with (
            patch.object(backup_client, "get_instance", return_value=self.record),
            patch.object(backup_client.shutil, "disk_usage", return_value=type("Disk", (), {"free": 64 * 1024**3})()),
        ):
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

    def test_failed_replacement_keeps_previous_archive(self):
        command = self.command()
        command["policy"]["keep_single_operational"] = True
        with patch.object(backup_client, "get_instance", return_value=self.record):
            first = backup_client._create(self.config, command)
            with patch.object(backup_client, "_create_archive", side_effect=PermissionError("read denied")):
                with self.assertRaises(PermissionError):
                    backup_client._create(self.config, command)
        self.assertTrue(Path(first["artifact_path"]).is_file())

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

    def test_restore_replaces_private_state_without_touching_shared_content(self):
        with patch.object(
            backup_client,
            "get_instance",
            return_value=self.record,
        ):
            created = backup_client._create(
                self.config,
                self.command(),
            )

        backup_id = created["backup_id"]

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
            restored = backup_client._restore(
                self.config,
                {
                    "instance_id": "instance-safe",
                    "backup_id": backup_id,
                },
            )

        self.assertEqual(
            restored["backup_id"],
            backup_id,
        )
        self.assertEqual(
            (self.private / "save.txt").read_text(
                encoding="utf-8"
            ),
            "private-before",
        )
        self.assertEqual(
            (self.shared / "shared-only.txt").read_text(
                encoding="utf-8"
            ),
            "shared-still-safe",
        )


    def _checkpoint_command(self, *, partial=False):
        paths = self.private
        dest = backup_client.BACKUP_ROOT / "instance-safe"
        dest.mkdir(parents=True, exist_ok=True)
        old, new = dest / "checkpoint.tar", dest / "new.tar"
        for name, archive, selected in (
            ("checkpoint", old, [paths]),
            ("new", new, [paths / "save.txt"] if partial else [paths]),
        ):
            backup_client._create_archive(paths, selected, archive, "none", backup_client._manifest(self.record, name))
        return old, new, {
            "command_id": "expire-checkpoint", "instance_id": "instance-safe",
            "backup_id": "checkpoint", "action": "delete", "reason": "game_update_checkpoint_retention",
            "policy": {"retention_checkpoint": {"backup_id": "checkpoint", "size_bytes": old.stat().st_size,
                "sha256": backup_client._digest(old), "transaction_id": "tx", "source_job_id": "job"},
                "retention_replacement": {"backup_id": "new", "size_bytes": new.stat().st_size,
                                          "sha256": backup_client._digest(new)}}}

    def test_checkpoint_retention_deletes_only_with_verified_full_successor(self):
        old, new, command = self._checkpoint_command()
        with (patch.object(backup_client, "get_instance", return_value=self.record),
              patch.dict(backup_client.os.environ, {"DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "1"})):
            result = backup_client._delete(self.config, command)
            self.assertFalse(result["already_absent"])
            self.assertEqual("tx", result["retention_checkpoint"]["transaction_id"])
            self.assertEqual("new", result["retention_replacement"]["backup_id"])
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())
            self.assertTrue(backup_client._delete(self.config, command)["already_absent"])

    def test_checkpoint_retention_preserves_partial_successor(self):
        old, new, command = self._checkpoint_command(partial=True)
        with (patch.object(backup_client, "get_instance", return_value=self.record),
              patch.dict(backup_client.os.environ, {"DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "1"})):
            with self.assertRaisesRegex(PermissionError, "full instance archive"):
                backup_client._delete(self.config, command)
        self.assertTrue(old.exists())
        self.assertTrue(new.exists())

    def test_checkpoint_retention_preserves_wrong_instance_manifest(self):
        old, new, command = self._checkpoint_command()
        foreign = {**self.record, "instance_id": "different-instance"}
        new.unlink()
        backup_client._create_archive(self.private, [self.private], new, "none", backup_client._manifest(foreign, "new"))
        command["policy"]["retention_replacement"]["size_bytes"] = new.stat().st_size
        command["policy"]["retention_replacement"]["sha256"] = backup_client._digest(new)
        with (patch.object(backup_client, "get_instance", return_value=self.record),
              patch.dict(backup_client.os.environ, {"DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "1"})):
            with self.assertRaisesRegex(PermissionError, "identity mismatch"):
                backup_client._delete(self.config, command)
        self.assertTrue(old.exists())
        self.assertTrue(new.exists())

    def test_checkpoint_retention_preserves_on_missing_proof_or_bad_digest(self):
        old, new, command = self._checkpoint_command()
        with (patch.object(backup_client, "get_instance", return_value=self.record),
              patch.dict(backup_client.os.environ, {"DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "1"})):
            with self.assertRaisesRegex(PermissionError, "proof missing"):
                backup_client._delete(self.config, {**command, "policy": {}})
            for field in ("retention_checkpoint", "retention_replacement"):
                with self.subTest(field=field):
                    original = command["policy"][field]["sha256"]
                    command["policy"][field]["sha256"] = "f"*64
                    with self.assertRaisesRegex(PermissionError, "integrity mismatch"):
                        backup_client._delete(self.config, command)
                    command["policy"][field]["sha256"] = original
                    self.assertTrue(old.exists())
                    self.assertTrue(new.exists())
        with (patch.object(backup_client, "get_instance", return_value=self.record),
              patch.dict(backup_client.os.environ, {"DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "0"})):
            with self.assertRaisesRegex(ValueError, "automatic backup deletion is disabled"):
                backup_client._delete(self.config, command)
        self.assertTrue(old.exists())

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

    def test_ambiguous_artifacts_fail_closed(self):
        instance_dir = backup_client.BACKUP_ROOT / "instance-safe"
        instance_dir.mkdir(parents=True)
        (instance_dir / "duplicate.tar").write_bytes(b"one")
        (instance_dir / "duplicate.tar.gz").write_bytes(b"two")

        with patch.object(
            backup_client,
            "get_instance",
            return_value=self.record,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "multiple backup artifacts found",
            ):
                backup_client._delete(
                    self.config,
                    {
                        "instance_id": "instance-safe",
                        "backup_id": "duplicate",
                        "reason": "manual",
                    },
                )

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


    def test_archive_destination_symlink_cannot_be_overwritten(self):
        outside = self.root / "outside.txt"
        outside.write_text("untouched", encoding="utf-8")
        link = self.root / "backup.tar.gz"
        link.symlink_to(outside)
        with self.assertRaises((FileExistsError, OSError)):
            backup_client._create_archive(
                self.private, [self.private], link, "gzip",
                {"kind": "CapivaraInstanceBackup"},
            )
        self.assertEqual(outside.read_text(encoding="utf-8"), "untouched")

    def test_privileged_create_dispatch_checks_result_identity(self):
        import json
        import hashlib
        command = self.command()
        command["command_id"] = "backup-command-safe"
        template = "capivara-agent-backup-create@{command_id}.service"

        def fake_systemctl(args, **kwargs):
            self.assertEqual(
                args, ["systemctl", "start",
                       "capivara-agent-backup-create@backup-command-safe.service",
                       "--no-pager"],
            )
            request = backup_client.STATE_ROOT / "privileged-backup-create" / (
                command["command_id"] + ".request.json"
            )
            payload = json.loads(request.read_text())
            self.assertEqual(payload["instance_id"], "instance-safe")
            self.assertEqual(payload["action"], "create")
            artifact = backup_client.BACKUP_ROOT / "instance-safe/new-backup.tar.gz"
            content = b"archive bytes from the service"
            artifact.write_bytes(content)
            result = request.with_name(command["command_id"] + ".result.json")
            result.write_text(json.dumps({
                "status": "completed", "action": "create",
                "command_id": command["command_id"],
                "instance_id": "instance-safe", "agent_id": "agent-safe",
                "operation": {
                    "backup_id": "new-backup",
                    "artifact_path": str(artifact),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "size_bytes": len(content),
                },
            }))
            return types.SimpleNamespace(returncode=0, stderr="", stdout="")

        with patch.object(backup_client, "get_instance", return_value=self.record), \
             patch.object(backup_client.subprocess, "run", side_effect=fake_systemctl):
            result = backup_client._create_via_privileged_helper(
                self.config, command, template,
            )
        self.assertEqual(result["backup_id"], "new-backup")
        self.assertTrue((self.root / "backups" / "instance-safe").is_dir())

    def test_privileged_create_replays_existing_verified_result(self):
        import json

        command = self.command()
        template = "capivara-agent-backup-create@{command_id}.service"
        with patch.object(backup_client, "get_instance", return_value=self.record), \
             patch.object(backup_client.subprocess, "run") as run:
            operation = backup_client._create(self.config, command)
            request_dir = backup_client.STATE_ROOT / "privileged-backup-create"
            request_dir.mkdir()
            receipt = request_dir / f"{command['command_id']}.result.json"
            receipt.write_text(json.dumps({
                "status": "completed", "action": "create",
                "command_id": command["command_id"], "instance_id": command["instance_id"],
                "agent_id": self.config["agent_id"], "operation": operation,
            }))
            self.assertEqual(
                backup_client._create_via_privileged_helper(self.config, command, template),
                operation,
            )
            Path(operation["artifact_path"]).unlink()
            with self.assertRaisesRegex(FileNotFoundError, "artifact not found"):
                backup_client._create_via_privileged_helper(self.config, command, template)
            run.assert_not_called()

    def test_privileged_create_rejects_arbitrary_systemd_unit(self):
        with patch.object(backup_client, "get_instance", return_value=self.record), \
             patch.object(backup_client.subprocess, "run") as run:
            with self.assertRaisesRegex(PermissionError, "unapproved"):
                backup_client._create_via_privileged_helper(
                    self.config, self.command(), "other-root@{command_id}.service",
                )
            run.assert_not_called()


    def test_game_update_backup_rejects_live_and_partial_requests(self):
        for policy in ({"mode": "full", "consistency": "live"},
                       {"mode": "custom", "consistency": "stopped"},
                       {"mode": "full", "consistency": "stopped", "exclude_paths": ["save.txt"]}):
            command = {**self.command(), "policy": policy}
            with patch.object(backup_client, "_update_backup_template") as select, \
                 patch.object(backup_client, "_create") as create:
                with self.assertRaisesRegex(ValueError, "stopped consistency and full selection"):
                    backup_client.create_update_backup(self.config, command)
                select.assert_not_called()
                create.assert_not_called()

    def test_game_update_direct_backup_never_stops_or_starts_a_game(self):
        ownership=patch.object(backup_client,"get_instance",return_value=self.record)
        ownership.start();self.addCleanup(ownership.stop)
        command = self.command()
        command["policy"]["consistency"] = "stopped"
        with patch.object(backup_client, "_update_backup_template", return_value=None), \
             patch.object(backup_client, "status", return_value={"observed_state": "running"}), \
             patch.object(backup_client, "_create") as create, \
             patch.object(backup_client, "lifecycle") as lifecycle:
            with self.assertRaisesRegex(RuntimeError, "already stopped"):
                backup_client.create_update_backup(self.config, command)
            create.assert_not_called()
            lifecycle.assert_not_called()

    def test_game_update_direct_backup_rejects_deactivating_systemd(self):
        ownership=patch.object(backup_client,"get_instance",return_value=self.record)
        ownership.start();self.addCleanup(ownership.stop)
        command = self.command()
        command["policy"]["consistency"] = "stopped"
        observed = {"observed_state": "stopped", "adapter": "systemd",
                    "adapter_state": {"available": True, "load_state": "loaded",
                                      "active_state": "deactivating", "sub_state": "stop-sigterm"}}
        with patch.object(backup_client, "_update_backup_template", return_value=None), \
             patch.object(backup_client, "status", return_value=observed), \
             patch.object(backup_client, "_create") as create:
            with self.assertRaisesRegex(RuntimeError, "inactive systemd"):
                backup_client.create_update_backup(self.config, command)
            create.assert_not_called()

    def test_game_update_direct_backup_passes_stopped_guard(self):
        ownership=patch.object(backup_client,"get_instance",return_value=self.record)
        ownership.start();self.addCleanup(ownership.stop)
        command = self.command()
        command["policy"]["consistency"] = "stopped"
        def create(config, request, *, stopped_check):
            stopped_check()
            raise RuntimeError("fixture stopped guard reached")
        with patch.object(backup_client, "_update_backup_template", return_value=None), \
             patch.object(backup_client, "status", return_value={"observed_state": "stopped"}), \
             patch.object(backup_client, "_create", side_effect=create) as mocked, \
             patch.object(backup_client, "lifecycle") as lifecycle:
            with self.assertRaisesRegex(RuntimeError, "fixture stopped guard reached"):
                backup_client.create_update_backup(self.config, command)
            mocked.assert_called_once()
            lifecycle.assert_not_called()

    def test_custom_pool_preserves_unprivileged_backup_behavior(self):
        import os
        command = self.command()
        with patch.object(backup_client, "get_instance", return_value=self.record), \
             patch.dict(os.environ, {
                 "CAPIVARA_BACKUP_CREATE_UNIT_TEMPLATE":
                     "capivara-agent-backup-create@{command_id}.service"
             }), patch.object(backup_client, "_create_via_privileged_helper") as privileged:
            reports = backup_client.apply_backup_commands(self.config, [command])
        self.assertEqual(reports[0]["status"], "completed", reports)
        self.assertTrue(Path(reports[0]["artifact_path"]).is_file())
        privileged.assert_not_called()


    def test_backup_state_rotates_across_large_result_history(self):
        """Every local receipt reaches the Controller across repeated polls."""
        import json

        result_root = backup_client.RESULT_ROOT
        result_root.mkdir(parents=True, exist_ok=True)
        expected = set()

        for index in range(1205):
            command_id = f"receipt-{index:04d}"
            expected.add(command_id)
            (result_root / f"{command_id}.json").write_text(
                json.dumps({
                    "command_id": command_id,
                    "instance_id": "instance-safe",
                    "action": "create",
                    "status": "failed",
                }),
                encoding="utf-8",
            )

        # A malformed receipt must not block any other pending report.
        (result_root / "receipt-corrupt.json").write_text(
            "{not-json", encoding="utf-8"
        )

        previous_cursor = backup_client._BACKUP_STATE_CURSOR
        try:
            backup_client._BACKUP_STATE_CURSOR = 0
            reported = set()
            for _ in range(3):
                page = backup_client.backup_state()
                ids = [item["command_id"] for item in page]
                self.assertLessEqual(len(page), 500)
                self.assertEqual(len(ids), len(set(ids)))
                reported.update(ids)

            self.assertEqual(reported, expected)

            # Dynamic arrivals also become visible, not just the initial set.
            new_id = "receipt-new"
            (result_root / f"{new_id}.json").write_text(
                json.dumps({"command_id": new_id, "status": "completed"}),
                encoding="utf-8",
            )
            later = {
                item["command_id"]
                for _ in range(3)
                for item in backup_client.backup_state()
            }
            self.assertIn(new_id, later)
        finally:
            backup_client._BACKUP_STATE_CURSOR = previous_cursor


if __name__ == "__main__":
    unittest.main()
