"""Exercise conventional baseline repair in an isolated filesystem.

The trust verifier and runtime mutex are fixture doubles; the inventory,
publication/copy, atomic directory exchange and version checks are real.
"""
from contextlib import nullcontext, ExitStack
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / "update-manager"


def load(filename):
    spec = importlib.util.spec_from_file_location(filename.replace("-", "_"),
                                                  ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


owner = load("game-uptime-installed-transaction.py")
plan = load("game-uptime-plan.py")
bootstrap = load("game-uptime-bootstrap.py")


class ConventionalBaselineReconciliationTest(unittest.TestCase):
    OLD = "2.0.133-rc.12"
    CURRENT = "2.0.133-rc.39"
    DIGEST = "a" * 64

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.state.mkdir()
        self.baseline = self.state / "installed-baseline"
        self.reviewed = self.state / "reviewed-release"
        self.installed = self.root / "installed"
        self.make_artifact(self.baseline, self.OLD)
        self.make_artifact(self.reviewed, self.CURRENT)
        shutil.copytree(self.reviewed / "payload", self.installed)
        self.world = self.installed / "instances/world.dat"
        self.world.parent.mkdir()
        self.world.write_bytes(b"active game data")

        self.proof = {
            "artifact_origin_verified": True,
            "target_tree_bound_to_signed_tar": True,
            "verified_archive_sha256": self.DIGEST,
        }
        self.old_proof = dict(self.proof, verified_archive_sha256="b" * 64)
        self.verify_current = Mock(side_effect=lambda _: self.proof)
        self.review = SimpleNamespace(
            verify_reviewed_artifact=self.verify_current,
            verify_installed_baseline=lambda: self.verify_fixture(self.baseline / "payload",
                                                                 self.baseline),
            _verify_fixed_artifact=self.verify_fixture,
        )
        self.observe = Mock(return_value={"active": False})
        self.lock = Mock(side_effect=lambda **_: nullcontext())
        modules = {
            "game-uptime-operational-release-review.py": self.review,
            "game-uptime-plan.py": plan,
            "game-uptime-bootstrap.py": bootstrap,
        }
        stack.enter_context(patch.multiple(owner, STATE=self.state,
                                           TARGET=self.reviewed / "payload",
                                           INSTALLED=self.installed))
        stack.enter_context(patch.object(owner, "_load", side_effect=modules.__getitem__))
        self.trusted = stack.enter_context(patch.object(owner, "_require_trusted_snapshot"))
        stack.enter_context(patch.object(owner, "_installed_runtime_imports",
                                         side_effect=nullcontext))
        stack.enter_context(patch.dict(sys.modules, {
            "game_uptime_maintenance_hold": SimpleNamespace(observe=self.observe),
            "game_uptime_privileged_flock": SimpleNamespace(exclusive_update_admission=self.lock),
        }))

    @staticmethod
    def make_artifact(folder, version):
        payload = folder / "payload"
        (payload / "dashboard/web").mkdir(parents=True)
        (payload / "version").write_text(version)
        (payload / "release-manifest.json").write_text("manifest-" + version)
        (payload / "dashboard/web/status.js").write_text("product-" + version)
        (folder / "reviewed-commit").write_text("review-" + version)
        for suffix in (".tar.gz", ".manifest.json", ".provenance.json", ".provenance.sig"):
            (folder / ("capivara-dsm-" + version + suffix)).write_text(version + suffix)

    def verify_fixture(self, payload, folder):
        version = (payload / "version").read_text()
        for suffix in (".tar.gz", ".manifest.json", ".provenance.json", ".provenance.sig"):
            self.assertEqual((folder / ("capivara-dsm-" + version + suffix)).read_text(),
                             version + suffix)
        self.assertEqual((folder / "reviewed-commit").read_text(), "review-" + version)
        return self.old_proof if version == self.OLD else self.proof

    def assert_old_baseline_preserved(self):
        self.assertEqual((self.baseline / "payload/version").read_text(), self.OLD)
        self.assertEqual(self.world.read_bytes(), b"active game data")

    def test_verified_current_release_reconciles_and_preserves_complete_history(self):
        result = owner.reconcile_conventional_baseline(self.DIGEST)
        self.assertEqual(result, {"status": "baseline_reconciled",
                                  "release_sha256": self.DIGEST,
                                  "game_drain_performed": False,
                                  "live_no_drain_authorized": False})
        self.trusted.assert_called_once_with(self.reviewed / "payload")
        self.lock.assert_called_once_with(provision=False)
        self.assertEqual(plan._inventory(self.baseline / "payload"),
                         plan._inventory(self.reviewed / "payload"))
        history, = self.state.glob("installed-baseline-history-*")
        self.assertEqual(self.verify_fixture(history / "payload", history), self.old_proof)
        self.assertEqual(self.world.read_bytes(), b"active game data")
        self.assertEqual(owner.reconcile_conventional_baseline(self.DIGEST), result)
        self.assertEqual(list(self.state.glob("installed-baseline-history-*")), [history])

    def test_reviewed_release_must_already_be_installed(self):
        (self.installed / "version").write_text(self.OLD)
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "reviewed_release_not_currently_installed"):
            owner.reconcile_conventional_baseline(self.DIGEST)
        self.verify_current.assert_not_called()
        self.assert_old_baseline_preserved()

    def test_digest_and_signed_tree_are_required(self):
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "verified_archive_digest_required"):
            owner.reconcile_conventional_baseline("wrong")
        self.trusted.assert_not_called()
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "verified_baseline_target_mismatch"):
            owner.reconcile_conventional_baseline("c" * 64)
        self.proof["target_tree_bound_to_signed_tar"] = False
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "verified_baseline_target_mismatch"):
            owner.reconcile_conventional_baseline(self.DIGEST)
        self.assert_old_baseline_preserved()
        self.assertFalse(list(self.state.glob("installed-baseline-history-*")))

    def test_unreviewed_product_drift_cannot_become_baseline(self):
        (self.installed / "dashboard/web/status.js").write_text("unexpected edit")
        with self.assertRaisesRegex(ValueError, "unreviewed installed baseline drift"):
            owner.reconcile_conventional_baseline(self.DIGEST)
        self.assert_old_baseline_preserved()
        self.assertFalse(list(self.state.glob("installed-baseline-history-*")))

    def test_hold_or_recovery_evidence_blocks_without_publishing(self):
        self.observe.return_value = {"active": True}
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "existing_hold_or_recovery_unverified"):
            owner.reconcile_conventional_baseline(self.DIGEST)
        self.observe.return_value = {"active": False}
        (self.state / "no-drain-release-binding.json").write_text("pending")
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "existing_hold_or_recovery_unverified"):
            owner.reconcile_conventional_baseline(self.DIGEST)
        self.assert_old_baseline_preserved()
        self.assertFalse(list(self.state.glob("installed-baseline-history-*")))

    def test_hold_appearing_during_staging_never_exchanges_baseline(self):
        self.observe.side_effect = [{"active": False}, {"active": True}]
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "existing_hold_or_recovery_unverified"):
            owner.reconcile_conventional_baseline(self.DIGEST)
        self.assert_old_baseline_preserved()

    def test_busy_update_mutex_blocks_before_verification(self):
        self.lock.side_effect = RuntimeError("update_admission_busy")
        with self.assertRaisesRegex(RuntimeError, "update_admission_busy"):
            owner.reconcile_conventional_baseline(self.DIGEST)
        self.verify_current.assert_not_called()
        self.assert_old_baseline_preserved()

    def test_changed_signed_default_requires_fresh_override_review(self):
        relative = "config/agent.conf"
        for tree, data in ((self.baseline / "payload", "old default"),
                           (self.reviewed / "payload", "new default"),
                           (self.installed, "reviewed local config")):
            (tree / relative).parent.mkdir()
            (tree / relative).write_text(data)
        overrides = {relative: plan._inventory(self.installed)[relative]}
        # The real override reader requires root ownership. Supply the
        # independently reviewed fixture digest, never enroll installed data.
        with patch.object(plan, "_reviewed_local_overlays", return_value=overrides):
            with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                        "reviewed_override_release_default_changed"):
                owner.reconcile_conventional_baseline(self.DIGEST)
        self.assert_old_baseline_preserved()

    def test_rollback_outcome_does_not_publish(self):
        owner._advance_verified_baseline("recovered_rollback", self.DIGEST,
                                         "fixture", lambda: None)
        self.verify_current.assert_not_called()
        self.assert_old_baseline_preserved()


if __name__ == "__main__":
    unittest.main()
