#!/usr/bin/env python3
import subprocess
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


if __name__ == "__main__":
    unittest.main()
