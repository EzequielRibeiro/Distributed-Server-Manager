"""Fail-closed, read-only preflight update change classifier tests."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"update-manager"))
from importlib.machinery import SourceFileLoader

# Hyphenated helper path is intentionally used by the updater.
from importlib.util import spec_from_loader, module_from_spec
loader=SourceFileLoader("game_uptime_plan",str(ROOT/"update-manager/game-uptime-plan.py"))
spec=spec_from_loader(loader.name,loader)
plan=module_from_spec(spec)
loader.exec_module(plan)

# Exact signed package-only member observed on RC.41, not a CLI script.
BRIDGE_BYTES = (
    b"CAPIVARA_RELEASE_UPDATER_BRIDGE_ONLY\n"
    b"This non-executable package member only satisfies the DSM <= 2.0.46 verifier.\n"
    b"The target updater removes it before final installation validation.\n"
)


class UptimeImpactTest(unittest.TestCase):
    def setUp(self):
        self.workspace=tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.installed=Path(self.workspace.name)/"installed"
        self.target=Path(self.workspace.name)/"target"
        self.installed.mkdir();self.target.mkdir()

    def put(self,path,old,new):
        for root,data in ((self.installed,old),(self.target,new)):
            p=root/path;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(data)

    def test_signed_baseline_view_preserves_only_reviewed_local_state(self):
        import hashlib
        self.put("release-manifest.json", "old manifest", "new manifest")
        self.put("dashboard/web/status.css", "old", "new")
        self.put("agents/linux/installer/install-agent.sh", "script", "script")
        (self.installed / "agents/linux/installer/install-agent.sh").chmod(0o744)
        (self.target / "agents/linux/installer/install-agent.sh").chmod(0o644)
        self.put("config/agent.conf", "local config", "default config")
        old, new = plan._inventory(self.installed), plan._inventory(self.target)
        baseline = dict(old)
        baseline["config/agent.conf"] = new["config/agent.conf"]
        baseline["agents/linux/installer/install-agent.sh"] = new["agents/linux/installer/install-agent.sh"]
        path = self.installed / "backups/example.py"
        path.parent.mkdir()
        path.write_text("historical backup")
        old = plan._inventory(self.installed)
        adjusted, counts = plan._reconcile_signed_baseline(
            self.installed, old, baseline, new,
            {"config/agent.conf": old["config/agent.conf"]})
        self.assertEqual({k for k in old.keys() | adjusted.keys()
                          if old.get(k) != adjusted.get(k)},
                         {"release-manifest.json", "dashboard/web/status.css"})
        self.assertEqual(counts["installer_execute_mode"], 1)
        self.assertEqual(counts["preserved_data"], 1)
        self.assertEqual(counts["reviewed_local_configuration"], 1)
        with self.assertRaisesRegex(ValueError, "unreviewed installed baseline drift"):
            plan._reconcile_signed_baseline(self.installed, old, baseline, new, {})
        changed_config = dict(new)
        changed_config["config/agent.conf"] = (0o644, hashlib.sha256(b"new").hexdigest())
        with self.assertRaisesRegex(ValueError, "drift on changed release path"):
            plan._reconcile_signed_baseline(self.installed, old, baseline, changed_config,
                                            {"config/agent.conf": old["config/agent.conf"]})

    def test_rc37_missing_signed_cli_remains_blocked(self):
        """An absent packaged CLI is not an approved local configuration."""
        self.put("release-manifest.json", "signed manifest", "signed manifest")
        self.put("bin/dsm", "signed cli", "signed cli")
        baseline = plan._inventory(self.installed)
        (self.installed / "bin/dsm").unlink()
        with self.assertRaisesRegex(ValueError, "installed signed baseline file missing: bin/dsm"):
            plan._reconcile_signed_baseline(
                self.installed, plan._inventory(self.installed), baseline,
                plan._inventory(self.target), {})

    def test_rc41_exact_transport_bridge_is_only_an_installed_projection(self):
        self.put("release-manifest.json", "signed manifest", "signed manifest")
        self.put("dashboard/web/status.css", "old", "new")
        bridge = self.target / "bin/dsm"
        bridge.parent.mkdir()
        bridge.write_bytes(BRIDGE_BYTES)
        bridge.chmod(0o644)
        actual = plan._inventory(self.installed)
        target = plan._inventory(self.target)
        baseline = dict(actual, **{"bin/dsm": target["bin/dsm"]})
        original_target, original_baseline = dict(target), dict(baseline)
        adjusted, counts = plan._reconcile_signed_baseline(
            self.installed, actual, baseline, target, {})
        self.assertNotIn("bin/dsm", adjusted)
        self.assertEqual(counts["installer_retired_transport_bridge"], 1)
        self.assertEqual({name for name in actual.keys() | adjusted.keys()
                          if actual.get(name) != adjusted.get(name)},
                         {"dashboard/web/status.css"})
        self.assertEqual(target, original_target)
        self.assertEqual(baseline, original_baseline)
        self.assertEqual(bridge.read_bytes(), BRIDGE_BYTES)
        self.assertFalse((self.installed / "bin/dsm").exists())

    def test_rc41_bridge_does_not_exempt_other_missing_or_changed_members(self):
        self.put("release-manifest.json", "signed manifest", "signed manifest")
        actual = plan._inventory(self.installed)
        bridge = self.target / "bin/dsm"
        bridge.parent.mkdir()
        for data, mode in ((BRIDGE_BYTES + b"changed", 0o644),
                           (BRIDGE_BYTES, 0o755)):
            with self.subTest(data=data, mode=mode):
                bridge.write_bytes(data)
                bridge.chmod(mode)
                target = plan._inventory(self.target)
                with self.assertRaisesRegex(ValueError, "installed signed baseline file missing: bin/dsm"):
                    plan._reconcile_signed_baseline(self.installed, actual, target, target, {})
        bridge.write_bytes(BRIDGE_BYTES)
        bridge.chmod(0o644)
        target = plan._inventory(self.target)
        unexpected_target = dict(target)
        unexpected_target.pop("bin/dsm")
        with self.assertRaisesRegex(ValueError, "installed drift on changed release path: bin/dsm"):
            plan._reconcile_signed_baseline(self.installed, actual, target, unexpected_target, {})
        target["bin/other"] = target["bin/dsm"]
        with self.assertRaisesRegex(ValueError, "installed signed baseline file missing: bin/other"):
            plan._reconcile_signed_baseline(self.installed, actual, target, target, {})

    def test_rc41_retained_transport_bridge_is_not_normalized(self):
        self.put("release-manifest.json", "signed manifest", "signed manifest")
        bridge = self.target / "bin/dsm"
        bridge.parent.mkdir()
        bridge.write_bytes(BRIDGE_BYTES)
        bridge.chmod(0o644)
        target = plan._inventory(self.target)
        installed = self.installed / "bin/dsm"
        installed.parent.mkdir()
        for data in (BRIDGE_BYTES, b"unexpected executable"):
            with self.subTest(data=data):
                installed.write_bytes(data)
                installed.chmod(0o644)
                with self.assertRaisesRegex(ValueError, "unexpected installed transport-only bridge: bin/dsm"):
                    plan._reconcile_signed_baseline(self.installed, plan._inventory(self.installed),
                                                    target, target, {})
        installed.unlink()
        installed.mkdir()
        with self.assertRaisesRegex(ValueError, "unexpected installed transport-only bridge: bin/dsm"):
            plan._reconcile_signed_baseline(self.installed, plan._inventory(self.installed),
                                            target, target, {})

    def test_rc37_local_agent_config_requires_exact_review(self):
        """Only an explicitly reviewed digest can preserve local agent.conf."""
        self.put("release-manifest.json", "signed manifest", "signed manifest")
        self.put("config/agent.conf", "signed default", "signed default")
        baseline = plan._inventory(self.installed)
        (self.installed / "config/agent.conf").write_text("local setting")
        actual = plan._inventory(self.installed)
        target = plan._inventory(self.target)
        with self.assertRaisesRegex(ValueError, "unreviewed installed baseline drift"):
            plan._reconcile_signed_baseline(self.installed, actual, baseline, target, {})
        adjusted, counts = plan._reconcile_signed_baseline(
            self.installed, actual, baseline, target,
            {"config/agent.conf": actual["config/agent.conf"]})
        self.assertEqual(counts["reviewed_local_configuration"], 1)
        self.assertEqual(adjusted["config/agent.conf"], actual["config/agent.conf"])

    def test_signed_baseline_rejects_unexpected_product_drift_even_if_matches_target(self):
        self.put("release-manifest.json", "old", "new")
        self.put("dashboard/web/style.css", "old", "new")
        baseline = plan._inventory(self.installed)
        (self.installed / "dashboard/web/style.css").write_text("new")
        with self.assertRaisesRegex(ValueError, "drift on changed release path"):
            plan._reconcile_signed_baseline(
                self.installed, plan._inventory(self.installed), baseline,
                plan._inventory(self.target), {})

    def test_signed_baseline_rejects_unverified_and_changed_source_caches(self):
        import py_compile
        self.put("release-manifest.json", "old", "new")
        self.put("dashboard/example.py", "VALUE = 1", "VALUE = 1")
        baseline = plan._inventory(self.installed)
        cache = Path(py_compile.compile(str(self.installed / "dashboard/example.py"),
                                        doraise=True))
        actual = plan._inventory(self.installed)
        target = plan._inventory(self.target)
        adjusted, counts = plan._reconcile_signed_baseline(
            self.installed, actual, baseline, target, {})
        self.assertEqual(counts["verified_unchanged_python_cache"], 1)
        self.assertEqual(adjusted[cache.relative_to(self.installed).as_posix()],
                         actual[cache.relative_to(self.installed).as_posix()])
        (self.target / "dashboard/example.py").write_text("VALUE = 2")
        with self.assertRaisesRegex(ValueError, "unreviewed installed baseline drift"):
            plan._reconcile_signed_baseline(self.installed, actual, baseline,
                                            plan._inventory(self.target), {})
        cache.write_bytes(cache.read_bytes()[:-1] + b"!")
        with self.assertRaisesRegex(ValueError, "unreviewed installed baseline drift"):
            plan._reconcile_signed_baseline(self.installed, plan._inventory(self.installed),
                                            baseline, target, {})

    def test_unsigned_runtime_projections_are_not_product_drift(self):
        self.put("release-manifest.json", "old", "new")
        self.put("dashboard/web/status.css", "old", "new")
        baseline = plan._inventory(self.installed)
        target = plan._inventory(self.target)
        names = [
            "runtime/resources/node-123/dayz/cli-000001-dayz-002/server.json",
            "runtime/resources/node-123/dayz/cli-000001-dayz-002/metrics.json",
        ]
        for name in names:
            path = self.installed / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"status": "online"}')
            path.chmod(0o644)
        signed = baseline.keys() | target.keys()
        actual = plan._inventory(self.installed, signed_paths=signed)
        self.assertEqual(actual, baseline)
        for name in names:
            (self.installed / name).write_text('{"status": "offline"}')
        self.assertEqual(plan._inventory(self.installed, signed_paths=signed), baseline)
        adjusted, _ = plan._reconcile_signed_baseline(
            self.installed, actual, baseline, target, {})
        self.assertEqual(adjusted, target)
        # Signed member paths and strict inventory are never filtered.
        self.assertIn(names[0], plan._inventory(self.installed))
        self.assertIn(names[0], plan._inventory(
            self.installed, signed_paths=signed | {names[0]}))
        # Unknown names, wrong depth and executable product remain visible.
        for name in ("runtime/resources/node-123/dayz/cli-000001-dayz-002/custom.py",
                     "runtime/resources/node-123/dayz/server.json",
                     "runtime/resources/node-123/dayz/cli-000001-dayz-002/other.json"):
            path = self.installed / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("unexpected")
            actual = plan._inventory(self.installed, signed_paths=signed)
            self.assertIn(name, actual)
            with self.assertRaisesRegex(ValueError, "unreviewed installed baseline drift"):
                plan._reconcile_signed_baseline(self.installed, actual, baseline, target, {})
            path.unlink()

    def test_unsafe_generated_runtime_projection_blocks(self):
        path = self.installed / "runtime/resources/node-123/dayz/instance/server.json"
        path.parent.mkdir(parents=True)
        path.write_text("{}")
        path.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "unsafe generated runtime projection"):
            plan._inventory(self.installed, signed_paths=set())
        path.chmod(0o644)
        alias = self.installed / "alias"
        alias.hardlink_to(path)
        with self.assertRaisesRegex(ValueError, "unsafe generated runtime projection"):
            plan._inventory(self.installed, signed_paths=set())
        alias.unlink()
        path.unlink()
        path.symlink_to("/nonexistent")
        with self.assertRaisesRegex(ValueError, "symlink"):
            plan._inventory(self.installed, signed_paths=set())

    def test_runtime_change_requires_drain(self):
        self.put("agents/linux/runtime/agent.py","old","new")
        state=plan.analyze(self.installed,self.target)
        self.assertTrue(state["requires_game_drain"])
        self.assertFalse(state["live_no_drain_authorized"])
        self.put("agents/linux/runtime/game_uptime_hold_coordinator.py", "old", "new")
        state = plan.analyze(self.installed, self.target)
        fixed = state["fixed_file_transaction_plan"]
        self.assertTrue(fixed["bootstrap_installation_required"])
        self.assertEqual(fixed["changed_paths"], [])
        self.assertIn("initial_fence_aware_installation_or_bootstrap_update_required",
                      fixed["blockers"])

    def test_unit_change_requires_drain(self):
        self.put("systemd/capivara-instance@.service","old","new")
        self.assertTrue(plan.analyze(self.installed,self.target)["requires_game_drain"])

    def test_safe_cosmetic_candidate_never_authorizes_update(self):
        self.put("dashboard/web/style.css","old","new")
        state=plan.analyze(self.installed,self.target)
        self.assertEqual(state["classification"],"review_only")
        self.assertFalse(state["live_no_drain_authorized"])
        self.put("version", "2.0.132", "2.0.133")
        self.put("release-manifest.json", "old manifest", "new manifest")
        fixed = plan.analyze(self.installed, self.target)["fixed_file_transaction_plan"]
        self.assertEqual(fixed["status"], "compatible_file_plan_only")
        self.assertEqual(fixed["changed_paths"],
                         ["dashboard/web/style.css", "release-manifest.json", "version"])
        self.assertFalse(fixed["live_no_drain_authorized"])
        (self.target/"dashboard/web/extra.css").write_text("extra")
        fixed = plan.analyze(self.installed, self.target)["fixed_file_transaction_plan"]
        self.assertEqual(fixed["status"], "blocked")
        self.assertEqual(fixed["changed_paths"], [])
        self.assertEqual(fixed["incompatible_file_count"], 1)

    def test_unknown_file_is_critical(self):
        self.put("new-module/loader.py","old","new")
        self.assertTrue(plan.analyze(self.installed,self.target)["requires_game_drain"])

    def test_protected_runtime_state_is_excluded(self):
        self.put("runtime/hybrid-instance-storage/private/world.dat","one","two")
        state=plan.analyze(self.installed,self.target)
        self.assertEqual(state["changed_count"],0)

    def test_steamcmd_runtime_home_is_excluded_but_other_symlinks_block(self):
        # Production-like SteamCMD layout: .steam/steam points at .local/share/Steam.
        for root in (self.installed, self.target):
            steam = root / ".steam"
            steam.mkdir()
            (steam / "steam").symlink_to(root / ".local/share/Steam")
            cache = root / ".local/share/Steam/appcache"
            cache.mkdir(parents=True)
            (cache / "state.bin").write_bytes(b"cache")
        state = plan.analyze(self.installed, self.target)
        self.assertEqual(state["changed_count"], 0)
        self.assertFalse(state["live_no_drain_authorized"])
        (self.target / "agents").mkdir()
        (self.target / "agents/unsafe").symlink_to(self.installed)
        with self.assertRaisesRegex(ValueError, "symlink"):
            plan.analyze(self.installed, self.target)

    def test_excluded_runtime_tree_is_pruned_before_scanning(self):
        # Even unreadable/broken links inside preserved game state are not
        # release payload; do not inspect them or descend into the tree.
        for root in (self.installed, self.target):
            for relative in ("runtime/hybrid-agent-state/private",
                             "runtime/state/private",
                             "runtime/artifact-transfers/job"):
                preserved = root / relative
                preserved.mkdir(parents=True)
                (preserved / "broken").symlink_to("/nonexistent-private-state")
                (preserved / "world.bin").write_bytes(b"state")
        state = plan.analyze(self.installed, self.target)
        self.assertEqual(state["changed_count"], 0)
        self.assertFalse(state["live_no_drain_authorized"])

    def test_symlink_fails_closed(self):
        (self.target/"unsafe").symlink_to(self.installed)
        with self.assertRaises(ValueError):
            plan.analyze(self.installed,self.target)



    def test_control_plane_worker_change_is_only_candidate_for_disposable_review(self):
        self.put("dashboard/workers/worker.py", "old", "new")
        state = plan.analyze(self.installed, self.target)
        self.assertEqual(state["change_tier"], "control_plane_restart_candidate")
        self.assertTrue(state["requires_game_drain"], "current updater still drains games")
        self.assertTrue(state["control_plane_candidate_for_disposable_review"])
        self.assertFalse(state["live_no_drain_authorized"])

    def test_added_controller_executable_and_mode_change_force_maintenance(self):
        self.put("dashboard/workers/worker.py", "old", "new")
        first = plan.analyze(self.installed, self.target)
        self.assertEqual(first["change_tier"], "control_plane_restart_candidate")
        (self.target / "dashboard/workers/new.py").write_text("new")
        second = plan.analyze(self.installed, self.target)
        self.assertEqual(second["change_tier"], "full_maintenance_required")
        (self.target / "dashboard/workers/new.py").unlink()
        (self.target / "dashboard/workers/worker.py").chmod(0o755)
        third = plan.analyze(self.installed, self.target)
        self.assertEqual(third["change_tier"], "full_maintenance_required")

    def test_game_adapter_requires_instance_maintenance(self):
        self.put("agents/linux/runtime/adapters/dayz.py", "old", "new")
        state = plan.analyze(self.installed, self.target)
        self.assertEqual(state["change_tier"], "instance_maintenance_required")
        self.assertFalse(state["control_plane_candidate_for_disposable_review"])

    def test_database_and_systemd_changes_require_full_maintenance(self):
        self.put("dashboard/web/status.css", "old", "new")
        self.put("database/migrations/0023.sql", "old", "new")
        self.put("systemd/capivara-instance@.service", "old", "new")
        state = plan.analyze(self.installed, self.target)
        self.assertEqual(state["change_tier"], "full_maintenance_required")
        self.assertFalse(state["control_plane_candidate_for_disposable_review"])

    def test_full_inventory_classification_not_only_truncated_preview(self):
        for i in range(65):
            self.put(f"dashboard/web/p{i:03d}.css", "old", "new")
        self.put("zz-unknown/surprise.py", "old", "new")
        state = plan.analyze(self.installed, self.target)
        self.assertEqual(state["change_tier"], "full_maintenance_required")
        self.assertEqual(state["change_tier_counts"]["control_plane_restart_candidate"], 65)
        self.assertEqual(state["change_tier_counts"]["full_maintenance_required"], 1)
        self.assertFalse(state["control_plane_candidate_for_disposable_review"])

    def test_docs_and_version_only_and_no_change_never_authorize(self):
        unchanged = plan.analyze(self.installed, self.target)
        self.assertEqual(unchanged["change_tier"], "no_change")
        self.assertFalse(unchanged["control_plane_candidate_for_disposable_review"])
        self.put("docs/howto.md", "old", "new")
        self.put("version", "2.0.132", "2.0.133")
        state = plan.analyze(self.installed, self.target)
        self.assertEqual(state["change_tier"], "restart_free")
        self.assertTrue(state["control_plane_candidate_for_disposable_review"])
        self.assertFalse(state["live_no_drain_authorized"])


class VerifiedBaselinePublicationTest(unittest.TestCase):
    def setUp(self):
        import shutil
        from unittest.mock import Mock, patch
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.baseline = self.state / "installed-baseline"
        self.reviewed = self.state / "reviewed-release"
        self.installed = self.state / "installed"

        def load(name):
            loader = SourceFileLoader("baseline_test_" + name, str(ROOT / "update-manager" / name))
            spec = spec_from_loader(loader.name, loader)
            module = module_from_spec(spec)
            loader.exec_module(module)
            return module

        self.owner = load("game-uptime-installed-transaction.py")
        self.bootstrap = load("game-uptime-bootstrap.py")
        for folder, version in ((self.baseline, "2.0.132"), (self.reviewed, "2.0.133")):
            payload = folder / "payload"
            payload.mkdir(parents=True)
            for name, data in (("version", version + "\n"), ("release-manifest.json", version)):
                (payload / name).write_text(data)
            for name in ("reviewed-commit", *("capivara-dsm-" + version + suffix for suffix in
                    (".tar.gz", ".manifest.json", ".provenance.json", ".provenance.sig"))):
                (folder / name).write_text(version)
        shutil.copytree(self.reviewed / "payload", self.installed)
        self.old = {"artifact_origin_verified": True, "target_tree_bound_to_signed_tar": True,
                    "verified_archive_sha256": "a" * 64}
        self.new = {**self.old, "verified_archive_sha256": "b" * 64}
        # Only the cryptographic verifier is simulated here. Inventory,
        # copying, fsync, directory exchange and history use real files.
        self.review = Mock()
        self.review.verify_reviewed_artifact.return_value = self.new
        self.review.verify_installed_baseline.side_effect = lambda: (
            self.new if (self.baseline / "payload/version").read_text().strip() == "2.0.133"
            else self.old)
        self.review._verify_fixed_artifact.return_value = self.new
        modules = {"game-uptime-operational-release-review.py": self.review,
                   "game-uptime-plan.py": plan, "game-uptime-bootstrap.py": self.bootstrap}
        for name, value in (("STATE", self.state), ("TARGET", self.reviewed / "payload"),
                            ("INSTALLED", self.installed), ("_load", modules.__getitem__)):
            patcher = patch.object(self.owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.checkpoint = Mock()

    def advance(self, outcome="verified"):
        self.owner._advance_verified_baseline(outcome, "b" * 64, "c" * 32, self.checkpoint)

    def history(self):
        return list(self.state.glob("installed-baseline-history-*"))

    def test_verified_exchange_preserves_previous_and_is_idempotent(self):
        self.advance()
        self.assertEqual((self.baseline / "payload/version").read_text().strip(), "2.0.133")
        self.assertEqual(len(self.history()), 1)
        self.assertEqual((self.history()[0] / "payload/version").read_text().strip(), "2.0.132")
        self.assertEqual((self.baseline / "capivara-dsm-2.0.133.tar.gz").read_text(), "2.0.133")
        self.advance()
        self.assertEqual(len(self.history()), 1)
        self.checkpoint.assert_called_once_with()

    def test_rollback_does_not_publish(self):
        for outcome in ("rolled_back", "recovered_rollback", "prepared"):
            self.advance(outcome)
        self.assertEqual(self.history(), [])
        self.review.verify_reviewed_artifact.assert_not_called()

    def test_installed_drift_does_not_publish(self):
        (self.installed / "release-manifest.json").write_text("unexpected")
        with self.assertRaisesRegex(ValueError, "installed manifest does not match"):
            self.advance()
        self.assertEqual(self.history(), [])
        self.checkpoint.assert_not_called()

    def test_wrong_signed_candidate_does_not_publish(self):
        self.review.verify_reviewed_artifact.return_value = self.old
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "target_mismatch"):
            self.advance()
        self.assertEqual(self.history(), [])

    def test_bad_staged_reference_preserves_current_baseline(self):
        self.review._verify_fixed_artifact.return_value = self.old
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "reference_changed"):
            self.advance()
        self.assertEqual((self.baseline / "payload/version").read_text().strip(), "2.0.132")
        self.checkpoint.assert_not_called()

    def test_reviewed_local_overrides_are_carried_without_enrollment(self):
        import json
        from unittest.mock import patch
        for folder in (self.baseline / "payload", self.reviewed / "payload", self.installed):
            (folder / "config").mkdir()
            (folder / "config/agent.conf").write_text("default")
        (self.installed / "config/agent.conf").write_text("approved local")
        mode, digest = plan._inventory(self.installed)["config/agent.conf"]
        raw = json.dumps({"config/agent.conf": {"mode": mode, "sha256": digest}})
        marker = self.baseline / "local-overrides.json"
        marker.write_text(raw)
        marker.chmod(0o600)
        # Simulate the root-owned override reader on non-root CI runners.
        def reviewed(folder):
            return {"config/agent.conf": (mode, digest)} if (
                folder / "local-overrides.json").read_text() == raw else {}
        with patch.object(plan, "_reviewed_local_overlays", side_effect=reviewed):
            self.advance()
        self.assertEqual((self.baseline / marker.name).read_text(), raw)
        self.assertEqual((self.history()[0] / marker.name).read_text(), raw)


if __name__=="__main__":
    unittest.main()
