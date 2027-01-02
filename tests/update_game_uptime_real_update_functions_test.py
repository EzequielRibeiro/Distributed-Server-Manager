"""Real update.sh file apply/rollback functions on tiny disposable trees only.

No update.sh main(), systemctl/game commands, or installed DSM root is touched.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/update_928_real_functions_rehearsal.sh"
UPDATE = ROOT / "update.sh"


def create_tiny_release_fixture(workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "fixture-owner").write_text("DSM928_DISPOSABLE_FIXTURE_V1\n")
    installed = workspace / "installed"
    new = workspace / "new-payload"
    for root, ver in ((installed, "2.0.998-fixture"), (new, "2.0.999-fixture")):
        (root / "core").mkdir(parents=True)
        (root / "bin").mkdir()
        (root / "dashboard/web").mkdir(parents=True)
        (root / "version").write_text(ver)
        (root / "core/bootstrap.sh").write_text("#!/bin/sh\n")
        (root / "bin/cap").write_text("#!/bin/sh\n")
        (root / "dashboard/web/presentation.js").write_text("from-"+ver)
    (installed / "config").mkdir()
    (installed / "config/dsm.conf").write_text("DSM_VERSION=2.0.998-fixture\n")
    (installed / "runtime/hybrid-instance-storage/minecraft005/world").mkdir(parents=True)
    (installed / "runtime/hybrid-instance-storage/minecraft005/world/level.dat").write_bytes(b"saved-world-private-test")
    (installed / "runtime/hybrid-agent-state/backup-index").mkdir(parents=True)
    (installed / "runtime/hybrid-agent-state/backup-index/keep.txt").write_text("protected")
    (installed / "runtime/artifact-transfers/job-001").mkdir(parents=True)
    (installed / "runtime/artifact-transfers/job-001/upload.part").write_bytes(b"in-flight-upload-private-test")
    (installed / "instances").mkdir()
    (installed / "instances/clients.json").write_text("durable")
    (installed / "game-data").mkdir()
    (installed / "game-data/cache-marker").write_text("user-owned")
    (installed / "data").mkdir()
    (installed / "data/database.txt").write_text("db durable")


def run_real_update_fns(workspace: Path, mode: str) -> subprocess.CompletedProcess:
    if mode not in {"prepare", "apply", "rollback"}:
        raise ValueError("invalid disposable updater fixture mode")
    return subprocess.run(
        ("bash", str(FIXTURE), str(workspace), str(UPDATE), mode),
        text=True, capture_output=True, check=False, timeout=30,
    )


class RealUpdateFunctionsFixtureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="dsm928-real-updater-")
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        create_tiny_release_fixture(self.workspace)
        self.original = self.workspace / "installed"
        self.world = self.original / "runtime/hybrid-instance-storage/minecraft005/world/level.dat"

    def command(self, mode):
        run = run_real_update_fns(self.workspace, mode)
        self.assertEqual(run.returncode, 0, (mode, run.stdout[-650:], run.stderr[-950:]))
        return run

    def test_actual_update_functions_retain_world_and_restore_old_product(self):
        self.command("prepare")
        files = list((self.workspace/"backups").glob("*.tar.gz"))
        self.assertEqual(len(files), 1)
        self.command("apply")
        self.assertEqual((self.original / "version").read_text(), "2.0.999-fixture")
        self.assertEqual((self.original / "dashboard/web/presentation.js").read_text(),
                         "from-2.0.999-fixture")
        self.assertEqual(self.world.read_bytes(), b"saved-world-private-test")
        self.assertEqual((self.original/"data/database.txt").read_text(), "db durable")
        self.assertEqual((self.original/"runtime/hybrid-agent-state/backup-index/keep.txt").read_text(), "protected")
        self.assertEqual((self.original/"runtime/artifact-transfers/job-001/upload.part").read_bytes(), b"in-flight-upload-private-test")
        self.command("rollback")
        self.assertEqual((self.original/"version").read_text(), "2.0.998-fixture")
        self.assertEqual((self.original/"dashboard/web/presentation.js").read_text(),
                         "from-2.0.998-fixture")
        self.assertEqual(self.world.read_bytes(), b"saved-world-private-test")
        self.assertEqual((self.original/"data/database.txt").read_text(), "db durable")
        self.assertEqual((self.original/"runtime/hybrid-agent-state/backup-index/keep.txt").read_text(), "protected")
        self.assertFalse((self.workspace/"installed.update-preserved").exists())

        # The no-drain file owner must not move the installation directory
        # or any game/runtime tree, even during compensation.
        import importlib.util
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("dsm928_product_file_transaction_test",
            str(ROOT / "update-manager/game-uptime-file-transaction.py"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        protected = [self.original, self.world, self.original/"data/database.txt",
                     self.original/"runtime/hybrid-instance-storage",
                     self.original/"config/dsm.conf"]
        inodes = {p: p.stat().st_ino for p in protected}
        tx = module.FileTransaction(self.workspace, self.original,
            self.workspace/"new-payload", transaction_id="a"*32,
            release_sha256="b"*64, checkpoint=lambda: None)
        with self.assertRaises(module.FileTransactionBlocked):
            tx.prepare(["version", "core/bootstrap.sh"])
        self.assertFalse(tx.journal.exists())
        tx.prepare(["version", "dashboard/web/presentation.js"])
        self.assertEqual(tx.apply()["status"], "files_applied")
        self.assertEqual((self.original/"version").read_text(), "2.0.999-fixture")
        self.assertEqual(tx.apply()["status"], "files_applied")
        # Recreate the driver after apply; rollback uses only durable bytes.
        recovered = module.FileTransaction(self.workspace, self.original,
            self.workspace/"new-payload", transaction_id="a"*32,
            release_sha256="b"*64, checkpoint=lambda: None)
        self.assertEqual(recovered.rollback()["status"], "files_restored")
        self.assertEqual(recovered.rollback()["status"], "files_restored")
        self.assertEqual((self.original/"version").read_text(), "2.0.998-fixture")
        self.assertEqual({p: p.stat().st_ino for p in protected}, inodes)
        self.assertEqual(self.world.read_bytes(), b"saved-world-private-test")

    def test_expired_rollback_only_engine_resumes_after_checkpoint_failure(self):
        import importlib.util
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("dsm928_expired_rollback_engine_test",
            str(ROOT / "update-manager/game-uptime-file-transaction.py"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        paths = ["version", "dashboard/web/presentation.js"]
        def make(checkpoint):
            return module.FileTransaction(self.workspace, self.original,
                self.workspace/"new-payload", transaction_id="a"*32,
                release_sha256="b"*64, checkpoint=checkpoint)
        initial = make(lambda: None)
        initial.prepare(paths)
        initial.apply()
        digest = initial.journal_digest()
        def lose_fence():
            if (self.original/"version").read_text() == "2.0.998-fixture":
                raise RuntimeError("fixture remote fence lost")
        interrupted = make(lose_fence)
        # Exercise rollback-only transition checks on disposable files.
        # The production constructor's root-only admission is not simulated.
        interrupted._expired_rollback_journal = digest
        interrupted._expired_rollback_order = tuple(paths)
        with self.assertRaisesRegex(module.FileTransactionBlocked, "rollback_only"):
            interrupted.apply()
        with self.assertRaisesRegex(module.FileTransactionBlocked, "rollback_only"):
            interrupted.prepare(paths)
        with self.assertRaisesRegex(RuntimeError, "fixture remote fence lost"):
            interrupted.rollback()
        self.assertEqual((self.original/"version").read_text(), "2.0.998-fixture")
        self.assertEqual((self.original/paths[1]).read_text(), "from-2.0.999-fixture")
        resumed = make(lambda: None)
        resumed._expired_rollback_journal = digest
        resumed._expired_rollback_order = tuple(paths)
        with self.assertRaisesRegex(module.FileTransactionBlocked, "reviewed_order_changed"):
            resumed.rollback()
        resumed._expired_rollback_order = (paths[1],)
        resumed.rollback()
        resumed.verify_terminal("recovered_rollback")
        self.assertEqual((self.original/paths[1]).read_text(), "from-2.0.998-fixture")
        self.assertEqual(self.world.read_bytes(), b"saved-world-private-test")
        self.assertEqual(initial.journal_digest(), digest)

    def test_actual_rollback_reports_reload_and_partial_restart_failures(self):
        scenarios = {
            "rollback_reload_failure": ("CRITICAL: rollback systemd reload failed", None),
            "rollback_services_failure": ("services=43, games=0", "services\ngames\n"),
            "rollback_games_failure": ("services=0, games=44", "services\ngames\n"),
            "rollback_both_failure": ("services=43, games=44", "services\ngames\n"),
        }
        for mode, (diagnostic, attempted) in scenarios.items():
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix="dsm928-rollback-gate-") as temp:
                root = Path(temp)
                create_tiny_release_fixture(root)
                for step in ("prepare", "apply"):
                    outcome = run_real_update_fns(root, step)
                    self.assertEqual(outcome.returncode, 0, outcome.stderr[-850:])
                result = subprocess.run(
                    ("bash", str(FIXTURE), str(root), str(UPDATE), mode),
                    text=True, capture_output=True, check=False, timeout=30,
                )
                self.assertEqual(result.returncode, 77, (result.stdout[-850:], result.stderr[-850:]))
                self.assertIn(diagnostic, result.stderr)
                self.assertEqual((root/"installed/version").read_text(), "2.0.998-fixture")
                self.assertEqual((root/"installed/runtime/hybrid-instance-storage/minecraft005/world/level.dat").read_bytes(), b"saved-world-private-test")
                self.assertEqual((root/"installed/data/database.txt").read_text(), "db durable")
                self.assertEqual(len(list((root/"backups").glob("dsm-before-update-*.tar.gz"))), 1)
                path = root / "recovery-attempts"
                if attempted is None:
                    self.assertFalse(path.exists(), "do not restart services after daemon reload failure")
                else:
                    self.assertEqual(path.read_text(), attempted)

    def test_fail_closed_without_marker(self):
        (self.workspace/"fixture-owner").unlink()
        run = run_real_update_fns(self.workspace, "prepare")
        self.assertNotEqual(run.returncode, 0)
        self.assertFalse((self.workspace/"backups").exists())
        self.assertEqual(self.world.read_bytes(), b"saved-world-private-test")

    def test_fail_closed_if_workspace_symlink(self):
        other = self.workspace.with_name(self.workspace.name + "-alias")
        other.symlink_to(self.workspace, target_is_directory=True)
        self.addCleanup(other.unlink)
        run = run_real_update_fns(other, "prepare")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.world.read_bytes(), b"saved-world-private-test")

    def test_rollback_requires_exactly_one_snapshot(self):
        self.command("prepare")
        files = list((self.workspace/"backups").glob("*.tar.gz"))
        (self.workspace/"backups"/"dsm-before-update-extra.tar.gz").write_bytes(files[0].read_bytes())
        run = run_real_update_fns(self.workspace, "rollback")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual((self.original/"version").read_text(), "2.0.998-fixture")
        self.assertEqual(self.world.read_bytes(), b"saved-world-private-test")


if __name__ == "__main__":
    unittest.main()
