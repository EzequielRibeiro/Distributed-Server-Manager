#!/usr/bin/env python3
import subprocess
import importlib.util
import json
import os
from unittest import mock
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
UPDATE = (ROOT / "update.sh").read_text(encoding="utf-8")
INSTALLER = (
    ROOT / "installer" / "install_hybrid_runtime_substrate.sh"
).read_text(encoding="utf-8")


class UpdateHybridRuntimeSubstrateTest(unittest.TestCase):

    def test_updater_has_hybrid_substrate_reconcile(self):
        self.assertIn(
            "reconcile_hybrid_runtime_substrate()",
            UPDATE,
        )
        self.assertIn(
            'installer/install_hybrid_runtime_substrate.sh',
            UPDATE,
        )
        self.assertIn(
            'runtime/hybrid-agent-state/agent.json',
            UPDATE,
        )
        self.assertIn(
            'DSM_ROOT="${INSTALL_DIR}" timeout --kill-after=2s 90s bash "${INSTALLER}"',
            UPDATE,
        )

    def test_native_command_substrate_is_installed(self):
        self.assertIn(
            "dsm-hybrid-agent-native-command@.service",
            INSTALLER,
        )
        self.assertIn(
            "CAPIVARA_NATIVE_COMMAND_UNIT_TEMPLATE",
            INSTALLER,
        )
        self.assertIn(
            "privileged-native-command",
            INSTALLER,
        )
        self.assertIn(
            "dsm-hybrid-agent-native-command@",
            INSTALLER,
        )

    def test_reconcile_runs_after_systemd_and_before_restart(self):
        main_start = UPDATE.index("main() {")
        main = UPDATE[main_start:]

        update_systemd = main.index(
            "    update_systemd"
        )
        reconcile = main.index(
            "    reconcile_hybrid_runtime_substrate"
        )
        restart = main.index(
            "    restart_services"
        )

        self.assertLess(
            update_systemd,
            reconcile,
        )
        self.assertLess(
            reconcile,
            restart,
        )

    def test_non_hybrid_installations_are_skipped(self):
        start = UPDATE.index(
            "reconcile_hybrid_runtime_substrate()"
        )
        end = UPDATE.index(
            "# =============================================================\n"
            "# Reiniciar serviços DSM",
            start,
        )
        function = UPDATE[start:end]

        self.assertIn(
            'if ! has_hybrid_runtime',
            function,
        )
        self.assertIn(
            "return 0",
            function,
        )

    def test_hybrid_marker_covers_first_heartbeat_and_legacy_installs(self):
        function = UPDATE[UPDATE.index("has_hybrid_runtime() {"):
                          UPDATE.index("reconcile_hybrid_runtime_substrate() {")]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "config/agent.conf"
            config.parent.mkdir()
            for role, expected in (("controller", 1), ('"hybrid"', 0)):
                config.write_text(f"DSM_NODE_ROLE={role}\n", encoding="utf-8")
                check = subprocess.run(
                    ["bash", "-c", function + 'INSTALL_DIR="$1"; has_hybrid_runtime', "_", temp],
                    check=False,
                )
                self.assertEqual(check.returncode, expected)
            config.unlink()
            legacy = root / "runtime/hybrid-agent-state/agent.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("{}", encoding="utf-8")
            subprocess.run(
                ["bash", "-c", function + 'INSTALL_DIR="$1"; has_hybrid_runtime', "_", temp],
                check=True,
            )

    def test_rollback_reconciles_restored_hybrid_substrate(self):
        start = UPDATE.index("rollback() {")
        rollback = UPDATE[start:]

        self.assertIn(
            'RESTORED_HYBRID_INSTALLER="${INSTALL_DIR}/installer/install_hybrid_runtime_substrate.sh"',
            rollback,
        )
        self.assertIn(
            'if has_hybrid_runtime',
            rollback,
        )
        self.assertIn(
            'DSM_ROOT="${INSTALL_DIR}" timeout --kill-after=2s 90s bash "${RESTORED_HYBRID_INSTALLER}"',
            rollback,
        )

        reconcile = rollback.index(
            'DSM_ROOT="${INSTALL_DIR}" timeout --kill-after=2s 90s bash "${RESTORED_HYBRID_INSTALLER}"'
        )
        daemon_reload = rollback.index(
            "systemctl daemon-reload",
            reconcile,
        )

        self.assertLess(
            reconcile,
            daemon_reload,
        )


    def test_helper_rotation_order_and_fail_closed_preflight(self):
        main = UPDATE[UPDATE.index("main() {"):UPDATE.index("\nupdate_failed() {")]
        self.assertLess(main.index("if ! hybrid_private_update_preflight"),
                        main.index("    UPDATE_TRANSACTION_STARTED=1"))
        self.assertLess(main.index("    stop_services"), main.index("    activate_hybrid_private_update"))
        self.assertLess(main.index("    activate_hybrid_private_update"),
                        main.index("    reconcile_hybrid_runtime_substrate"))
        self.assertLess(main.index("    reconcile_hybrid_runtime_substrate"),
                        main.index("    restart_services"))
        self.assertLess(main.index("    check_services"), main.index("finish-update"))
        apply = UPDATE[UPDATE.index("apply_update() {"):UPDATE.index("update_version_file() {")]
        self.assertLess(apply.index("hybrid_backup_idle"), apply.index("UPDATE_FILES_STARTED=1"))
        self.assertLess(apply.index("UPDATE_FILES_STARTED=1"), apply.index("revoke_hybrid_backup_starts"))
        self.assertLess(apply.index("revoke_hybrid_backup_starts"), apply.index("park_preserved_data"))
        rollback = UPDATE[UPDATE.index("\nrollback() {"):]
        self.assertLess(rollback.index("rollback-update"),
                        rollback.index("# Reconcile privileged Hybrid substrate"))
        self.assertLess(rollback.index("validate_hybrid_backup_integration"),
                        rollback.index("restart_services ||"))

    def test_existing_helper_rejects_unreviewed_target_and_no_backup(self):
        function = UPDATE[UPDATE.index("hybrid_private_update_preflight() {"):
                          UPDATE.index("revoke_hybrid_backup_starts() {")]
        function = function.replace("/usr/local/libexec/capivara-dsm-hybrid-private", "/nonexistent/fixture-private")
        # No host files or commands are touched. Partial integration is
        # rejected before invoking the independently authenticated provisioner.
        harness = function + """
has_hybrid_runtime() { return 0; }
hybrid_backup_integration_count() { printf '%s\n' "$COUNT"; }
SYSTEMD_ENABLED=1
NEW_SRC=/tmp/unreviewed
SCRIPT_DIR="$NEW_SRC"
hybrid_private_update_preflight
"""
        for count, no_backup, expected in (("3", "0", "authenticated reviewed"),
                                            ("3", "1", "rollback backup"),
                                            ("1", "0", "Incomplete Hybrid")):
            with self.subTest(count=count, no_backup=no_backup):
                result = subprocess.run(["bash", "-c", harness], text=True,
                                        capture_output=True,
                                        env={**os.environ, "COUNT": count, "NO_BACKUP": no_backup})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)


class HybridPrivateSnapshotRotationTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            "hybrid_private_snapshot", ROOT / "installer/hybrid_private_snapshot.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.require_quiescence = self.module.require_quiescence
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.snapshot = self.root / "private"
        self.old = self.root / "old"
        self.new = self.root / "new"
        self.payload(self.old, "2.0.133-rc.32")
        self.payload(self.new, "2.0.133-rc.34")
        self.proof = {"artifact_origin_verified": True, "target_tree_bound_to_signed_tar": True}
        # Root custody/publisher authentication have independent tests.
        # This fixture tests the actual snapshot filesystem rotation/rollback
        # with those admissions mocked and no real systemd calls.
        for patcher in (
            mock.patch.object(self.module, "SNAPSHOT", self.snapshot),
            mock.patch.object(self.module, "trusted"),
            mock.patch.object(self.module, "reviewed_payload", return_value=(self.new, self.proof)),
            mock.patch.object(self.module, "require_quiescence"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        stage = self.module.stage_snapshot(self.old, self.proof)
        stage.rename(self.snapshot)

    def payload(self, path, version):
        (path / "agents").mkdir(parents=True)
        (path / "agents/helper.py").write_text(version)
        (path / "installer").mkdir()
        (path / "installer/hybrid_private_snapshot.py").write_text("signed fixture")
        (path / "systemd").mkdir()
        (path / self.module.UNIT).write_text("signed unit")
        (path / "version").write_text(version + "\n")
        (path / "release-manifest.json").write_text(json.dumps({"version": version}))

    def test_rotate_and_rollback_retains_both_versions(self):
        old_inode = self.snapshot.stat().st_ino
        self.module.preflight_update(self.new)
        self.assertEqual(self.snapshot.stat().st_ino, old_inode)
        self.module.activate_update(self.new, self.new)
        self.module.check(self.new, self.snapshot)
        self.assertEqual(self.module.previous_path().stat().st_ino, old_inode)
        self.module.rollback_update()
        self.module.check(self.old, self.snapshot)
        self.assertEqual(self.snapshot.stat().st_ino, old_inode)
        self.assertFalse(self.module.previous_path().exists())
        self.assertEqual(len(list(self.root.glob(".hybrid-private-failed-*/snapshot"))), 1)

    def test_commit_preserves_prior_admitted_snapshot(self):
        self.module.activate_update(self.new, self.new)
        self.module.finish_update(self.new)
        self.module.check(self.new, self.snapshot)
        [retired] = self.root.glob(".hybrid-private-retired-*/snapshot")
        self.module.check(self.old, retired)
        self.assertFalse(self.module.previous_path().exists())

    def test_wrong_installed_identity_does_not_replace_current(self):
        with self.assertRaises(PermissionError):
            self.module.activate_update(self.new, self.old)
        self.module.check(self.old, self.snapshot)
        self.assertFalse(self.module.previous_path().exists())

    def test_failed_review_or_quiescence_leaves_old_snapshot(self):
        self.module.reviewed_payload.side_effect = PermissionError("signature")
        with self.assertRaises(PermissionError):
            self.module.activate_update(self.new, self.new)
        self.module.reviewed_payload.side_effect = None
        self.module.require_quiescence.side_effect = PermissionError("helper active")
        with self.assertRaises(PermissionError):
            self.module.activate_update(self.new, self.new)
        self.module.check(self.old, self.snapshot)
        self.assertFalse(self.module.previous_path().exists())

    def test_recovery_after_interrupted_rename(self):
        self.snapshot.rename(self.module.previous_path())
        with self.assertRaises(PermissionError):
            self.module.preflight_update(self.new)
        self.module.rollback_update()
        self.module.check(self.old, self.snapshot)

    def test_tampered_existing_snapshot_blocks_rotation(self):
        (self.snapshot / "agents/helper.py").write_text("tampered")
        with self.assertRaises(PermissionError):
            self.module.preflight_update(self.new)
        self.assertFalse(self.module.previous_path().exists())

    def test_quiescence_rejects_active_and_queued_backup_but_accepts_failed_history(self):
        failed_row = "dsm-hybrid-agent-backup-create@old.service not-found failed failed description"
        active_row = "dsm-hybrid-agent-backup-create@job.service loaded activating start description"
        with mock.patch.object(self.module.subprocess, "check_output",
                               side_effect=["inactive", "inactive", failed_row, ""]):
            self.require_quiescence()
        for responses in (["inactive", "inactive", active_row],
                          ["inactive", "inactive", failed_row, "42 dsm-hybrid-agent-backup-create@job.service start waiting"],
                          ["active"]):
            with self.subTest(responses=responses), mock.patch.object(
                self.module.subprocess, "check_output", side_effect=responses,
            ), self.assertRaises(PermissionError):
                self.require_quiescence()

    def test_stale_prior_snapshot_can_be_repaired_and_restored(self):
        # RC.33 installation can already be degraded while the admitted
        # private helper is RC.32. Admission checks the old snapshot's own
        # inventory, not a false assertion that it matches the new release.
        with self.assertRaises(PermissionError):
            self.module.check(self.new, self.snapshot)
        self.module.activate_update(self.new, self.new)
        self.module.check(self.new, self.snapshot)
        self.module.rollback_update()
        self.module.check(self.old, self.snapshot)


if __name__ == "__main__":
    unittest.main()
