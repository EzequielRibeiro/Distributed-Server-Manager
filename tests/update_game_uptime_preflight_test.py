"""Read-only no-drain impact reporting for two real-shaped managed game units."""
import importlib.util
import hashlib
from importlib.machinery import SourceFileLoader
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
loader = SourceFileLoader("game_uptime_preflight", str(ROOT/"update-manager/game-uptime-preflight.py"))
spec = importlib.util.spec_from_loader(loader.name, loader)
module = importlib.util.module_from_spec(spec)
loader.exec_module(module)


class UpdatePreflightTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.installed = Path(tmp.name)/"installed"
        self.target = Path(tmp.name)/"target"
        self.installed.mkdir()
        self.target.mkdir()
        self.units = ["capivara-instance-minecraft-005.service", "capivara-instance-dayz-001.service"]

    def write(self, path, before, after):
        for root, value in ((self.installed,before),(self.target,after)):
            file = root/path
            file.parent.mkdir(parents=True,exist_ok=True)
            file.write_text(value)

    def inspect(self, unit):
        if "minecraft" in unit:
            raise module.reporter.guard.GateError(
                "game ExecStart points into replaceable DSM control-plane paths")
        return {"main_pid": 12345}

    def result(self):
        return module.preflight(self.installed,self.target,list_units=lambda: self.units,
                                inspect=self.inspect)

    def test_cosmetic_change_still_lists_exact_stop_and_restart_actions(self):
        self.write("dashboard/web/style.css", "old", "new")
        state = self.result()
        self.assertEqual(state["classification"],"review_only")
        self.assertFalse(state["live_no_drain_authorized"])
        self.assertTrue(state["current_updater_drains_active_games"])
        self.assertEqual([row["unit"] for row in state["planned_game_actions"]],sorted(self.units))
        self.assertTrue(all(row["action"] == "stop_and_restart" for row in
                            state["planned_game_actions"]))
        minecraft = next(x for x in state["units"] if "minecraft" in x["unit"])
        dayz = next(x for x in state["units"] if "dayz" in x["unit"])
        self.assertFalse(minecraft["no_drain_candidate"])
        self.assertTrue(dayz["no_drain_candidate"])
        self.assertFalse(dayz["no_drain_authorized"])

    def test_runtime_change_requires_maintenance_even_for_safe_unit(self):
        self.write("agents/linux/runtime/agent.py","old","new")
        state=self.result()
        self.assertEqual(state["classification"],"maintenance_required")
        self.assertTrue(state["requires_game_drain"])
        self.assertFalse(any(x["no_drain_candidate"] for x in state["units"]))
        self.write("update-manager/game-uptime-file-transaction.py", "old", "new")
        state = self.result()
        boundary = module._execution_boundary(state)
        self.assertEqual(boundary["release_path"],
                         "bootstrap_requires_separately_approved_maintenance")
        self.assertFalse(boundary["ordinary_draining_update_automatically_selected"])
        self.assertFalse(boundary["live_no_drain_authorized"])
        installed_owner = module._load("dsm928_installed_owner_test",
                                       "game-uptime-installed-transaction.py")
        with self.assertRaises(installed_owner.InstalledTransactionBlocked):
            installed_owner._validate_plan(state)
        with self.assertRaises(installed_owner.InstalledTransactionBlocked):
            installed_owner.run(self.target)
        self.assertIn("retained_installed_admission_required", boundary["blockers"])
        self.assertIn("initial_fence_aware_installation_or_bootstrap_update_required",
                      boundary["static_blockers"])
        self.assertIn("operational_guarantees_unverified", boundary["operational_blockers"])
        # A signed compatible plan is not an operational admission.
        static = {"operational_release_review": {
                    "artifact_origin_verified": True, "target_tree_bound_to_signed_tar": True,
                    "verified_archive_sha256": "b"*64},
                  "release_impact": {"fixed_file_transaction_plan": {
                    "status": "compatible_file_plan_only",
                    "bootstrap_installation_required": False, "blockers": [],
                    "changed_paths": ["dashboard/web/style.css", "version"], "file_count": 2}}}
        self.assertEqual(installed_owner._validate_static_plan(static)[0], "b"*64)
        with self.assertRaises(installed_owner.InstalledTransactionBlocked):
            installed_owner._validate_plan(static)
        self.write("version", "2.0.133-rc.6", "2.0.133-rc.2")
        with self.assertRaises(installed_owner.InstalledTransactionBlocked):
            installed_owner._require_forward_version(self.installed, self.target)
        self.write("version", "2.0.133-rc.6", "2.0.133-rc.7")
        installed_owner._require_forward_version(self.installed, self.target)
        self.write("version", "2.0.133-rc.6", "2.0.133-rc.6+rebuild")
        with self.assertRaises(installed_owner.InstalledTransactionBlocked):
            installed_owner._require_forward_version(self.installed, self.target)
        # Recovery must preserve the original lease, package and complete
        # inventory; it must not retry a fresh transaction after a crash.
        tx = "a"*32
        now = 1700000100
        recovery = {"kind": "DSM928InstalledUptimeTransaction", "schema_version": 2,
                    "scope": {"transaction_id": tx, "release_sha256": "b"*64,
                              "issued_at": 1700000000, "expires_at": 1700000900,
                              "expected_agent_ids": ["hybrid", "vps"]},
                    "local_hybrid_agent_id": "hybrid", "product_file_journal_sha256": "c"*64,
                    "product_identity": [1000, 1000], "live_no_drain_authorized": False,
                    "status": "prepared"}
        options = installed_owner._validate_recovery_report(recovery, tx, now)
        self.assertTrue(options["recover_existing"])
        self.assertEqual(options["expires_at"], 1700000900)
        for bad in ({**recovery, "status": "manual_recovery_required"},
                    {**recovery, "scope": {**recovery["scope"], "expires_at": now}},
                    {**recovery, "scope": {**recovery["scope"], "expected_agent_ids": ["vps"]}},
                    {**recovery, "schema_version": 1},
                    {**recovery, "live_no_drain_authorized": True}):
            with self.assertRaises(installed_owner.InstalledTransactionBlocked):
                installed_owner._validate_recovery_report(bad, tx, now)
        with self.assertRaises(installed_owner.InstalledTransactionBlocked):
            installed_owner.recover(tx)

    def test_installed_restart_selection_and_terminal_receipts_stay_guarded(self):
        from unittest.mock import Mock
        owner = module._load("dsm928_installed_restart_contract_test",
                             "game-uptime-installed-transaction.py")
        self.write("dashboard/workers/worker.py", "x = 1", "x = 2")
        self.write("version", "2.0.133-rc.6", "2.0.133-rc.7")
        impact = module.plan.analyze(self.installed, self.target)
        report = {"release_impact": impact, "operational_release_review": {
            "artifact_origin_verified": True, "target_tree_bound_to_signed_tar": True,
            "verified_archive_sha256": "b"*64}}
        digest, paths, restart = owner._select_candidate(report)
        self.assertEqual(digest, "b"*64)
        self.assertEqual(set(paths), {"dashboard/workers/worker.py", "version"})
        self.assertTrue(restart)
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "preparation_evidence_unavailable"):
            owner._validate_plan(report)
        bad = {**impact, "fixed_file_transaction_plan": {
            **impact["fixed_file_transaction_plan"], "bootstrap_installation_required": True}}
        with self.assertRaises(owner.InstalledTransactionBlocked):
            owner._select_candidate({**report, "release_impact": bad})

        # Pure orchestration fixture: no installed admission, systemd, or game
        # operation is exercised by these mocked callbacks.
        engine = Mock()
        tx = "a" * 32
        scope = {"transaction_id": tx, "all_mutators_fenced": False,
                 "external_jobs_acked": False, "checkpoint": Mock()}
        with self.assertRaises(owner.InstalledTransactionBlocked):
            owner._execute_file_transaction(engine, scope, restart_required=True)
        engine.apply.assert_not_called()
        count = [0]
        def restart_once():
            count[0] += 1
            return {"status": "restart_transition_recorded", "sequence": count[0],
                    "live_no_drain_authorized": False}
        scope.update(all_mutators_fenced=True, external_jobs_acked=True,
                     mark_apply_started=lambda: {"status": "distributed_apply_phase_durable",
                                                 "transaction_id": tx},
                     restart_receipt_count=lambda: count[0],
                     restart_control_plane=restart_once)
        self.assertEqual(owner._execute_file_transaction(engine, scope, restart_required=True),
                         "verified")
        self.assertEqual(count[0], 1)
        engine.rollback.assert_not_called()
        with self.assertRaises(owner.InstalledTransactionBlocked):
            owner._verify_terminal_restart(scope, False, "verified")
        count[0] = 0
        engine.reset_mock()
        engine.verify_terminal.side_effect = [None, RuntimeError("failed verification"), None]
        self.assertEqual(owner._execute_file_transaction(engine, scope, restart_required=True),
                         "rolled_back")
        self.assertEqual(count[0], 2)
        engine.rollback.assert_called_once()
        with self.assertRaises(owner.InstalledTransactionBlocked):
            owner._verify_terminal_restart(scope, True, "verified")

    def test_bootstrap_stages_both_snapshots_without_publishing(self):
        import json
        bootstrap = module._load("dsm928_bootstrap_stage_test",
                                 "game-uptime-bootstrap-stage.py")
        reviewed = self.target
        payload = reviewed / "payload"
        for name in ("update-manager", "agents/linux/runtime", "dashboard", "systemd"):
            (payload / name).mkdir(parents=True)
        (payload / "version").write_text("2.0.133-rc.9\n")
        (reviewed / "reviewed-commit").write_text("a"*40 + "\n")
        for suffix in (".tar.gz", ".manifest.json", ".provenance.json", ".provenance.sig"):
            (reviewed / ("capivara-dsm-2.0.133-rc.9" + suffix)).write_text("fixture")
        for name in bootstrap.MODULES:
            (payload / "agents/linux/runtime" / name).write_text("# " + name)
        (payload / "agents/linux/runtime/console_supervisor.py").write_text("# fixture")
        stage = self.installed / "stage"
        stage.mkdir(mode=0o700)
        result = bootstrap._stage_bundle(reviewed, stage, version="2.0.133-rc.9",
                                         commit="a"*40, digest="b"*64)
        self.assertFalse(result["published"])
        self.assertFalse(result["live_no_drain_authorized"])
        for name in bootstrap.MODULES:
            self.assertEqual((stage / "agent" / name).read_bytes(),
                (stage / "updater/agents/linux/runtime" / name).read_bytes())
        self.assertEqual(json.loads((stage / "supervisor-versions/active-pin.json").read_text()),
                         {"sha256": result["supervisor_sha256"]})
        self.assertEqual((stage / "installed-baseline/payload/version").read_text(),
                         "2.0.133-rc.9\n")
        self.assertFalse((stage / "installed-baseline/local-overrides.json").exists())

    def test_changed_source_cache_is_never_removed_by_transaction(self):
        from pathlib import Path
        engine = module._load("dsm928_cache_guard_test",
                              "game-uptime-file-transaction.py")
        self.write("dashboard/probe.py", "x=1", "x=2")
        source = self.installed / "dashboard/probe.py"
        engine._require_no_source_cache(source)
        cache = source.parent / "__pycache__"
        cache.mkdir()
        entry = cache / "probe.cpython-312.pyc"
        entry.write_bytes(b"unsafe or obsolete")
        with self.assertRaisesRegex(engine.FileTransactionBlocked, "python_cache"):
            engine._require_no_source_cache(source)
        self.assertEqual(entry.read_bytes(), b"unsafe or obsolete")
        entry.unlink()
        cache.rmdir()
        cache.symlink_to(source.parent)
        with self.assertRaisesRegex(engine.FileTransactionBlocked, "cache_directory"):
            engine._require_no_source_cache(source)

    def test_preparation_and_retained_admission_are_distinct(self):
        # Pure validator fixture: a preparation report is not an installed
        # permission, even when the eligibility inputs are complete.
        owner = module._load("dsm928_preparation_boundary_test",
                             "game-uptime-installed-transaction.py")
        from unittest.mock import Mock
        self.write("dashboard/web/style.css", "old", "new")
        report = {
            "release_impact": module.plan.analyze(self.installed, self.target),
            "operational_execution_boundary": {"static_blockers": [],
                                               "blockers": ["operational_guarantees_unverified"]},
            "operational_release_review": {
                "artifact_origin_verified": True, "target_tree_bound_to_signed_tar": True,
                "verified_archive_sha256": "b"*64,
                "maintenance_hold": {"active": False},
                "operational_preparation_blockers": [],
                "operational_guarantees_complete": False,
                "operational_quiescence_acked": False,
                "external_jobs_acked": False,
                "durable_cross_host_recovery_verified": False,
            },
            "no_drain_handoff_witness_verified": True,
            "no_drain_operational_coverage_verified": True,
            "no_drain_compatibility_verified": True,
        }
        self.assertEqual(owner._validate_plan(report),
                         ("b"*64, ["dashboard/web/style.css"], False))
        bad = {**report, "operational_release_review": {
            **report["operational_release_review"],
            "operational_preparation_blockers": ["external_jobs_quiescence_not_integrated"]}}
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "external_jobs_quiescence_not_integrated"):
            owner._validate_plan(bad)
        with self.assertRaises(owner.InstalledTransactionBlocked):
            owner._validate_plan({**report, "no_drain_compatibility_verified": False})
        options = {"transaction_id": "a"*32, "release_sha256": "b"*64,
                   "issued_at": 1700000000, "expires_at": 1700000900,
                   "expected_agent_ids": ["hybrid", "vps"], "local_hybrid_agent_id": "hybrid"}
        checkpoint = Mock()
        scope = {"kind": "DSM928InstalledHostScope",
                 **{key: options[key] for key in ("transaction_id", "release_sha256",
                                                   "issued_at", "expires_at", "local_hybrid_agent_id")},
                 "agent_ids": ["hybrid", "vps"],
                 "controller_registry_inventory_matched": True,
                 "known_database_job_queues_terminal": True,
                 "all_mutators_fenced": False, "external_jobs_acked": False,
                 "checkpoint": checkpoint, "finalize_terminal": Mock()}
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "retained_operational_guarantees_missing"):
            owner._require_retained_admission(scope, options)
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "retained_scope_binding_mismatch"):
            owner._require_retained_admission({**scope, "expires_at": 1700001000}, options)
        checkpoint.assert_not_called()
        retained = {
            **scope, "all_mutators_fenced": True, "remote_agents_acked": True,
            "external_jobs_acked": True,
            "durable_transaction_acknowledgements_verified": True,
        }
        with self.assertRaisesRegex(owner.InstalledTransactionBlocked,
                                    "managed_local_mutator_coverage_unverified"):
            owner._require_retained_admission(retained, options)
        observer = Mock(return_value=())
        owner._require_retained_admission({
            **retained, "managed_mutator_blockers": observer,
        }, options)
        observer.assert_called_once_with()

    def test_local_scope_refuses_to_activate_unfenced_topology_writer(self):
        from unittest.mock import Mock, patch

        lease = module._load("dsm928_host_topology_test", "game-uptime-local-scope-lease.py")
        settled = ("LoadState=loaded\nActiveState=active\nSubState=exited\n"
                   "RemainAfterExit=yes\nNeedDaemonReload=no\n")
        with patch.object(lease.subprocess, "run", return_value=Mock(stdout=settled)):
            lease._check_controller_topology_settled()
        for observation in (
                settled.replace("SubState=exited", "SubState=running"),
                settled.replace("ActiveState=active", "ActiveState=inactive"),
                settled.replace("NeedDaemonReload=no", "NeedDaemonReload=yes")):
            with patch.object(lease.subprocess, "run", return_value=Mock(stdout=observation)):
                with self.assertRaisesRegex(lease.LocalScopeLeaseBlocked,
                                            "unfenced_controller_topology_activation"):
                    lease._check_controller_topology_settled()

    def test_hybrid_mutator_inventory_verifies_sources_and_effective_units(self):
        from unittest.mock import Mock, patch

        lease = module._load("dsm928_hybrid_inventory_test", "game-uptime-local-scope-lease.py")
        snapshot, units = self.target, self.installed / "units"
        installed = self.installed
        units.mkdir()
        for name in lease._PINNED_MUTATORS:
            self.write(name, "audited source", "audited source")
        helper_names = {f"dsm-hybrid-agent-{kind}@.service" for kind in lease._HYBRID_HELPERS}
        topology = "dsm-controller-service-topology.service"
        for unit in helper_names | {topology}:
            (snapshot / "systemd").mkdir(exist_ok=True)
            expected = snapshot / "systemd" / (unit + ".in" if unit in helper_names else unit)
            expected.write_text("[Service]\nType=oneshot\n")
            (units / unit).write_bytes(expected.read_bytes())

        observations = {name: {"start_ticks": 10**16, "pid": 123} for name in lease.WORKERS}
        identity = Mock()
        identity._systemd_status.return_value = {"User": "dsm"}
        identity._workers_identity.return_value = {
            "all_nine_workers_verified": True, "worker_identities": observations,
        }
        extra = ""
        dropin = ""

        def systemctl(*args):
            if args[0] == "list-unit-files":
                return "".join(f"{unit} static\n" for unit in sorted(helper_names)) + extra
            unit = args[1].replace("@dsm928-probe.", "@.")
            return (f"LoadState=loaded\nFragmentPath={units / unit}\nDropInPaths={dropin}\n"
                    "NeedDaemonReload=no\nKillMode=control-group\n")

        read = lease._mutator_bytes
        with patch.object(lease, "_mutator_bytes", side_effect=lambda path, **_: read(path)), \
                patch.object(lease, "_check_hybrid_helper_selectors"):
            lease._check_hybrid_mutators(installed, snapshot, units,
                                         systemctl=systemctl, identity=identity)
            extra = "dsm-hybrid-agent-unknown@.service static\n"
            with self.assertRaisesRegex(lease.LocalScopeLeaseBlocked, "uncovered_installed"):
                lease._check_hybrid_mutators(installed, snapshot, units,
                                             systemctl=systemctl, identity=identity)
            extra = ""
            dropin = "/etc/systemd/system/override.conf"
            with self.assertRaisesRegex(lease.LocalScopeLeaseBlocked, "unit_unverified"):
                lease._check_hybrid_mutators(installed, snapshot, units,
                                             systemctl=systemctl, identity=identity)
            dropin = ""
            (installed / lease._PINNED_MUTATORS[0]).write_text("unreviewed launcher")
            with self.assertRaisesRegex(lease.LocalScopeLeaseBlocked, "source_changed"):
                lease._check_hybrid_mutators(installed, snapshot, units,
                                             systemctl=systemctl, identity=identity)

    def test_read_only_lock_witness_ignores_occupancy_but_rejects_inode_drift(self):
        review = module._load("dsm928_lock_snapshot_test",
                              "game-uptime-operational-release-review.py")
        witness = {
            "status": "incomplete_live_admission_evidence",
            "controller_agent_http": {"path": "/controller", "status": "lock_free_not_ack",
                                     "inode_identity": (1, 42)},
            "workers": {"worker": {"path": "/worker", "status": "in_flight_or_fenced",
                                   "inode_identity": (1, 43)}},
        }
        original = review._local_fence_identities(witness)
        witness["controller_agent_http"]["status"] = "in_flight_or_fenced"
        self.assertEqual(review._local_fence_identities(witness), original)
        witness["workers"]["worker"]["inode_identity"] = (1, 44)
        self.assertNotEqual(review._local_fence_identities(witness), original)
        witness["workers"]["worker"]["status"] = "unverified"
        self.assertIsNone(review._local_fence_identities(witness))

    def test_root_reviewed_inputs_bind_inventory_and_contracts_to_archive(self):
        import hashlib
        import json
        import os

        if os.geteuid() != 0:
            self.skipTest("requires disposable root ownership")
        reviewer = module._load("dsm928_operational_inputs_test",
                                "game-uptime-operational-release-review.py")
        self.write("version", "2.0.998", "2.0.999")
        folder = self.target / "reviewed-release"
        folder.mkdir()
        (self.target / "supervisor-versions").mkdir()
        contract = {field: "v1" for field in module.compatibility.CONTRACT_FIELDS}
        source = "WIRE_CONTRACT = " + repr(contract) + "\n"
        for relative in ("dashboard/game_uptime_heartbeat_compat.py",
                         "agents/linux/runtime/game_uptime_agent_wire.py"):
            self.write(relative, source, source)
        record = {
            "schema_version": 1, "release_sha256": "b" * 64,
            "installed_version": "2.0.998",
            "controller_contract": contract, "agent_contract": contract,
            "expected_active_units": self.units,
            "supervisor_expected_sha256": "c" * 64,
        }
        path = folder / "operational-inputs.json"
        raw = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
        path.write_bytes(raw)
        proof = {"artifact_origin_verified": True,
                 "target_tree_bound_to_signed_tar": True,
                 "verified_archive_sha256": record["release_sha256"]}
        inputs, digest = reviewer.read_operational_inputs(
            self.installed, self.target, proof, review_dir=folder)
        self.assertEqual(inputs["expected_active_units"], self.units)
        self.assertEqual(inputs["controller_contract"], contract)
        self.assertEqual(inputs["agent_contract"], contract)
        self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
        with self.assertRaisesRegex(reviewer.OperationalReviewBlocked, "binding_invalid"):
            reviewer.read_operational_inputs(self.installed, self.target, {
                **proof, "verified_archive_sha256": "d" * 64,
            }, review_dir=folder)
        controller = self.target / "dashboard/game_uptime_heartbeat_compat.py"
        controller.write_text("WIRE_CONTRACT = {'protocol': 'unreviewed'}\n")
        with self.assertRaisesRegex(reviewer.OperationalReviewBlocked, "wire_contract_mismatch"):
            reviewer.read_operational_inputs(self.installed, self.target, proof, review_dir=folder)
        path.chmod(0o666)
        with self.assertRaisesRegex(reviewer.OperationalReviewBlocked, "untrusted"):
            reviewer.read_operational_inputs(self.installed, self.target, proof, review_dir=folder)

    def test_bad_inventory_fails_closed(self):
        self.write("dashboard/web/style.css","old","new")
        state=module.preflight(self.installed,self.target,list_units=lambda:["invalid.service"])
        self.assertEqual(state["classification"],"blocked")
        self.assertTrue(state["requires_game_drain"])
        self.assertFalse(state["live_no_drain_authorized"])
        self.assertEqual(state["planned_game_actions"],[])

    def test_symlink_fails_closed(self):
        (self.target/"escape").symlink_to(self.installed)
        state=self.result()
        self.assertEqual(state["classification"],"blocked")
        self.assertTrue(state["requires_game_drain"])

    def test_zero_active_units_still_never_authorizes_no_drain(self):
        self.write("dashboard/web/style.css","old","new")
        state=module.preflight(self.installed,self.target,list_units=lambda: [],
                               inspect=self.inspect)
        self.assertEqual(state["classification"],"review_only")
        self.assertFalse(state["live_no_drain_authorized"])
        self.assertEqual(state["units"],[])


    def test_preflight_embeds_fail_closed_compatibility_gate(self):
        self.write("dashboard/web/style.css", "old", "new")
        state = self.result()
        self.assertFalse(state["no_drain_compatibility_verified"])
        self.assertIn("controller_agent_contract_missing", state["compatibility_gate"]["blockers"])
        self.assertFalse(any(row["no_drain_compatibility_verified"] for row in state["units"]))
        self.assertFalse(state["live_no_drain_authorized"])

    def test_matching_contract_requires_verified_systemd_pin_not_boolean(self):
        self.write("dashboard/web/style.css", "old", "new")
        for root in (self.installed, self.target):
            supervisor = root / module.compatibility.SUPERVISOR_RELATIVE
            supervisor.parent.mkdir(parents=True, exist_ok=True)
            supervisor.write_text("same supervisor")
        contract = {"protocol": "v1", "schema": "22",
                    "controller_api": "v2", "agent_api": "v2"}
        versions = self.installed.parent / "versions"
        versions.mkdir()
        digest = hashlib.sha256(b"pinned fixture").hexdigest()
        pinned = versions / ("console-supervisor-" + digest + ".py")
        pinned.write_bytes(b"pinned fixture")
        pinned.chmod(0o444)
        def observed(unit):
            if "minecraft" not in unit:
                return {"main_pid": 12345, "start_stamp": 666}
            return {"main_pid": 54321, "start_stamp": 777,
                    "exec": "path=/usr/bin/python3 ; argv[]=/usr/bin/python3 " +
                            str(pinned) + " --socket /tmp/fixture.sock -- /usr/bin/sleep 15 ;",
                    "fragment": "/etc/systemd/system/" + unit}
        kwargs = dict(list_units=lambda: self.units, inspect=observed,
                      controller_contract=contract, agent_contract=contract)
        blocked = module.preflight(self.installed, self.target, **kwargs,
                                   supervisor_pinned=True)
        self.assertFalse(blocked["no_drain_compatibility_verified"])
        self.assertIn("pinned_supervisor_evidence_missing",
                      blocked["supervisor_pin_evidence"]["blockers"])
        candidate = module.preflight(
            self.installed, self.target, **kwargs,
            supervisor_versions_dir=versions, supervisor_expected_sha256=digest)
        self.assertTrue(candidate["supervisor_pin_evidence"]["verified"])
        self.assertTrue(candidate["no_drain_compatibility_verified"])
        self.assertFalse(candidate["live_no_drain_authorized"])
        self.assertTrue(candidate["current_updater_drains_active_games"])

    def test_pid_change_between_inventory_and_supervisor_inspection_blocks(self):
        self.write("dashboard/web/style.css", "old", "new")
        versions = self.installed.parent / "versions"
        versions.mkdir()
        digest = hashlib.sha256(b"supervisor").hexdigest()
        path = versions / ("console-supervisor-" + digest + ".py")
        path.write_bytes(b"supervisor")
        path.chmod(0o444)
        for root in (self.installed, self.target):
            source = root / module.compatibility.SUPERVISOR_RELATIVE
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("supervisor")
        calls = {"minecraft": 0}
        def observed(unit):
            if "minecraft" not in unit:
                return {"main_pid": 12345, "start_stamp": 666}
            calls["minecraft"] += 1
            return {"main_pid": 532 if calls["minecraft"] == 1 else 533,
                    "start_stamp": 777,
                    "exec": "path=/usr/bin/python3 ; argv[]=/usr/bin/python3 " +
                            str(path) + " --socket /tmp/test.sock -- /usr/bin/sleep 15 ;",
                    "fragment": "/etc/systemd/system/" + unit}
        contract = {"protocol": "v1", "schema": "22",
                    "controller_api": "v2", "agent_api": "v2"}
        result = module.preflight(
            self.installed, self.target, list_units=lambda: self.units, inspect=observed,
            controller_contract=contract, agent_contract=contract,
            supervisor_versions_dir=versions, supervisor_expected_sha256=digest)
        self.assertFalse(result["supervisor_pin_evidence"]["verified"])
        self.assertTrue(any("process identity changed" in blocker
                            for blocker in result["supervisor_pin_evidence"]["blockers"]))
        self.assertFalse(result["no_drain_compatibility_verified"])
        self.assertFalse(result["live_no_drain_authorized"])


    def test_operational_coverage_never_accepts_stopped_minecraft(self):
        self.write("dashboard/web/style.css", "old", "new")
        actual = [unit for unit in self.units if "dayz" in unit]
        result = module.preflight(
            self.installed, self.target,
            list_units=lambda: actual,
            inspect=lambda unit: {"main_pid": 3456, "start_stamp": 7890},
            expected_active_units=self.units,
        )
        self.assertFalse(result["no_drain_operational_coverage_verified"])
        self.assertEqual(
            result["operational_coverage"]["missing_active_units"],
            [next(unit for unit in self.units if "minecraft" in unit)],
        )
        self.assertFalse(result["live_no_drain_authorized"])

    def test_operational_coverage_requires_explicit_full_active_baseline(self):
        self.write("dashboard/web/style.css", "old", "new")
        inspect = lambda unit: {"main_pid": 3456 if "dayz" in unit else 4567,
                                "start_stamp": 7890 if "dayz" in unit else 8901}
        unknown = module.preflight(
            self.installed, self.target, list_units=lambda: self.units,
            inspect=inspect,
        )
        self.assertFalse(unknown["no_drain_operational_coverage_verified"])
        confirmed = module.preflight(
            self.installed, self.target, list_units=lambda: self.units,
            inspect=inspect, expected_active_units=self.units,
        )
        self.assertTrue(confirmed["no_drain_operational_coverage_verified"])
        self.assertFalse(confirmed["live_no_drain_authorized"])
        self.assertTrue(confirmed["current_updater_drains_active_games"])


    def test_operational_coverage_accepts_exact_host_local_inventory(self):
        self.write("dashboard/web/style.css", "old", "new")
        for units in ([u for u in self.units if "minecraft" in u],
                      [u for u in self.units if "dayz" in u], []):
            with self.subTest(units=units):
                result = module.preflight(
                    self.installed, self.target, list_units=lambda: units,
                    inspect=lambda unit: {"main_pid": 3456, "start_stamp": 7890},
                    expected_active_units=units,
                )
                self.assertTrue(result["no_drain_operational_coverage_verified"])
                self.assertFalse(result["live_no_drain_authorized"])
        # A remote game is not a substitute for a missing declared local unit.
        missing = module.preflight(
            self.installed, self.target, list_units=lambda: [],
            inspect=lambda unit: {"main_pid": 3456, "start_stamp": 7890},
            expected_active_units=[self.units[0]],
        )
        self.assertFalse(missing["no_drain_operational_coverage_verified"])
        self.assertEqual(missing["operational_coverage"]["missing_active_units"],
                         [self.units[0]])

    def test_full_systemd_pid_and_unit_digest_witness_passes_two_points(self):
        self.write("dashboard/web/style.css", "old", "new")
        digest = "a" * 64
        calls = []
        def inspect(unit):
            calls.append(unit)
            return {"main_pid": 1234 if "dayz" in unit else 5678,
                    "start_stamp": 222 if "dayz" in unit else 333,
                    "unit_config_sha256": digest}
        result = module.preflight(
            self.installed, self.target,
            list_units=lambda: self.units, inspect=inspect,
            expected_active_units=self.units)
        self.assertTrue(result["handoff_witness"]["verified_for_disposable_rehearsal"])
        self.assertEqual(result["handoff_witness"]["active_units_witnessed"], 2)
        self.assertEqual(len(calls), 4, "inspect once during inventory and again at handoff")
        self.assertFalse(result["no_drain_disposable_rehearsal_candidate"],
                         "missing authenticated contracts and supervisor evidence")
        self.assertFalse(result["live_no_drain_authorized"])

    def test_pid_change_at_handoff_blocks_even_when_initial_sample_verified(self):
        self.write("dashboard/web/style.css", "old", "new")
        calls = {}
        def inspect(unit):
            calls[unit] = calls.get(unit, 0) + 1
            return {"main_pid": (99999 if calls[unit] > 1 and "dayz" in unit
                                 else 12345),
                    "start_stamp": 444,
                    "unit_config_sha256": "b" * 64}
        result = module.preflight(
            self.installed, self.target,
            list_units=lambda: self.units, inspect=inspect,
            expected_active_units=self.units)
        self.assertFalse(result["no_drain_handoff_witness_verified"])
        self.assertIn("active_game_pid_or_unit_witness_changed",
                      result["handoff_witness"]["blockers"])
        self.assertFalse(result["no_drain_disposable_rehearsal_candidate"])
        self.assertFalse(result["live_no_drain_authorized"])

    def test_new_game_started_between_inventory_and_handoff_blocks(self):
        self.write("dashboard/web/style.css", "old", "new")
        calls = [0]
        def list_units():
            calls[0] += 1
            return self.units if calls[0] == 1 else self.units + [
                "capivara-instance-dayz-999.service"]
        result = module.preflight(
            self.installed, self.target, list_units=list_units,
            inspect=lambda unit: {"main_pid": 12345, "start_stamp": 555,
                                  "unit_config_sha256": "c" * 64},
            expected_active_units=self.units)
        self.assertFalse(result["no_drain_handoff_witness_verified"])
        self.assertIn("active_game_unit_set_changed", result["handoff_witness"]["blockers"])
        self.assertFalse(result["live_no_drain_authorized"])

    def test_missing_full_unit_digest_cannot_qualify_as_pid_witness(self):
        self.write("dashboard/web/style.css", "old", "new")
        result = module.preflight(
            self.installed, self.target,
            list_units=lambda: self.units,
            inspect=lambda unit: {"main_pid": 12345, "start_stamp": 555},
            expected_active_units=self.units)
        self.assertFalse(result["no_drain_handoff_witness_verified"])
        self.assertIn("initial_game_unit_witness_missing",
                      result["handoff_witness"]["blockers"])


    def test_handoff_exposes_only_normalized_process_witnesses(self):
        self.write("dashboard/web/style.css", "old", "new")
        result = module.preflight(
            self.installed, self.target,
            list_units=lambda: self.units,
            inspect=lambda unit: {"main_pid": 111 if "dayz" in unit else 222,
                                  "start_stamp": 888, "unit_config_sha256": "a" * 64},
            expected_active_units=self.units)
        witness = result["handoff_witness"]
        self.assertTrue(witness["verified_for_disposable_rehearsal"])
        self.assertEqual(len(witness["original_units"]), 2)
        self.assertEqual(set(witness["original_units"][0]), {
            "unit", "pid", "started", "state", "unit_config_sha256"})
        self.assertFalse(result["live_no_drain_authorized"])



    def test_advisory_change_tier_never_changes_actual_stop_actions(self):
        self.write("dashboard/workers/worker.py", "old", "new")
        result = self.result()
        self.assertEqual(result["proposed_no_drain_change_tier"],
                         "control_plane_restart_candidate")
        self.assertFalse(result["proposed_no_drain_live_authorized"])
        self.assertTrue(result["current_updater_drains_active_games"])
        self.assertTrue(all(x["action"] == "stop_and_restart"
                            for x in result["planned_game_actions"]))
        self.assertFalse(result["no_drain_disposable_rehearsal_candidate"])

        # Installed caches and umask-induced mode drift must be visible
        # separately from real content changes, without weakening admission.
        self.write("dashboard/web/mode-only.css", "same", "same")
        (self.installed / "dashboard/web/mode-only.css").chmod(0o644)
        (self.target / "dashboard/web/mode-only.css").chmod(0o600)
        cache = self.installed / "dashboard/__pycache__/worker.cpython-312.pyc"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"generated-cache")
        report = module.plan.analyze(self.installed, self.target)
        counts = report["difference_counts"]
        self.assertGreaterEqual(counts["mode_only"], 1)
        self.assertGreaterEqual(counts["content_changed"], 1)
        self.assertGreaterEqual(counts["removed"], 1)
        self.assertEqual(counts["python_cache_paths"], 1)
        self.assertEqual(sum(counts[k] for k in ("added", "removed", "content_changed", "mode_only")),
                         report["changed_count"])
        self.assertTrue(report["requires_game_drain"])
        self.assertFalse(report["live_no_drain_authorized"])


    def test_operator_signed_release_review_is_read_only_and_never_authorizes(self):
        """The actual no-drain-report entrypoint must expose missing live proof."""
        import io
        import json
        import sys
        from contextlib import redirect_stdout
        from unittest.mock import patch

        review = module._load(
            "dsm928_operational_review_direct",
            "game-uptime-operational-release-review.py",
        )
        # An untrusted key/review directory can never replace the fixed
        # root-controlled production source, even if the directory exists.
        spoofed = self.installed.parent / "operator-signature"
        spoofed.mkdir()
        forged = review.evaluate(self.target, review_dir=spoofed)
        self.assertFalse(forged["artifact_origin_verified"])
        self.assertFalse(forged["target_tree_bound_to_signed_tar"])
        self.assertFalse(forged["live_no_drain_authorized"])
        self.assertTrue(any("production_trust_path_is_fixed" in b
                            for b in forged["blockers"]))

        fake_preflight = {
            "kind": "CapivaraDSMNoDrainPreflight",
            "classification": "review_only",
            "current_updater_drains_active_games": True,
            "live_no_drain_authorized": False,
        }
        output = io.StringIO()
        with (patch.object(module, "preflight", return_value=fake_preflight),
              patch.object(sys, "argv", [
                  "game-uptime-preflight.py", str(self.installed), str(self.target),
              ]),
              redirect_stdout(output)):
            returncode = module.main()
        self.assertEqual(returncode, 0, "read-only report retains legacy exit behavior")
        evidence = json.loads(output.getvalue())
        verified = evidence["operational_release_review"]
        self.assertFalse(verified["artifact_origin_verified"])
        self.assertFalse(verified["operational_quiescence_acked"])
        self.assertFalse(verified["external_jobs_acked"])
        self.assertFalse(verified["durable_cross_host_recovery_verified"])
        self.assertFalse(verified["live_no_drain_authorized"])
        # Real local lock inodes are inspected, rather than accepting
        # self-declared "idle" booleans or synthetic remote ACKs.
        local_fences = verified["local_kernel_fences"]
        self.assertEqual(local_fences["status"],
                         "incomplete_live_admission_evidence")
        self.assertEqual(local_fences["observed_worker_count"], 9)
        self.assertEqual(len(local_fences["workers"]), 9)
        self.assertFalse(local_fences["controller_http_acked"])
        self.assertFalse(local_fences["workers_acked"])
        self.assertFalse(local_fences["external_jobs_acked"])
        self.assertFalse(local_fences["remote_agents_acked"])
        self.assertFalse(local_fences["live_no_drain_authorized"])
        identity = verified["daemon_process_identity"]
        self.assertEqual(identity["status"], "read_only_partial_daemon_identity")
        self.assertFalse(identity["controller_mutations_acked"])
        self.assertFalse(identity["worker_cycles_acked"])
        self.assertFalse(identity["remote_agents_acked"])
        self.assertFalse(identity["external_jobs_acked"])
        self.assertFalse(identity["live_no_drain_authorized"])
        self.assertIn("updater_no_drain_production_entrypoint_not_authorized",
                      verified["blockers"])
        self.assertTrue(evidence["current_updater_drains_active_games"])


    def test_controller_daemon_identity_requires_stable_pid_and_flock_optin(self):
        """Pure identity contract; no real systemd mutation or mock ACKs."""
        from unittest.mock import patch
        probe = module._load(
            "dsm928_daemon_identity_strict_contract",
            "game-uptime-live-daemon-identity.py",
        )
        unit = {
            "ActiveState": "active", "SubState": "running",
            "MainPID": "4821", "User": "capivara",
            "ControlGroup": "/system.slice/dsm-dashboard.service",
        }
        process = {
            "pid": 4821, "start_ticks": 1777, "uid": 1001,
            "argv": ("python3", "/opt/dsm/dashboard/server_part22.py"),
            "cgroup": unit["ControlGroup"], "flock_opted_in": True,
        }
        self.assertTrue(probe.verify_controller_snapshot(
            unit, dict(unit), process, dict(process), expected_uid=1001))
        self.assertFalse(probe.verify_controller_snapshot(
            unit, unit, {**process, "flock_opted_in": False},
            {**process, "flock_opted_in": False}, expected_uid=1001))
        for altered in (
            {**process, "pid": 4822},
            {**process, "start_ticks": 0},
            {**process, "uid": 0},
            {**process, "argv": ("python3", "/tmp/server_part22.py")},
            {**process, "cgroup": "/system.slice/other.service"},
        ):
            with self.subTest(mutation=altered):
                with self.assertRaises(ValueError):
                    probe.verify_controller_snapshot(
                        unit, unit, altered, altered, expected_uid=1001)
        with self.assertRaises(ValueError):
            probe.verify_controller_snapshot(
                unit, unit, process, {**process, "start_ticks": 1778},
                expected_uid=1001)
        with self.assertRaises(ValueError):
            probe.verify_controller_snapshot(
                unit, {**unit, "MainPID": "4822"}, process, process,
                expected_uid=1001)


    def test_worker_daemon_comparison_preserves_process_witness(self):
        """A new PID/start tick with the same nine-worker count must block."""
        from unittest.mock import patch
        from types import SimpleNamespace
        import sys
        from copy import deepcopy
        probe = module._load(
            "dsm928_worker_daemon_witness_contract",
            "game-uptime-live-daemon-identity.py",
        )
        names = (
            "scheduler_worker", "automation_worker", "content_update_worker",
            "maintenance_worker", "observability_retention_worker",
            "content_upload_retention_worker", "database_intelligence_worker",
            "hybrid_agent_worker", "hybrid_customer_workspace_worker",
        )
        witness = {
            "status": "local_identity_verified_only",
            "supervisor_verified": True, "workers_verified": True,
            "supervisor": {"pid": 100, "start_ticks": 200, "uid": 1001},
            "workers": {
                name: {"pid": 101 + i, "start_ticks": 201 + i,
                       "lock_status": "unverified"}
                for i, name in enumerate(names)
            },
        }
        fake = SimpleNamespace(inspect=lambda **kwargs: deepcopy(witness))
        with patch.dict(sys.modules, {"worker_identity_diagnostic": fake}):
            before = probe._workers_identity()
            controller = {"identity_verified": True, "pid": 42}
            def sample(group):
                return {"controller": controller, "worker_group": group,
                        "live_no_drain_authorized": False}
            self.assertTrue(before["all_nine_workers_verified"])
            self.assertEqual(len(before["worker_identities"]), 9)
            stable = probe.compare_installed_daemon_observations(
                sample(before), sample(probe._workers_identity()))
            self.assertTrue(stable["identity_snapshots_stable"])
            self.assertFalse(stable["live_no_drain_authorized"])
            witness["workers"]["scheduler_worker"]["lock_status"] = "busy"
            self.assertEqual(before, probe._workers_identity())
            witness["workers"]["scheduler_worker"]["start_ticks"] += 1
            changed = probe.compare_installed_daemon_observations(
                sample(before), sample(probe._workers_identity()))
            self.assertFalse(changed["identity_snapshots_stable"])
            self.assertIn("worker_group_identity_changed", changed["blockers"])
            witness["supervisor"]["pid"] = 999
            self.assertNotEqual(before, probe._workers_identity())
            missing = {k: v for k, v in before.items()
                       if k != "worker_identities"}
            blocked = probe.compare_installed_daemon_observations(
                sample(missing), sample(missing))
            self.assertFalse(blocked["identity_snapshots_stable"])
            self.assertFalse(blocked["live_no_drain_authorized"])



class RecoveryInspectionTest(unittest.TestCase):
    """Local historical diagnosis never opens a retained recovery scope."""

    def setUp(self):
        import copy
        self.copy = copy.deepcopy
        spec = importlib.util.spec_from_loader("dsm928_inspection_owner",
            SourceFileLoader("dsm928_inspection_owner",
                             str(ROOT / "update-manager/game-uptime-installed-transaction.py")))
        self.owner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.owner)
        self.tx, self.digest, self.boot = "a"*32, "b"*64, "11111111-1111-1111-1111-111111111111"
        self.scope = {"transaction_id": self.tx, "release_sha256": self.digest,
                      "issued_at": 1000, "expires_at": 1900, "expected_agent_ids": ["hybrid", "vps"]}
        self.binding = {k: self.scope[k] for k in ("transaction_id", "release_sha256", "issued_at", "expires_at")}
        self.admission = {"kind": "DSM928InstalledAdmission", "schema_version": 1,
                          "scope": self.scope, "local_hybrid_agent_id": "hybrid",
                          "product_identity": [1000, 1000], "product_file_journal_sha256": None,
                          "planned_paths": ["version"], "restart_required": False,
                          "live_no_drain_authorized": False}
        self.distributed = {"kind": "DSM928DistributedTransaction", "schema_version": 1,
                            **self.binding, "participant_agent_ids": ["hybrid", "vps"],
                            "local_hybrid_agent_id": "hybrid", "standalone_agent_ids": ["vps"],
                            "live_no_drain_authorized": False}
        self.phase = {"kind": "DSM928DistributedPhase", "schema_version": 1,
                      "transaction_id": self.tx, "release_sha256": self.digest,
                      "participant_agent_ids": ["hybrid", "vps"], "live_no_drain_authorized": False}
        self.report = {"kind": "DSM928InstalledUptimeTransaction", "schema_version": 2,
                       "scope": self.scope, "local_hybrid_agent_id": "hybrid",
                       "product_identity": [1000, 1000], "product_file_journal_sha256": "c"*64,
                       "recovery_mode": "product_transaction", "status": "prepared",
                       "live_no_drain_authorized": False}
        self.records = {key: None for key in ("admission", "report", "distributed", "prepared",
                                              "apply", "game_witness", "archive", "pending",
                                              "hold", "binding", "inventory")}
        self.records["quiescence_receipts"] = {"hybrid": None, "vps": None}
        self.put("admission", self.admission)

    def put(self, key, value):
        import json
        value = self.copy(value)
        raw = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
        self.records[key] = (value, hashlib.sha256(raw).hexdigest())

    def prepared(self):
        self.put("distributed", self.distributed)
        self.put("prepared", {**self.phase, "phase": "prepared"})
        self.put("report", self.report)
        self.put("game_witness", {"kind": "DSM928InstalledGameIdentityWitness", "schema_version": 1,
                                 "transaction_id": self.tx, "release_sha256": self.digest,
                                 "agent_id": "hybrid", "snapshot": {"boot_id": self.boot, "units": []},
                                 "live_no_drain_authorized": False})
        clock = {k: self.scope[k] for k in ("transaction_id", "issued_at", "expires_at")}
        self.put("pending", {"kind": "CapivaraDSMNoDrainPendingJournal", "schema_version": 1,
                             **clock, "state": "prepared_requires_distributed_fence",
                             "live_no_drain_authorized": False})
        self.put("hold", {"kind": "CapivaraDSMNoDrainMaintenanceHold", "schema_version": 1, **clock})
        self.put("binding", {"kind": "CapivaraDSMNoDrainReleaseBinding", "schema_version": 1,
                             **self.binding, "scope": "root_pinned_release_identity_only",
                             "live_no_drain_authorized": False})
        self.put("inventory", {"kind": "DSM928OperatorAgentInventory", "schema_version": 1,
                               **self.binding, "agent_ids": ["hybrid", "vps"]})

    def inspect(self, now=1500, boot=None):
        before = self.copy(self.records)
        result = self.owner._classify_recovery_evidence(self.tx, self.records, now=now, boot_id=boot or self.boot)
        self.assertEqual(before, self.records)
        for field in ("recovery_authorized", "live_no_drain_authorized", "lease_renewed",
                      "hold_release_performed", "remote_release_verified"):
            self.assertIs(result[field], False)
        self.assertIn("remote_participant_state_not_verified", result["blockers"])
        return result

    def test_admission_registered_then_partial_prepare(self):
        self.assertEqual(self.inspect()["phase"], "admission_registered")
        self.put("distributed", self.distributed)
        self.assertEqual(self.inspect()["phase"], "partial_prepare")

    def test_original_window_remains_inspection_only(self):
        self.prepared()
        result = self.inspect()
        self.assertEqual((result["phase"], result["lease_state"], result["boot_state"]),
                         ("prepared", "original_window_open", "same_boot"))
        self.assertEqual(result["local_inventory_state"], "matched")
        self.assertEqual(result["expected_agent_count"], 2)
        self.assertTrue(self.owner._validate_recovery_report(self.report, self.tx, 1500)["recover_existing"])

    def test_expired_after_reboot_retains_original_binding_without_unlock(self):
        self.prepared()
        self.records["hold"] = None
        self.put("apply", {**self.phase, "phase": "apply_started"})
        result = self.inspect(now=1900, boot="22222222-2222-2222-2222-222222222222")
        self.assertEqual((result["lease_state"], result["boot_state"], result["phase"]),
                         ("expired", "boot_changed", "apply_started"))
        self.assertEqual(result["local_pending_state"], "matched")
        self.assertEqual(result["local_hold_state"], "missing")
        self.assertEqual(result["release_sha256"], self.digest)
        with self.assertRaises(self.owner.InstalledTransactionBlocked):
            self.owner._validate_recovery_report(self.report, self.tx, 1900)

    def test_manual_status_and_missing_product_journal_are_reported_not_recovered(self):
        self.prepared()
        self.put("apply", {**self.phase, "phase": "apply_started"})
        self.put("report", {**self.report, "status": "manual_recovery_required"})
        self.assertIn("product_manual_recovery_required", self.inspect()["blockers"])
        with self.assertRaises(self.owner.InstalledTransactionBlocked):
            self.owner._validate_recovery_report(self.records["report"][0], self.tx, 1500)
        self.records["report"] = None
        self.assertIn("apply_marker_without_product_journal", self.inspect()["blockers"])

    def product_journal(self, **updates):
        journal = {"kind": "DSM928ProductFileTransaction", "schema_version": 1,
                   "transaction_id": self.tx, "release_sha256": self.digest,
                   "product_identity": [1000, 1000], "installed_execution": True,
                   "live_no_drain_authorized": False,
                   "entries": [{"path": "version", "before": {}, "after": {}}]}
        journal.update(updates)
        import json
        raw = (json.dumps(journal, sort_keys=True, separators=(",", ":")) + "\n").encode()
        return journal, hashlib.sha256(raw).hexdigest()

    def test_product_journal_binding_distinguishes_crash_windows(self):
        inspect = self.owner._inspect_product_journal_binding
        product = self.product_journal()
        self.assertEqual(inspect(self.records, None), "not_observed")
        self.assertEqual(inspect(self.records, product), "admission_match_report_missing")
        self.prepared()
        self.assertEqual(inspect(self.records, None), "missing_for_report")
        self.assertEqual(inspect(self.records, product), "report_digest_conflict")
        self.put("report", {**self.report, "product_file_journal_sha256": product[1]})
        self.assertEqual(inspect(self.records, product), "report_digest_matched")

    def test_product_journal_conflicting_identity_plan_and_admission_only(self):
        inspect = self.owner._inspect_product_journal_binding
        self.prepared()
        self.assertEqual(inspect(self.records, self.product_journal(transaction_id="f"*32)),
                         "admission_binding_conflict")
        self.assertEqual(inspect(self.records, self.product_journal(installed_execution=False)),
                         "admission_binding_conflict")
        entry = {"path": "dashboard/web/other.css", "before": {}, "after": {}}
        self.assertEqual(inspect(self.records, self.product_journal(entries=[entry])),
                         "admission_plan_conflict")
        self.put("report", {**self.report, "recovery_mode": "admission_only"})
        self.assertEqual(inspect(self.records, self.product_journal()),
                         "admission_only_with_product_journal")

    def test_inspection_reads_product_twice_and_never_emits_contents(self):
        from unittest.mock import patch
        self.prepared()
        product = self.product_journal(entries=[{
            "path": "version", "before": {"bytes": "private-before"},
            "after": {"bytes": "private-after"}}])
        self.put("report", {**self.report, "product_file_journal_sha256": product[1]})
        with (patch.object(self.owner, "_require_trusted_snapshot_code"),
              patch.object(self.owner, "_recovery_readers",
                           return_value=(None, lambda: self.copy(self.records), lambda: self.boot)),
              patch.object(self.owner, "_read_inspection_json", side_effect=[product, product]) as read):
            result = self.owner.inspect_recovery(self.tx)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(result["product_journal_binding_state"], "report_digest_matched")
        self.assertEqual(result["product_journal_sha256_observed"], product[1])
        self.assertNotIn("private-before", str(result))
        self.assertNotIn("private-after", str(result))
        self.assertFalse(result["recovery_authorized"])
        with (patch.object(self.owner, "_require_trusted_snapshot_code"),
              patch.object(self.owner, "_recovery_readers",
                           return_value=(None, lambda: self.copy(self.records), lambda: self.boot)),
              patch.object(self.owner, "_read_inspection_json", side_effect=[product, None])):
            with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked,
                                        "evidence_changed_during_observation"):
                self.owner.inspect_recovery(self.tx)

    def test_binding_mismatch_and_apply_without_prepare_rejected(self):
        self.prepared()
        self.put("report", {**self.report, "scope": {**self.scope, "release_sha256": "f"*64}})
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "product_journal_binding_mismatch"):
            self.inspect()
        self.put("report", self.report)
        self.put("apply", {**self.phase, "phase": "apply_started"})
        self.records["prepared"] = None
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "apply_without_prepare"):
            self.inspect()
        self.put("prepared", {**self.phase, "phase": "prepared"})
        self.put("inventory", {**self.records["inventory"][0], "agent_ids": ["hybrid"]})
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "inventory_binding_mismatch"):
            self.inspect()

    def test_terminal_archive_with_remaining_sentinel_requires_reconciliation(self):
        self.prepared()
        self.put("apply", {**self.phase, "phase": "apply_started"})
        self.put("report", {**self.report, "status": "verified"})
        import json
        evidence = {}
        for filename, key in (("no-drain-maintenance.json", "hold"), ("no-drain-pending.json", "pending"),
                              ("no-drain-release-binding.json", "binding"), ("no-drain-agent-inventory.json", "inventory")):
            body, digest = self.records[key]
            evidence[filename] = {"content": json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n",
                                  "sha256": digest}
        self.put("archive", {"kind": "DSM928ArchivedInstalledHold", "schema_version": 1,
                             "transaction_id": self.tx, "outcome": "verified",
                             "journal_sha256": self.records["report"][1], "evidence": evidence,
                             "live_no_drain_authorized": False})
        result = self.inspect()
        self.assertEqual(result["phase"], "terminal_journal_recorded")
        self.assertTrue(result["local_archive_observed"])
        self.assertIn("local_archive_with_remaining_sentinel", result["blockers"])
        self.assertIn("terminal_release_requires_participant_reconciliation", result["blockers"])
        correct_archive = self.copy(self.records["archive"][0])
        self.put("archive", {**correct_archive, "evidence": {}})
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "archive_evidence_incomplete"):
            self.inspect()
        self.put("archive", {**correct_archive, "journal_sha256": "e"*64})
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "archive_binding_mismatch"):
            self.inspect()

    def receipt(self, agent, *, recovery=False):
        import json
        if agent == "hybrid":
            body = {"kind": "DSM928ControllerQuiescenceAck", "schema_version": 1,
                    **self.binding, "local_hybrid_agent_id": agent,
                    "expected_agent_ids": self.scope["expected_agent_ids"],
                    "controller_registry_inventory_matched": True,
                    "controller_worker_flocks_retained": True,
                    "managed_mutator_coverage_clear": True, "managed_systemd_work_quiescent": True,
                    "live_no_drain_authorized": False}
        else:
            ack = {"kind": "DSM928AgentQuiescenceAck", "schema_version": 1,
                   **self.binding, "agent_id": agent, "expected_agent_ids": self.scope["expected_agent_ids"],
                   "cooperating_local_lock_families_retained": 2, "persistent_hold_prepared": True,
                   "managed_systemd_work_quiescent": True, "managed_cron_inventory_clear": True,
                   "live_no_drain_authorized": False}
            digest = hashlib.sha256((json.dumps(ack, sort_keys=True, separators=(",", ":"))+"\n").encode()).hexdigest()
            body = {"kind": "DSM928ControllerReceivedAgentAck", "schema_version": 1,
                    **self.binding, "agent_id": agent, "recovery_scope": recovery,
                    "ack": {**ack, "sha256": digest}, "live_no_drain_authorized": False}
        return body, hashlib.sha256((json.dumps(body, sort_keys=True, separators=(",", ":"))+"\n").encode()).hexdigest()

    def test_historical_received_ack_is_not_current_remote_evidence(self):
        self.prepared()
        self.records["quiescence_receipts"]["hybrid"] = self.receipt("hybrid")
        result = self.inspect()
        self.assertEqual(result["historical_quiescence_receipts"], {"hybrid": "historical_match", "vps": "missing"})
        self.assertIn("historical_quiescence_receipts_incomplete", result["blockers"])
        self.records["quiescence_receipts"]["vps"] = self.receipt("vps", recovery=True)
        result = self.inspect(now=1900, boot="22222222-2222-2222-2222-222222222222")
        self.assertEqual(result["historical_quiescence_receipts"], {"hybrid": "historical_match", "vps": "historical_match"})
        self.assertNotIn("historical_quiescence_receipts_incomplete", result["blockers"])
        self.assertIs(result["current_remote_quiescence_verified"], False)
        self.assertEqual(result["lease_state"], "expired")

    def test_historical_remote_ack_rejects_cross_transaction_and_type_confusion(self):
        for field, value in (("agent_id", "other"), ("transaction_id", "f"*32),
                             ("release_sha256", "f"*64), ("recovery_scope", 1),
                             ("schema_version", True), ("expires_at", 1901)):
            with self.subTest(field=field):
                body, digest = self.receipt("vps")
                body[field] = value
                self.records["quiescence_receipts"]["vps"] = (body, digest)
                with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "ack_binding_mismatch"):
                    self.inspect()

    def test_historical_ack_rejects_inner_hash_inventory_and_local_role_mismatch(self):
        for field, value in (("sha256", "f"*64), ("expected_agent_ids", ["vps"]),
                             ("cooperating_local_lock_families_retained", True),
                             ("live_no_drain_authorized", 0)):
            with self.subTest(field=field):
                body, digest = self.receipt("vps")
                body["ack"][field] = value
                self.records["quiescence_receipts"]["vps"] = (body, digest)
                with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "ack_binding_mismatch"):
                    self.inspect()
        self.records["quiescence_receipts"]["vps"] = self.receipt("vps")
        self.records["quiescence_receipts"]["hybrid"] = self.receipt("vps")
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "ack_binding_mismatch"):
            self.inspect()

    def test_session_persists_ack_only_after_complete_response_validation(self):
        import sys
        from contextlib import nullcontext
        from unittest.mock import patch, Mock
        with patch.object(sys, "path", [str(ROOT / "agents/linux/runtime"), *sys.path]):
            import game_uptime_hold_coordinator as coordinator
        request = {}
        ack = self.receipt("vps")[0]["ack"]

        def write(fd, message, deadline):
            request.clear()
            request.update(message)

        def reply(invalid):
            action = {"prepare": "prepared", "checkpoint": "retained", "close": "closed"}[request["action"]]
            return {**self.scope, "protocol": coordinator._SESSION_PROTOCOL,
                    "action": action, "agent_id": "vps",
                    "challenge": "f"*32 if invalid else request["challenge"], "session_id": "d"*32,
                    "persistent_journal_prepared": True, "recovery_scope_only": False,
                    "cooperating_local_lock_families_retained": 2, "quiescence_ack": ack,
                    "external_jobs_acked": True, "remote_agents_acked": True,
                    "live_no_drain_authorized": False}

        for invalid in (True, False):
            with self.subTest(invalid=invalid):
                writer = Mock(return_value=True)
                with patch.object(coordinator, "_session_write", side_effect=write), \
                     patch.object(coordinator, "_session_read", side_effect=lambda *args: reply(invalid)):
                    session = coordinator.retain_distributed_agent_sessions(
                        **self.scope, local_hybrid_agent_id="hybrid",
                        session_openers={"vps": lambda: nullcontext((101, 102))},
                        ack_writer=writer, now=lambda: 1500)
                    if invalid:
                        with self.assertRaises(coordinator.HoldPreparationBlocked):
                            with session:
                                self.fail("invalid session entered")
                        writer.assert_not_called()
                    else:
                        with session as retained:
                            self.assertTrue(retained["remote_agents_acked"])
                        writer.assert_called_once_with("vps", ack, False)

    def recovery_coordinator(self):
        import sys
        from unittest.mock import patch
        with patch.object(sys, "path", [str(ROOT / "agents/linux/runtime"), *sys.path]):
            import game_uptime_hold_coordinator as coordinator
        return coordinator

    def remote_terminal_fixture(self):
        c = self.recovery_coordinator()
        decision = {"outcome": "verified", "journal_sha256": "e"*64}
        sentinels = c._recovery_expected_sentinels(self.scope)
        records = {name: None for name in sentinels}
        terminal = c._agent_terminal_payload(self.scope, "vps", decision)
        confirmation = c._installed_confirmation(self.scope, "hybrid", self.scope["expected_agent_ids"], **decision)
        evidence = {name: {"content": c._recovery_bytes(body).decode(),
                            "sha256": hashlib.sha256(c._recovery_bytes(body)).hexdigest()}
                    for name, body in sentinels.items()}
        archive = {"kind": "DSM928ArchivedInstalledHold", "schema_version": 1,
                   "transaction_id": self.tx, **decision, "evidence": evidence,
                   "confirmation_sha256": hashlib.sha256(c._recovery_bytes(confirmation)).hexdigest(),
                   "live_no_drain_authorized": False}
        records.update(terminal=terminal, confirmation=confirmation, archive=archive)
        return c, decision, sentinels, records

    def test_remote_terminal_reconciliation_distinguishes_partial_release_and_conflict(self):
        c, decision, sentinels, records = self.remote_terminal_fixture()
        def classify():
            before = self.copy(records)
            result = c._classify_standalone_recovery(self.scope, "vps", "hybrid", decision, records)
            self.assertEqual(before, records)
            return result
        self.assertEqual(classify()["state"], "archive_matched_sentinels_absent")
        records["no-drain-pending.json"] = sentinels["no-drain-pending.json"]
        self.assertEqual(classify()["state"], "archive_matched_sentinels_remaining")
        records["no-drain-pending.json"] = {**sentinels["no-drain-pending.json"], "transaction_id": "f"*32}
        self.assertEqual(classify()["state"], "sentinel_conflict")
        records["no-drain-pending.json"] = None
        records["archive"] = None
        self.assertEqual(classify()["state"], "terminal_confirmation_without_archive")
        records["confirmation"] = None
        self.assertEqual(classify()["state"], "terminal_recorded_without_confirmation")
        records["terminal"] = None
        self.assertEqual(classify()["state"], "no_matching_evidence")
        records["no-drain-pending.json"] = sentinels["no-drain-pending.json"]
        self.assertEqual(classify()["state"], "sentinels_without_terminal")

    def test_remote_terminal_reconciliation_rejects_wrong_journal_and_archive(self):
        c, decision, sentinels, records = self.remote_terminal_fixture()
        for wrong in (None, {**decision, "journal_sha256": "f"*64}):
            with self.assertRaisesRegex(c.HoldPreparationBlocked, "terminal_decision_conflict"):
                c._classify_standalone_recovery(self.scope, "vps", "hybrid", wrong, records)
        records["archive"]["evidence"]["no-drain-pending.json"]["sha256"] = "f"*64
        with self.assertRaisesRegex(c.HoldPreparationBlocked, "archive_binding_conflict"):
            c._classify_standalone_recovery(self.scope, "vps", "hybrid", decision, records)

    def test_expired_remote_inspection_does_not_enter_scope_factory(self):
        from unittest.mock import patch, Mock
        c, decision, sentinels, records = self.remote_terminal_fixture()
        request = {**self.scope, "protocol": c._SESSION_PROTOCOL, "action": "inspect_recovery",
                   "agent_id": "vps", "challenge": "a"*32, "local_hybrid_agent_id": "hybrid",
                   "decision": decision}
        source = Mock(return_value=c._classify_standalone_recovery(self.scope, "vps", "hybrid", decision, records))
        factory = Mock(side_effect=AssertionError("must not acquire a fence"))
        with patch.object(c, "_session_read", return_value=request), \
             patch.object(c, "_session_write") as writer, \
             patch.object(c, "_inspect_standalone_recovery", source):
            c.serve_prepared_agent_session(101, 102, local_agent_id="vps", scope_factory=factory, now=lambda: 2000)
        factory.assert_not_called()
        source.assert_called_once_with(self.scope, "vps", "hybrid", decision)
        self.assertIs(writer.call_args.args[1]["maintenance_state_changed"], False)
        self.assertEqual(writer.call_args.args[1]["observation"]["state"], "archive_matched_sentinels_absent")

    def test_expired_recovery_inspection_over_real_duplex_socket(self):
        import socket
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch, Mock
        c, decision, sentinels, records = self.remote_terminal_fixture()
        observation = c._classify_standalone_recovery(self.scope, "vps", "hybrid", decision, records)
        factory = Mock(side_effect=AssertionError("must not acquire a fence"))
        left, right = socket.socketpair()
        with left, right, ThreadPoolExecutor(max_workers=1) as pool, \
             patch.object(c, "_inspect_standalone_recovery", return_value=observation):
            future = pool.submit(c.serve_prepared_agent_session, right.fileno(), right.fileno(),
                                 local_agent_id="vps", scope_factory=factory, now=lambda: 2000)
            reply = c.inspect_agent_recovery_session(left.fileno(), left.fileno(), scope=self.scope,
                                                       agent_id="vps", hybrid="hybrid", decision=decision)
            future.result(timeout=5)
        self.assertEqual(reply, observation)
        factory.assert_not_called()

    def test_expired_retention_keeps_all_authenticated_channels_open(self):
        import socket
        import threading
        from contextlib import contextmanager
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        c = self.recovery_coordinator()
        scope = {**self.scope, "expected_agent_ids": ["hybrid", "remote2", "vps"]}
        retained = set()
        lock = threading.Lock()
        checkpoints = []

        @contextmanager
        def fence(scope, agent, hybrid):
            with lock:
                retained.add(agent)
            def check():
                checkpoints.append(agent)
            try:
                yield check
            finally:
                with lock:
                    retained.remove(agent)

        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(
                c, "_retain_expired_standalone_scope", side_effect=fence):
            @contextmanager
            def opener(agent):
                left, right = socket.socketpair()
                with left, right:
                    future = pool.submit(c.serve_prepared_agent_session, right.fileno(),
                                         right.fileno(), local_agent_id=agent)
                    try:
                        yield left.fileno(), left.fileno()
                    finally:
                        left.shutdown(socket.SHUT_RDWR)
                        future.result(timeout=5)
            with c.retain_expired_distributed_agent_sessions(
                    scope=scope, local_hybrid_agent_id="hybrid",
                    recovery_binding_sha256="f"*64,
                    session_openers={agent: lambda a=agent: opener(a)
                                     for agent in ("remote2", "vps")}) as checkpoint:
                self.assertEqual(retained, {"remote2", "vps"})
                checkpoint()
                self.assertEqual(retained, {"remote2", "vps"})
            self.assertEqual(retained, set())
            self.assertGreaterEqual(checkpoints.count("remote2"), 3)
            self.assertGreaterEqual(checkpoints.count("vps"), 3)
            with self.assertRaisesRegex(c.HoldPreparationBlocked, "not_retained"):
                checkpoint()

    def test_expired_terminal_retains_all_agents_and_resumes_partial_release(self):
        import socket
        from contextlib import contextmanager
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        c = self.recovery_coordinator()
        agents = ("remote2", "vps")
        scope = {**self.scope, "expected_agent_ids": ["hybrid", *agents]}
        decision = {"outcome": "recovered_rollback", "journal_sha256": "f"*64}
        history, held = [], set()
        stages = {agent: 0 for agent in agents}
        sentinels = c._recovery_expected_sentinels(scope)
        fail = {"vps": True}

        @contextmanager
        def fence(scope, agent, hybrid, decision):
            held.add(agent)
            def checkpoint():
                self.assertIn(agent, held)
            def transition(stage):
                self.assertEqual(held, set(agents))
                self.assertTrue(all(value >= stage-1 for value in stages.values()))
                if stage == 3 and fail.get(agent):
                    raise c.HoldPreparationBlocked("fixture_interrupted_release")
                stages[agent] = max(stages[agent], stage)
                history.append((agent, stage))
            def state():
                stage = stages[agent]
                return {"state": ("sentinels_without_terminal", "terminal_recorded_without_confirmation",
                                  "archive_matched_sentinels_remaining", "archive_matched_sentinels_absent")[stage],
                        "sentinels": {name: "missing" if stage == 3 else "matched" for name in sentinels},
                        "terminal_matched": stage >= 1, "confirmation_matched": stage >= 2,
                        "archive_matched": stage >= 2}
            try:
                yield {"checkpoint": checkpoint, "state": state, "record": lambda: transition(1),
                       "archive": lambda: transition(2), "release": lambda: transition(3)}
            finally:
                held.remove(agent)

        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(
                c, "_retain_expired_standalone_scope", side_effect=fence):
            @contextmanager
            def opener(agent):
                left, right = socket.socketpair()
                def serve():
                    with right:
                        try:
                            c.serve_prepared_agent_session(right.fileno(), right.fileno(), local_agent_id=agent)
                        except (OSError, c.HoldPreparationBlocked):
                            pass
                with left:
                    future = pool.submit(serve)
                    try:
                        yield left.fileno(), left.fileno()
                    finally:
                        left.shutdown(socket.SHUT_RDWR)
                        future.result(timeout=5)
            def session():
                return c.retain_expired_distributed_agent_sessions(
                    scope=scope, local_hybrid_agent_id="hybrid",
                    recovery_binding_sha256=decision["journal_sha256"],
                    decision=decision,
                    session_openers={agent: lambda a=agent: opener(a) for agent in agents})
            with self.assertRaises((OSError, c.HoldPreparationBlocked)):
                with session() as owner:
                    owner["finish"]()
            self.assertEqual(stages, {"remote2": 3, "vps": 2})
            self.assertEqual(held, set())
            fail.clear()
            with session() as owner:
                result = owner["finish"]()
                self.assertTrue(all(v["state"] == "archive_matched_sentinels_absent" for v in result.values()))
                self.assertEqual(held, set(agents))
            self.assertEqual(held, set())
            self.assertEqual(stages, {"remote2": 3, "vps": 3})
            self.assertEqual(history[:5], [("remote2", 1), ("vps", 1),
                ("remote2", 2), ("vps", 2), ("remote2", 3)])

    def test_expired_retention_refuses_missing_endpoint_or_active_window(self):
        c = self.recovery_coordinator()
        with self.assertRaisesRegex(c.HoldPreparationBlocked, "inventory_incomplete"):
            with c.retain_expired_distributed_agent_sessions(
                    scope=self.scope, local_hybrid_agent_id="hybrid",
                    recovery_binding_sha256="f"*64, session_openers={}):
                self.fail("missing agent admitted")
        request = {**self.scope, "protocol": c._SESSION_PROTOCOL,
                   "action": "retain_expired_recovery", "agent_id": "vps",
                   "challenge": "a"*32, "local_hybrid_agent_id": "hybrid",
                   "recovery_binding_sha256": "f"*64}
        with self.assertRaisesRegex(c.HoldPreparationBlocked, "window_invalid"):
            c._expired_recovery_request(request, "vps", lambda: self.scope["expires_at"] - 1)

    def test_remote_inspection_challenge_and_state_must_match(self):
        from unittest.mock import patch
        c, decision, sentinels, records = self.remote_terminal_fixture()
        observation = c._classify_standalone_recovery(self.scope, "vps", "hybrid", decision, records)
        for mutation in ("none", "challenge", "state", "bool"):
            with self.subTest(mutation=mutation), patch.object(c, "_session_write") as writer:
                def response(*args):
                    request = writer.call_args.args[1]
                    reply = {**request, "action": "recovery_inspected", "observation": self.copy(observation),
                             "maintenance_state_changed": False, "live_no_drain_authorized": False}
                    if mutation == "challenge":
                        reply["challenge"] = "f"*32
                    if mutation == "state":
                        reply["observation"]["state"] = "no_matching_evidence"
                    if mutation == "bool":
                        reply["observation"]["archive_matched"] = 1
                    return reply
                with patch.object(c, "_session_read", side_effect=response):
                    if mutation == "none":
                        self.assertEqual(c.inspect_agent_recovery_session(101, 102, scope=self.scope,
                                         agent_id="vps", hybrid="hybrid", decision=decision), observation)
                    else:
                        with self.assertRaises(c.HoldPreparationBlocked):
                            c.inspect_agent_recovery_session(101, 102, scope=self.scope,
                                agent_id="vps", hybrid="hybrid", decision=decision)

    def test_archived_release_resumes_after_each_interrupted_deletion(self):
        import json
        c, decision, sentinels, records = self.remote_terminal_fixture()
        digest = hashlib.sha256(c._recovery_bytes(records["confirmation"])).hexdigest()
        for crash_after in range(1, 5):
            with self.subTest(crash_after=crash_after), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                fixture = {**records, **sentinels}
                for name, body in fixture.items():
                    (root / name).write_bytes(c._recovery_bytes(body))
                original_evidence = {name: (root / name).read_bytes() for name in ("terminal", "confirmation", "archive")}
                removed = []
                def read():
                    return {name: json.loads((root / name).read_bytes()) if (root / name).exists()
                            else None for name in fixture}
                def remove(name, expected):
                    self.assertEqual(read()[name], expected)
                    (root / name).unlink()
                    removed.append(name)
                    if len(removed) == crash_after:
                        raise OSError("simulated process interruption after unlink")
                kw = {"read": read, "remove": remove, "checkpoint": lambda: None, "now": lambda: 2000}
                with self.assertRaises(OSError):
                    c._complete_archived_release(self.tx, "vps", digest, **kw)
                result = c._complete_archived_release(self.tx, "vps", digest, **kw)
                self.assertEqual(removed, list(c._ARCHIVED_RELEASE_ORDER))
                self.assertEqual(result["status"], "archived_release_already_complete" if crash_after == 4 else "archived_release_completed")
                for name, content in original_evidence.items():
                    self.assertEqual((root / name).read_bytes(), content)
                again = c._complete_archived_release(self.tx, "vps", digest, **kw)
                self.assertEqual(again["status"], "archived_release_already_complete")
                self.assertEqual(again["removed_sentinels"], [])
                self.assertIs(again["lease_renewed"], False)
                self.assertIs(again["original_game_uptime_verified"], False)
                self.assertIs(again["global_release_verified"], False)

    def test_archived_release_never_removes_unreviewed_or_out_of_order_sentinel(self):
        from unittest.mock import Mock
        c, decision, sentinels, terminal = self.remote_terminal_fixture()
        digest = hashlib.sha256(c._recovery_bytes(terminal["confirmation"])).hexdigest()
        for change, agent, review, now in (
                ({"archive": None}, "vps", digest, 2000),
                ({}, "vps", "f"*64, 2000),
                ({}, "hybrid", digest, 2000),
                ({}, "vps", digest, 1500),
                ({"no-drain-pending.json": None}, "vps", digest, 2000),
                ({"no-drain-agent-inventory.json": None}, "vps", digest, 2000),
                ({"no-drain-pending.json": {**sentinels["no-drain-pending.json"], "transaction_id": "f"*32}},
                 "vps", digest, 2000)):
            with self.subTest(change=change, agent=agent, now=now):
                records = {**terminal, **sentinels, **change}
                remove = Mock()
                with self.assertRaises(c.HoldPreparationBlocked):
                    c._complete_archived_release(self.tx, agent, review, read=lambda: records,
                                                 remove=remove, checkpoint=lambda: None, now=lambda: now)
                remove.assert_not_called()

    def test_archived_release_stops_with_pending_retained_when_checkpoint_or_evidence_changes(self):
        from unittest.mock import Mock
        c, decision, sentinels, terminal = self.remote_terminal_fixture()
        digest = hashlib.sha256(c._recovery_bytes(terminal["confirmation"])).hexdigest()
        for change in ("busy", "foreign"):
            records = {**terminal, **sentinels}
            removed = []
            def remove(name, expected):
                removed.append(name)
                records[name] = None
            def checkpoint():
                if removed:
                    if change == "busy":
                        raise c.HoldPreparationBlocked("current_process_changed")
                    records["no-drain-pending.json"] = {**sentinels["no-drain-pending.json"],
                                                        "transaction_id": "f"*32}
            with self.subTest(change=change), self.assertRaises(c.HoldPreparationBlocked):
                c._complete_archived_release(self.tx, "vps", digest, read=lambda: self.copy(records),
                                             remove=remove, checkpoint=checkpoint, now=lambda: 2000)
            self.assertEqual(removed, ["no-drain-maintenance.json"])
            self.assertIsNotNone(records["no-drain-pending.json"])

    def test_standalone_finalizer_reacquires_existing_locks_and_fsyncs_fixture_paths(self):
        import json
        import sys
        from contextlib import nullcontext, ExitStack
        from unittest.mock import patch, Mock
        c, decision, sentinels, terminal = self.remote_terminal_fixture()
        digest = hashlib.sha256(c._recovery_bytes(terminal["confirmation"])).hexdigest()
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            root = Path(folder)
            for name, body in sentinels.items():
                (root / name).write_bytes(c._recovery_bytes(body))
            for name, prefix in (("terminal", "terminal-"), ("confirmation", "terminal-confirmation-"),
                                 ("archive", "released-")):
                (root / (prefix + self.tx + ".json")).write_bytes(c._recovery_bytes(terminal[name]))
            for name, kind in (("game-witness-", "DSM928InstalledGameIdentityWitness"),
                               ("agent-daemon-witness-", "DSM928InstalledStandaloneAgentWitness")):
                (root / (name + self.tx + ".json")).write_bytes(c._recovery_bytes({
                    "kind": kind, "schema_version": 1, "transaction_id": self.tx,
                    "release_sha256": self.digest, "agent_id": "vps", "snapshot": {"old": True},
                    "live_no_drain_authorized": False}))
            ack = self.receipt("vps")[0]["ack"].copy()
            ack.pop("sha256")
            (root / ("quiescence-ack-" + self.tx + ".json")).write_bytes(c._recovery_bytes(ack))
            for name in ("admission.lock", "helper.lock", "child.lock"):
                (root / name).touch()
            stack.enter_context(patch.object(sys, "path", [str(ROOT / "agents/linux/runtime"), *sys.path]))
            import game_uptime_privileged_flock as privileged
            import game_uptime_finalization_flock as finalization
            admission = Mock(side_effect=lambda **kw: nullcontext())
            child = Mock(side_effect=lambda: nullcontext())
            helper = Mock(side_effect=lambda: nullcontext())
            def read(path, mode):
                return json.loads(path.read_bytes()) if path.exists() else None
            for obj, field, value in (
                    (c, "PENDING_PATH", root / "no-drain-pending.json"),
                    (c, "HOLD_PATH", root / "no-drain-maintenance.json"),
                    (privileged, "UPDATE_ADMISSION_LOCK", root / "admission.lock"),
                    (privileged, "LOCK_PATH", root / "helper.lock"),
                    (finalization, "LOCK_PATH", root / "child.lock"),
                    (privileged, "exclusive_update_admission", admission),
                    (privileged, "exclusive_privileged_helper_lock", helper),
                    (finalization, "exclusive_finalization_lock", child),
                    (c, "_recovery_record", read),
                    (c, "_check_installed_systemd_work", Mock()),
                    (c, "_installed_game_snapshot", Mock(return_value={"boot_id": "new", "units": []})),
                    (c, "_installed_agent_daemon_snapshot", Mock(return_value={"pid": 42})),
                    (c.os, "geteuid", lambda: 0)):
                stack.enter_context(patch.object(obj, field, value))
            result = c.finalize_archived_standalone_recovery(self.tx, "vps", digest)
            admission.assert_called_once_with(provision=False)
            child.assert_called_once_with()
            helper.assert_called_once_with()
            self.assertEqual(result["removed_sentinels"], list(c._ARCHIVED_RELEASE_ORDER))
            self.assertTrue((root / ("released-" + self.tx + ".json")).exists())
            self.assertTrue((root / ("quiescence-ack-" + self.tx + ".json")).exists())
            self.assertFalse((root / "no-drain-pending.json").exists())

    def test_archived_release_accepts_volatile_marker_loss_without_renewing_lease(self):
        c, decision, sentinels, terminal = self.remote_terminal_fixture()
        digest = hashlib.sha256(c._recovery_bytes(terminal["confirmation"])).hexdigest()
        records = {**terminal, **sentinels, "no-drain-maintenance.json": None}
        def remove(name, expected):
            self.assertEqual(records[name], expected)
            records[name] = None
        result = c._complete_archived_release(self.tx, "vps", digest, read=lambda: self.copy(records),
                                             remove=remove, checkpoint=lambda: None, now=lambda: 2000)
        self.assertEqual(result["removed_sentinels"], list(c._ARCHIVED_RELEASE_ORDER[1:]))
        self.assertIs(result["lease_renewed"], False)

    def archived_controller_fixture(self):
        import json
        self.prepared()
        self.put("apply", {**self.phase, "phase": "apply_started"})
        self.put("report", {**self.report, "status": "verified"})
        self.records["quiescence_receipts"] = {"hybrid": self.receipt("hybrid"), "vps": self.receipt("vps")}
        evidence = {}
        for filename, key in (("no-drain-maintenance.json", "hold"), ("no-drain-pending.json", "pending"),
                              ("no-drain-release-binding.json", "binding"), ("no-drain-agent-inventory.json", "inventory")):
            body, digest = self.records[key]
            evidence[filename] = {"content": json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n",
                                  "sha256": digest}
        self.put("archive", {"kind": "DSM928ArchivedInstalledHold", "schema_version": 1,
                             "transaction_id": self.tx, "outcome": "verified",
                             "journal_sha256": self.records["report"][1], "evidence": evidence,
                             "live_no_drain_authorized": False})
        return self.records["archive"][1]

    def test_unarchived_controller_creates_exact_archive_and_retains_every_sentinel(self):
        digest = self.archived_controller_fixture()
        expected = self.copy(self.records)
        self.records["archive"] = None
        calls = []
        def persist(payload):
            calls.append("persist")
            self.put("archive", payload)
        result = self.owner._create_terminal_controller_archive(self.tx, self.records["report"][1],
            read=lambda: self.copy(self.records), persist=persist,
            checkpoint=lambda: calls.append("checkpoint"), remote_check=lambda: calls.append("remote"),
            now=lambda: 2000, boot_id=self.boot)
        self.assertEqual(self.records, expected)
        self.assertEqual(result["archive_sha256"], digest)
        self.assertEqual(result["status"], "terminal_controller_archive_created")
        self.assertEqual(calls, ["checkpoint", "remote", "checkpoint", "persist", "checkpoint"])
        for key in ("hold_release_performed", "lease_renewed", "product_changed",
                    "global_release_verified", "live_no_drain_authorized"):
            self.assertIs(result[key], False)

    def test_unarchived_controller_rejects_incomplete_or_conflicting_original_evidence(self):
        from unittest.mock import Mock
        self.archived_controller_fixture()
        original = self.copy(self.records)
        for case in ("existing", "wrong-report", "unexpired", "reboot", "missing-hold",
                     "missing-pending", "missing-binding", "missing-inventory", "missing-ack",
                     "missing-witness", "noncanonical", "other-transaction", "nonterminal"):
            self.records = self.copy(original)
            now, boot = 2000, self.boot
            if case != "existing":
                self.records["archive"] = None
            digest = self.records["report"][1]
            if case == "wrong-report":
                digest = "f"*64
            elif case == "unexpired":
                now = 1500
            elif case == "reboot":
                boot = "22222222-2222-2222-2222-222222222222"
            elif case == "missing-ack":
                self.records["quiescence_receipts"]["vps"] = None
            elif case.startswith("missing-"):
                self.records["game_witness" if case == "missing-witness" else case[8:]] = None
            elif case == "noncanonical":
                self.records["pending"] = (self.records["pending"][0], "f"*64)
            elif case == "other-transaction":
                self.put("pending", {**self.records["pending"][0], "transaction_id": "f"*32})
            elif case == "nonterminal":
                self.put("report", self.report)
                digest = self.records["report"][1]
            persist = Mock()
            with self.subTest(case=case), self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._create_terminal_controller_archive(self.tx, digest,
                    read=lambda: self.copy(self.records), persist=persist, checkpoint=lambda: None,
                    remote_check=lambda: None, now=lambda: now, boot_id=boot)
            persist.assert_not_called()

    def test_unarchived_controller_rejects_remote_failure_or_evidence_drift(self):
        from unittest.mock import Mock
        self.archived_controller_fixture()
        self.records["archive"] = None
        original = self.copy(self.records)
        for case in ("remote", "checkpoint", "drift"):
            self.records = self.copy(original)
            def remote():
                if case == "remote":
                    raise self.owner.InstalledTransactionBlocked("remote failed")
                if case == "drift":
                    self.records["pending"] = None
            def checkpoint():
                if case == "checkpoint":
                    raise self.owner.InstalledTransactionBlocked("lock failed")
            persist = Mock()
            with self.subTest(case=case), self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._create_terminal_controller_archive(self.tx, original["report"][1],
                    read=lambda: self.copy(self.records), persist=persist, checkpoint=checkpoint,
                    remote_check=remote, now=lambda: 2000, boot_id=self.boot)
            persist.assert_not_called()

    def test_unarchived_controller_interrupted_persistence_never_releases_sentinels(self):
        self.archived_controller_fixture()
        self.records["archive"] = None
        original = self.copy(self.records)
        def persist(payload):
            self.put("archive", payload)
            raise OSError("simulated fsync failure")
        with self.assertRaises(OSError):
            self.owner._create_terminal_controller_archive(self.tx, original["report"][1],
                read=lambda: self.copy(self.records), persist=persist, checkpoint=lambda: None,
                remote_check=lambda: None, now=lambda: 2000, boot_id=self.boot)
        self.assertEqual({**self.records, "archive": None}, original)
        self.assertIsNotNone(self.records["archive"])

    def test_reboot_archive_records_absence_and_releases_only_original_persistent_sentinels(self):
        self.archived_controller_fixture()
        self.records["archive"] = self.records["hold"] = None
        original = self.copy(self.records)
        boot = "22222222-2222-2222-2222-222222222222"
        calls = []
        result = self.owner._create_terminal_controller_archive(self.tx, original["report"][1],
            read=lambda: self.copy(self.records), persist=lambda payload: self.put("archive", payload),
            checkpoint=lambda: None, remote_check=lambda: calls.append("remote"), now=lambda: 2000,
            boot_id=boot, reboot=True)
        body, digest = self.records["archive"]
        self.assertEqual(body["kind"], "DSM928ArchivedControllerRebootHold")
        self.assertEqual(body["reboot_observation"], {"original_boot_id": self.boot, "observed_boot_id": boot,
            "game_witness_sha256": original["game_witness"][1], "volatile_hold": "observed_absent"})
        self.assertNotIn("no-drain-maintenance.json", body["evidence"])
        self.assertEqual({**self.records, "archive": None}, original)
        self.assertEqual(result["archive_sha256"], digest)
        self.assertFalse(result["original_game_uptime_verified"])
        self.assertFalse(result["hold_release_performed"])
        self.assertFalse(result["live_no_drain_authorized"])
        self.assertEqual(calls, ["remote"])
        removed = []
        def remove(name, expected):
            self.assertEqual(self.records[name], expected)
            removed.append(name)
            self.records[name] = None
        # A later boot still has the original durable reboot observation.
        result = self.owner._complete_archived_controller_release(self.tx, digest,
            read=lambda: self.copy(self.records), remove=remove, checkpoint=lambda: None,
            remote_check=lambda: calls.append("remote"), now=lambda: 3000,
            boot_id="33333333-3333-3333-3333-333333333333")
        self.assertEqual(removed, ["binding", "inventory", "pending"])
        self.assertEqual(result["status"], "archived_controller_release_completed")
        self.assertFalse(result["original_game_uptime_verified"])
        self.assertEqual(calls, ["remote", "remote", "remote"])

    def test_reboot_archive_rejects_missing_persistent_evidence_and_other_conflicts(self):
        from unittest.mock import Mock
        self.archived_controller_fixture()
        self.records["archive"] = None
        original = self.copy(self.records)
        for case in ("same-boot", "hold-present", "missing-binding", "missing-inventory", "missing-pending",
                     "missing-ack", "wrong-report", "unexpired", "rollback", "noncanonical", "remote-failure"):
            self.records = self.copy(original)
            if case != "hold-present":
                self.records["hold"] = None
            now = 1500 if case == "unexpired" else 2000
            boot = self.boot if case == "same-boot" else "22222222-2222-2222-2222-222222222222"
            if case == "missing-ack":
                self.records["quiescence_receipts"]["vps"] = None
            elif case.startswith("missing-"):
                self.records[case[8:]] = None
            elif case == "rollback":
                self.put("report", {**self.report, "status": "rolled_back"})
            elif case == "noncanonical":
                self.records["binding"] = (self.records["binding"][0], "f"*64)
            digest = "f"*64 if case == "wrong-report" else self.records["report"][1]
            persist = Mock()
            def remote():
                if case == "remote-failure":
                    raise self.owner.InstalledTransactionBlocked("unreachable")
            with self.subTest(case=case), self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._create_terminal_controller_archive(self.tx, digest,
                    read=lambda: self.copy(self.records), persist=persist, checkpoint=lambda: None,
                    remote_check=remote, now=lambda: now, boot_id=boot, reboot=True)
            persist.assert_not_called()

    def test_reboot_archive_mutated_observation_or_reappeared_hold_block_finalization(self):
        self.archived_controller_fixture()
        hold = self.copy(self.records["hold"])
        self.records["hold"] = self.records["archive"] = None
        boot = "22222222-2222-2222-2222-222222222222"
        body, digest = self.owner._review_unarchived_controller_terminal(self.tx,
            self.records["report"][1], self.records, now=2000, boot_id=boot, reboot=True)
        for case in ("observed-original", "witness-digest", "invented-hold", "reappeared-hold", "shape"):
            value = self.copy(body)
            self.records["hold"] = hold if case == "reappeared-hold" else None
            if case == "observed-original":
                value["reboot_observation"]["observed_boot_id"] = self.boot
            elif case == "witness-digest":
                value["reboot_observation"]["game_witness_sha256"] = "f"*64
            elif case == "invented-hold":
                value["evidence"]["no-drain-maintenance.json"] = {"content": "invented", "sha256": "f"*64}
            elif case == "shape":
                value["unexpected"] = True
            self.put("archive", value)
            with self.subTest(case=case), self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._review_archived_controller_release(self.tx, self.records["archive"][1],
                    self.records, now=2000, boot_id=boot)

    def test_reboot_rollback_requires_v2_admission_and_exact_signed_before_records(self):
        import base64
        self.archived_controller_fixture()
        self.records["hold"] = self.records["archive"] = None
        boot = "22222222-2222-2222-2222-222222222222"
        previous = "d"*64
        raw = b"original version\n"
        before = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": base64.b64encode(raw).decode(),
                  "mode": 0o644, "uid": 1000, "gid": 1000}
        product = {"kind": "DSM928ProductFileTransaction", "schema_version": 1,
                   "transaction_id": self.tx, "release_sha256": self.digest,
                   "product_identity": self.admission["product_identity"], "installed_execution": True,
                   "entries": [{"path": "version", "before": before, "after": {}}],
                   "live_no_drain_authorized": False}
        self.put("report", {**self.report, "status": "rolled_back", "product_file_journal_sha256": "e"*64})
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "baseline_unbound"):
            self.owner._review_unarchived_controller_terminal(self.tx, self.records["report"][1],
                self.records, now=2000, boot_id=boot, reboot=True)
        self.put("admission", {**self.admission, "schema_version": 2, "baseline_sha256": previous})
        pair = (before["mode"], before["sha256"])
        inventory = {"version": pair}
        proof = {"verified_archive_sha256": previous}
        for outcome in ("rolled_back", "recovered_rollback"):
            self.put("report", {**self.report, "status": outcome, "product_file_journal_sha256": "e"*64})
            self.owner._verify_reboot_rollback_baseline(self.records, (product, "e"*64),
                proof, inventory, inventory, metadata=lambda _: (0o644, 1000, 1000))
            archive, digest = self.owner._review_unarchived_controller_terminal(self.tx, self.records["report"][1],
                self.records, now=2000, boot_id=boot, reboot=True)
            self.assertEqual(archive["reboot_observation"]["baseline_sha256"], previous)
            self.assertEqual(archive["reboot_observation"]["admission_sha256"], self.records["admission"][1])
            self.records["archive"] = (archive, digest)
            self.assertEqual(self.owner._review_archived_controller_release(self.tx, digest, self.records,
                now=2000, boot_id=boot), [False, True, True, True])
            wrong = self.copy(archive)
            wrong["reboot_observation"]["baseline_sha256"] = "f"*64
            self.put("archive", wrong)
            with self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._review_archived_controller_release(self.tx, self.records["archive"][1],
                    self.records, now=2000, boot_id=boot)
            self.records["archive"] = None

        for case in ("wrong-baseline", "new-release-baseline", "wrong-product-digest", "wrong-bytes",
                     "wrong-signed-mode", "wrong-installed-hash", "wrong-owner", "wrong-metadata"):
            value, verified, signed, actual = self.copy(product), self.copy(proof), self.copy(inventory), self.copy(inventory)
            observed = (0o644, 1000, 1000)
            product_digest = "e"*64
            if case == "wrong-baseline":
                verified["verified_archive_sha256"] = "f"*64
            elif case == "new-release-baseline":
                verified["verified_archive_sha256"] = self.digest
            elif case == "wrong-product-digest":
                product_digest = "f"*64
            elif case == "wrong-bytes":
                value["entries"][0]["before"]["bytes"] = "YQ=="
            elif case == "wrong-signed-mode":
                signed["version"] = (0o755, pair[1])
            elif case == "wrong-installed-hash":
                actual["version"] = (0o644, "f"*64)
            elif case == "wrong-owner":
                value["entries"][0]["before"]["uid"] = 999
            elif case == "wrong-metadata":
                observed = (0o644, 0, 0)
            with self.subTest(case=case), self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._verify_reboot_rollback_baseline(self.records, (value, product_digest),
                    verified, signed, actual, metadata=lambda _: observed)

    def test_admission_v2_requires_digest_and_preserves_legacy_inspection(self):
        self.assertEqual(self.owner._validate_admission_evidence(self.admission, self.tx), self.admission)
        v2 = {**self.admission, "schema_version": 2, "baseline_sha256": "d"*64}
        self.assertEqual(self.owner._validate_admission_evidence(v2, self.tx), v2)
        for value in ({**v2, "baseline_sha256": None}, {**v2, "baseline_sha256": "bad"},
                      {**self.admission, "schema_version": 2}, {**v2, "schema_version": 1}):
            with self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._validate_admission_evidence(value, self.tx)

    def expired_admission_fixture(self):
        self.prepared()
        self.records["report"] = None
        self.put("admission", {**self.admission, "schema_version": 2, "baseline_sha256": "d"*64})
        self.records["quiescence_receipts"] = {"hybrid": self.receipt("hybrid"), "vps": self.receipt("vps")}
        self.put("daemon", {"kind": "DSM928InstalledDaemonInventoryWitness", "schema_version": 1,
                            **self.scope, "local_hybrid_agent_id": "hybrid", "controller_uid": 1000,
                            "inventory_sha256": "c"*64, "live_no_drain_authorized": False})
        self.records.update(product_present=False, restart_evidence_present=False)
        return self.records["admission"][1]

    def test_expired_admission_abort_records_local_terminal_only_even_after_reboot(self):
        admission = self.expired_admission_fixture()
        original = self.copy(self.records)
        for changed_boot in (False, True):
            self.records = self.copy(original)
            boot = self.boot
            if changed_boot:
                boot = "22222222-2222-2222-2222-222222222222"
                self.records["hold"] = None
            before = self.copy(self.records)
            result = self.owner._record_expired_admission_abort(self.tx, admission,
                read=lambda: self.copy(self.records), persist=lambda payload: self.put("report", payload),
                checkpoint=lambda: None, remote_check=lambda: None, now=lambda: 2000, boot_id=boot)
            report, digest = self.records["report"]
            self.assertEqual(report["status"], "recovered_rollback")
            self.assertEqual(report["recovery_mode"], "admission_only")
            self.assertEqual(report["product_file_journal_sha256"], admission)
            self.assertEqual(result["report_sha256"], digest)
            self.assertEqual({**self.records, "report": None}, before)
            for key in ("product_mutation_started", "product_changed", "hold_release_performed",
                        "remote_terminal_written", "lease_renewed", "original_game_uptime_verified",
                        "global_release_verified", "live_no_drain_authorized"):
                self.assertFalse(result[key])
            self.assertEqual(self.owner._classify_recovery_evidence(self.tx, self.records, now=2000,
                boot_id=boot)["phase"], "terminal_journal_recorded")

    def test_expired_admission_abort_rejects_ambiguous_evidence_without_persisting(self):
        from unittest.mock import Mock
        admission = self.expired_admission_fixture()
        original = self.copy(self.records)
        for case in ("legacy", "wrong-digest", "unexpired", "missing-hold", "reboot-with-hold",
                     "missing-pending", "missing-ack", "missing-prepared", "missing-daemon",
                     "product", "restart", "apply", "report", "remote", "drift"):
            self.records = self.copy(original)
            digest, now, boot = admission, 2000, self.boot
            if case == "legacy":
                self.put("admission", self.admission)
                digest = self.records["admission"][1]
            elif case == "wrong-digest":
                digest = "f"*64
            elif case == "unexpired":
                now = 1500
            elif case == "reboot-with-hold":
                boot = "22222222-2222-2222-2222-222222222222"
            elif case == "missing-ack":
                self.records["quiescence_receipts"]["vps"] = None
            elif case.startswith("missing-"):
                self.records[case[8:]] = None
            elif case == "product":
                self.records["product_present"] = True
            elif case == "restart":
                self.records["restart_evidence_present"] = True
            elif case == "apply":
                self.put("apply", {**self.phase, "phase": "apply_started"})
            elif case == "report":
                self.put("report", self.report)
            def remote():
                if case == "remote":
                    raise self.owner.InstalledTransactionBlocked("remote unavailable")
                if case == "drift":
                    self.records["product_present"] = True
            persist = Mock()
            with self.subTest(case=case), self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._record_expired_admission_abort(self.tx, digest, read=lambda: self.copy(self.records),
                    persist=persist, checkpoint=lambda: None, remote_check=remote, now=lambda: now, boot_id=boot)
            persist.assert_not_called()

    def test_expired_admission_abort_requires_all_remote_original_sentinels_and_no_terminal(self):
        sentinels = {name: "matched" for name in ("no-drain-maintenance.json", "no-drain-pending.json",
                                                 "no-drain-release-binding.json", "no-drain-agent-inventory.json")}
        item = {"state": "sentinels_without_terminal", "sentinels": sentinels,
                "terminal_matched": False, "confirmation_matched": False, "archive_matched": False}
        self.owner._require_remote_admission_pending({"vps": item}, ["hybrid", "vps"], "hybrid")
        for observations in ({}, {"vps": {"state": "blocked_or_unreachable"}},
                             {"vps": {**item, "terminal_matched": True}},
                             {"vps": {**item, "sentinels": {**sentinels, "no-drain-maintenance.json": "missing"}}},
                             {"vps": item, "extra": item}):
            with self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._require_remote_admission_pending(observations, ["hybrid", "vps"], "hybrid")

    def expired_restored_product_fixture(self):
        self.expired_admission_fixture()
        self.put("apply", {**self.phase, "phase": "apply_started"})
        self.put("report", self.report)
        product = {"kind": "DSM928ProductFileTransaction", "schema_version": 1,
                   "transaction_id": self.tx, "release_sha256": self.digest,
                   "product_identity": self.admission["product_identity"], "installed_execution": True,
                   "entries": [{"path": "version", "before": {}, "after": {}}],
                   "live_no_drain_authorized": False}
        self.records.update(product_present=True, product=(product, self.report["product_file_journal_sha256"]),
                            prior_report_witness=None)
        return self.records["report"][1]

    def test_expired_restored_product_preserves_prepared_report_and_retries_after_witness_write(self):
        review = self.expired_restored_product_fixture()
        original = self.copy(self.records)
        boot = "22222222-2222-2222-2222-222222222222"
        self.records["hold"] = None
        seen = []
        def witness(payload):
            if self.records["prior_report_witness"] is None:
                self.put("prior_report_witness", payload)
            else:
                self.assertEqual(self.records["prior_report_witness"][0], payload)
            seen.append("witness")
        def remote():
            seen.append("remote")
            if seen == ["remote", "witness", "remote"]:
                raise self.owner.InstalledTransactionBlocked("remote unavailable")
        def persist(payload):
            seen.append("report")
            self.put("report", payload)
        kw = dict(read=lambda: self.copy(self.records), persist_witness=witness, persist_report=persist,
                  checkpoint=lambda: None, remote_check=remote, now=lambda: 2000, boot_id=boot)
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "remote unavailable"):
            self.owner._record_expired_restored_product(self.tx, review, **kw)
        self.assertEqual(self.records["report"], original["report"])
        retained = self.copy(self.records["prior_report_witness"])
        result = self.owner._record_expired_restored_product(self.tx, review, **kw)
        self.assertEqual(self.records["prior_report_witness"], retained)
        self.assertEqual(retained[0]["prepared_report"], original["report"][0])
        self.assertEqual(retained[0]["prepared_report_sha256"], review)
        self.assertEqual(retained[0]["terminal_report_sha256"], self.records["report"][1])
        self.assertEqual(self.records["report"][0]["status"], "recovered_rollback")
        for key in ("product_changed", "hold_release_performed", "remote_terminal_written",
                    "lease_renewed", "original_game_uptime_verified", "global_release_verified",
                    "live_no_drain_authorized"):
            self.assertFalse(result[key])
        self.assertEqual(seen, ["remote", "witness", "remote", "remote", "witness", "remote", "report"])
        self.assertEqual({**self.records, "report": original["report"], "prior_report_witness": None,
                          "hold": original["hold"]}, original)

    def test_expired_restored_product_rejects_unbound_or_ambiguous_transaction(self):
        from unittest.mock import Mock
        review = self.expired_restored_product_fixture()
        original = self.copy(self.records)
        for case in ("wrong-digest", "no-product", "product-digest", "no-apply", "restart-required",
                     "restart-evidence", "manual", "witness-conflict", "missing-hold", "missing-ack"):
            self.records = self.copy(original)
            digest = review
            if case == "wrong-digest":
                digest = "f"*64
            elif case == "no-product":
                self.records.update(product_present=False, product=None)
            elif case == "product-digest":
                self.records["product"] = (self.records["product"][0], "f"*64)
            elif case == "no-apply":
                self.records["apply"] = None
            elif case == "restart-required":
                self.put("admission", {**self.records["admission"][0], "restart_required": True})
            elif case == "restart-evidence":
                self.records["restart_evidence_present"] = True
            elif case == "manual":
                self.put("report", {**self.report, "status": "manual_recovery_required"})
                digest = self.records["report"][1]
            elif case == "witness-conflict":
                self.put("prior_report_witness", {"kind": "conflict"})
            elif case == "missing-hold":
                self.records["hold"] = None
            elif case == "missing-ack":
                self.records["quiescence_receipts"]["vps"] = None
            write, witness = Mock(), Mock()
            with self.subTest(case=case), self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._record_expired_restored_product(self.tx, digest,
                    read=lambda: self.copy(self.records), persist_witness=witness, persist_report=write,
                    checkpoint=lambda: None, remote_check=lambda: None, now=lambda: 2000, boot_id=self.boot)
            witness.assert_not_called()
            write.assert_not_called()

    def test_mixed_product_plan_authenticates_both_states_and_exact_reverse_order(self):
        import base64
        from importlib.machinery import SourceFileLoader
        import importlib.util
        from pathlib import Path
        self.expired_restored_product_fixture()
        loader = SourceFileLoader("mixed_plan_fixture", str(ROOT / "update-manager/game-uptime-plan.py"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        plan = importlib.util.module_from_spec(spec)
        loader.exec_module(plan)
        names = ["dashboard/web/test.css", "release-manifest.json", "version"]
        self.put("admission", {**self.records["admission"][0], "planned_paths": names})
        def snapshot(raw):
            return {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": base64.b64encode(raw).decode(),
                    "mode": 0o644, "uid": 1000, "gid": 1000}
        value = self.records["product"][0]
        value["entries"] = [{"path": name, "before": snapshot(("old"+name).encode()),
                             "after": snapshot(("new"+name).encode())} for name in names]
        self.records["product"] = (value, "c"*64)
        signed = {e["path"]: (e["before"]["mode"], e["before"]["sha256"]) for e in value["entries"]}
        target = {e["path"]: (e["after"]["mode"], e["after"]["sha256"]) for e in value["entries"]}
        proof = {"artifact_origin_verified": True, "target_tree_bound_to_signed_tar": True,
                 "verified_archive_sha256": "d"*64}
        candidate = {**proof, "verified_archive_sha256": self.digest}
        actual = {**signed, names[0]: target[names[0]], names[2]: target[names[2]]}
        def reconcile(projected, old, new):
            return plan._reconcile_signed_baseline(Path("/not-used"), projected, old, new, {})[0]
        kw = dict(metadata=lambda _: (0o644, 1000, 1000), reconcile=reconcile)
        result = self.owner._classify_expired_mixed_product(self.records, proof, candidate, signed, target, actual, **kw)
        self.assertEqual(result["product_state"], "mixed")
        self.assertEqual(result["rollback_order"], ["version", "dashboard/web/test.css"])
        self.assertEqual(result["file_states"], {names[0]: "after", names[1]: "before", names[2]: "after"})
        self.assertEqual(result, self.owner._classify_expired_mixed_product(
            self.records, proof, candidate, signed, target, actual, **kw))
        self.assertNotIn("bytes", str(result))
        # The original operator digest, not a newly computed partial-state digest,
        # admits resumed execution. A completed prefix must stay restored.
        reviewed = result["rollback_plan_sha256"]
        intent = self.owner._review_expired_rollback_intent(result, reviewed, None)
        resumed = self.owner._classify_expired_mixed_product(self.records, proof, candidate, signed, target,
            {**signed, names[0]: target[names[0]]}, **kw)
        self.assertEqual(self.owner._review_expired_rollback_intent(resumed, reviewed, intent), intent)
        complete = self.owner._classify_expired_mixed_product(self.records, proof, candidate, signed, target, signed, **kw)
        self.assertEqual(self.owner._review_expired_rollback_intent(complete, reviewed, intent), intent)
        for current, requested, recorded in (
                (resumed, resumed["rollback_plan_sha256"], intent),
                (self.owner._classify_expired_mixed_product(self.records, proof, candidate, signed, target,
                     {**signed, names[2]: target[names[2]]}, **kw), reviewed, intent),
                (self.owner._classify_expired_mixed_product(self.records, proof, candidate, signed, target, target, **kw),
                     reviewed, intent),
                (complete, reviewed, None)):
            with self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._review_expired_rollback_intent(current, requested, recorded)
        for state, inventory in (("all_before", signed), ("all_after", target)):
            self.assertEqual(self.owner._classify_expired_mixed_product(self.records, proof, candidate,
                signed, target, inventory, **kw)["product_state"], state)
        for observed, destination, signed_proof in (
                ({**actual, "version": (0o644, "f"*64)}, target, candidate),
                ({**actual, "unplanned": (0o644, "f"*64)}, target, candidate),
                (actual, {**target, "unexpected": (0o644, "f"*64)}, candidate),
                (actual, target, {**candidate, "verified_archive_sha256": "f"*64})):
            with self.assertRaises((ValueError, self.owner.InstalledTransactionBlocked)):
                self.owner._classify_expired_mixed_product(self.records, proof, signed_proof,
                    signed, destination, observed, **kw)
        with self.assertRaises(self.owner.InstalledTransactionBlocked):
            self.owner._classify_expired_mixed_product(self.records, proof, candidate, signed, target, actual,
                metadata=lambda _: (0o644, 0, 0), reconcile=reconcile)
        value["entries"][0]["after"]["bytes"] = "YQ=="
        with self.assertRaises(self.owner.InstalledTransactionBlocked):
            self.owner._classify_expired_mixed_product(self.records, proof, candidate, signed, target, actual, **kw)

    def test_controller_archived_release_retries_each_interrupted_step(self):
        digest = self.archived_controller_fixture()
        historical = {key: self.copy(value) for key, value in self.records.items()
                      if key not in self.owner._CONTROLLER_ARCHIVED_RELEASE_ORDER}
        removed, remote = [], []
        def remove(name, expected):
            self.assertEqual(self.records[name], expected)
            self.records[name] = None
            removed.append(name)
            raise OSError("simulated interruption")
        kw = {"read": lambda: self.copy(self.records), "remove": remove, "checkpoint": lambda: None,
              "remote_check": lambda: remote.append("checked"), "now": lambda: 2000, "boot_id": "22222222-2222-2222-2222-222222222222"}
        for name in self.owner._CONTROLLER_ARCHIVED_RELEASE_ORDER:
            with self.assertRaises(OSError):
                self.owner._complete_archived_controller_release(self.tx, digest, **kw)
            self.assertIsNone(self.records[name])
        result = self.owner._complete_archived_controller_release(self.tx, digest, **kw)
        self.assertEqual(removed, list(self.owner._CONTROLLER_ARCHIVED_RELEASE_ORDER))
        self.assertEqual(result["status"], "archived_controller_release_already_complete")
        self.assertEqual(result["removed_sentinels"], [])
        for key, value in historical.items():
            self.assertEqual(self.records[key], value)
        for key in ("lease_renewed", "product_changed", "original_game_uptime_verified",
                    "global_release_verified", "live_no_drain_authorized"):
            self.assertIs(result[key], False)
        self.assertGreaterEqual(len(remote), 5)

    def test_controller_archived_release_blocks_incomplete_or_wrong_evidence(self):
        from unittest.mock import Mock
        digest = self.archived_controller_fixture()
        original = self.copy(self.records)
        for case in ("digest", "unexpired", "missing-archive", "missing-ack", "missing-pending", "other-tx"):
            self.records = self.copy(original)
            review, now = digest, 2000
            if case == "digest":
                review = "f"*64
            elif case == "unexpired":
                now = 1500
            elif case == "missing-archive":
                self.records["archive"] = None
            elif case == "missing-ack":
                self.records["quiescence_receipts"]["vps"] = None
            elif case == "missing-pending":
                self.records["pending"] = None
            elif case == "other-tx":
                self.put("pending", {**self.records["pending"][0], "transaction_id": "f"*32})
            remove = Mock()
            with self.subTest(case=case), self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._complete_archived_controller_release(self.tx, review,
                    read=lambda: self.copy(self.records), remove=remove, checkpoint=lambda: None,
                    remote_check=lambda: None, now=lambda: now, boot_id=self.boot)
            remove.assert_not_called()

    def test_controller_archived_release_rechecks_remote_before_persistent_barrier(self):
        digest = self.archived_controller_fixture()
        remote_calls, removed = [], []
        def remote():
            remote_calls.append(True)
            if len(remote_calls) == 2:
                raise self.owner.InstalledTransactionBlocked("remote lost")
        def remove(name, expected):
            self.assertEqual(self.records[name], expected)
            self.records[name] = None
            removed.append(name)
        with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "remote lost"):
            self.owner._complete_archived_controller_release(self.tx, digest,
                    read=lambda: self.copy(self.records), remove=remove, checkpoint=lambda: None,
                    remote_check=remote, now=lambda: 2000, boot_id=self.boot)
        self.assertEqual(removed, list(self.owner._CONTROLLER_ARCHIVED_RELEASE_ORDER[:3]))
        self.assertIsNotNone(self.records["pending"])

    def test_archived_controller_remote_completion_requires_every_matched_archive(self):
        c, decision, sentinels, records = self.remote_terminal_fixture()
        matched = c._classify_standalone_recovery(self.scope, "vps", "hybrid", decision, records)
        self.owner._require_archived_remote_completion({"vps": matched}, self.scope["expected_agent_ids"], "hybrid")
        self.owner._require_archived_remote_completion({}, ["hybrid"], "hybrid")
        for obs in ({}, {"vps": {"state": "blocked_or_unreachable"}},
                    {"vps": {**matched, "terminal_matched": False}},
                    {"vps": {**matched, "state": "archive_matched_sentinels_remaining"}},
                    {"vps": {**matched, "sentinels": {**matched["sentinels"], "no-drain-pending.json": "matched"}}}):
            with self.subTest(obs=obs), self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._require_archived_remote_completion(obs, self.scope["expected_agent_ids"], "hybrid")

    def test_admission_reservation_stays_held_while_http_request_drains(self):
        import fcntl, os, time
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        path = ROOT / "update-manager/game-uptime-local-scope-lease.py"
        loader = SourceFileLoader("admission_handoff_fixture", str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        lease = importlib.util.module_from_spec(spec)
        loader.exec_module(lease)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            admission, http, worker = [root/name for name in ("gate", "http", "worker")]
            for path in (admission, http, worker):
                path.touch()
                path.chmod(0o600)
            ordered = tuple((path, os.geteuid()) for path in (admission, http, worker))
            acquired = []
            old_request = os.open(http, os.O_RDWR)
            gate = os.open(admission, os.O_RDWR)
            try:
                fcntl.flock(old_request, fcntl.LOCK_SH | fcntl.LOCK_NB)
                # Directly exercise kernel locks on private temporary inodes.
                with patch.object(lease, "_open_existing_lock", side_effect=lambda path, **kw: os.open(path, os.O_RDWR)):
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(lease._acquire_installed_controller_locks, ordered, acquired,
                                             deadline=time.monotonic()+3)
                        for _ in range(100):
                            try:
                                fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
                                fcntl.flock(gate, fcntl.LOCK_UN)
                            except BlockingIOError:
                                break
                            time.sleep(0.01)
                        else:
                            self.fail("HTTP gate never retained")
                        for _ in range(4):
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
                            self.assertFalse(future.done())
                            time.sleep(0.06)
                        fcntl.flock(old_request, fcntl.LOCK_UN)
                        future.result(timeout=3)
                        self.assertEqual([os.fstat(fd).st_ino for fd in acquired],
                                         [path.stat().st_ino for path, _ in ordered])
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
            finally:
                for fd in acquired:
                    os.close(fd)
                os.close(old_request)
                os.close(gate)

    def test_active_terminal_handoff_retains_fresh_agent_sessions_until_controller_release(self):
        import socket
        from contextlib import contextmanager
        from concurrent.futures import ThreadPoolExecutor
        c = self.recovery_coordinator()
        agents = ("remote2", "vps")
        scope = {**self.scope, "expected_agent_ids": ["hybrid", *agents]}
        now = lambda: scope["issued_at"] + 1
        states, held = {}, set()

        @contextmanager
        def factory(local_agent_id, recover_existing, **bound):
            agent = local_agent_id
            self.assertFalse(recover_existing)
            held.add(agent)
            states[agent] = "prepared"
            ack = {"kind": "DSM928AgentQuiescenceAck", "schema_version": 1, **bound,
                   "agent_id": agent, "cooperating_local_lock_families_retained": 2,
                   "persistent_hold_prepared": True, "managed_systemd_work_quiescent": True,
                   "managed_cron_inventory_clear": True, "live_no_drain_authorized": False}
            ack = {**ack, "sha256": hashlib.sha256(c._recovery_bytes(ack)).hexdigest()}
            def record(outcome, journal_sha256):
                states[agent] = "terminal"
                return {"outcome": outcome, "journal_sha256": journal_sha256}
            def release(confirmation):
                self.assertEqual(held, set(agents))
                self.assertTrue(all(state in ("terminal", "released") for state in states.values()))
                states[agent] = "released"
                return {"installed_hold_released": True, "live_no_drain_authorized": False}
            def checkpoint():
                self.assertNotEqual(states[agent], "released")
            def checkpoint_released():
                self.assertEqual(states[agent], "released")
                self.assertIn(agent, held)
            try:
                yield {**bound, "agent_id": agent, "persistent_journal_prepared": True,
                       "recovery_scope_only": False, "cooperating_local_lock_families_retained": 2,
                       "live_no_drain_authorized": False, "quiescence_ack": ack,
                       "checkpoint": checkpoint, "checkpoint_released": checkpoint_released,
                       "record_terminal": record, "release_installed": release}
            finally:
                held.remove(agent)

        with ThreadPoolExecutor(max_workers=2) as pool:
            @contextmanager
            def opener(agent):
                left, right = socket.socketpair()
                with left, right:
                    future = pool.submit(c.serve_prepared_agent_session, right.fileno(), right.fileno(),
                        local_agent_id=agent, scope_factory=factory, now=now,
                        state_inspector=lambda *_args, **_kw: "absent")
                    try:
                        yield left.fileno(), left.fileno()
                    finally:
                        left.shutdown(socket.SHUT_RDWR)
                        future.result(timeout=5)
            with c.retain_distributed_agent_sessions(**scope, local_hybrid_agent_id="hybrid",
                    session_openers={agent: lambda a=agent: opener(a) for agent in agents},
                    now=now) as owner:
                decision = {"outcome": "verified", "journal_sha256": "f"*64}
                owner["record_terminal"](**decision)
                confirmation = c._installed_confirmation(scope, "hybrid", scope["expected_agent_ids"], **decision)
                result = owner["release_installed_retained"](confirmation)
                self.assertEqual(result["released_agent_ids"], list(agents))
                owner["checkpoint"]()
                self.assertEqual(held, set(agents))
                self.assertEqual(set(states.values()), {"released"})
            self.assertEqual(held, set())

    def test_archived_controller_lock_contention_releases_acquired_controller_locks(self):
        import fcntl, os, sys
        from contextlib import ExitStack, nullcontext
        from unittest.mock import patch, Mock
        path = ROOT / "update-manager/game-uptime-local-scope-lease.py"
        loader = SourceFileLoader("archived_controller_lock_fixture", str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        lease = importlib.util.module_from_spec(spec)
        loader.exec_module(lease)
        runtime = ROOT / "agents/linux/runtime"
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            root = Path(folder)
            uid = os.geteuid() or 1000
            worker = root / "workers"
            worker.mkdir()
            controller, admission, update = (root / name for name in ("http.lock", "http-admission.lock", "updater.lock"))
            paths = [admission, controller, *(worker / (name + ".lock") for name in lease.WORKERS)]
            for lock in (update, *paths):
                lock.touch()
                lock.chmod(0o600)
                if os.geteuid() == 0:
                    os.chown(lock, uid, -1)
            stack.enter_context(patch.object(sys, "path", [str(runtime), *sys.path]))
            import game_uptime_privileged_flock as privileged
            acquire = Mock(side_effect=lambda **kw: nullcontext())
            for obj, field, value in (
                    (lease, "_runtime_dir", lambda installed: runtime),
                    (lease, "_directory_chain", lambda *args, **kwargs: None),
                    (lease, "CONTROLLER_LOCK", controller),
                    (lease, "CONTROLLER_ADMISSION_LOCK", admission),
                    (lease, "WORKER_LOCK_DIR", worker),
                    (lease, "PENDING_PATH", root / "pending.json"),
                    (lease, "_retain_agent_operations", lambda *args, **kw: lambda: None),
                    (privileged, "UPDATE_ADMISSION_LOCK", update),
                    (privileged, "exclusive_update_admission", acquire),
                    (os, "geteuid", lambda: 0)):
                stack.enter_context(patch.object(obj, field, value))
            for busy in (admission, controller, paths[-1]):
                fd = os.open(busy, os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    with self.assertRaisesRegex(lease.LocalScopeLeaseBlocked, "operation_in_flight"):
                        with lease.retain_archived_controller_locks(uid):
                            self.fail("busy lock accepted")
                finally:
                    os.close(fd)
                for lock in paths:
                    probe = os.open(lock, os.O_RDWR)
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        os.close(probe)
            with lease.retain_archived_controller_locks(uid) as checkpoint:
                checkpoint()
                for lock in paths:
                    probe = os.open(lock, os.O_RDWR)
                    try:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    finally:
                        os.close(probe)
            self.assertTrue(all(call.kwargs == {"provision": False} for call in acquire.call_args_list))

    def test_evidence_reader_rejects_untrusted_noncanonical_or_linked_inputs(self):
        import os
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "evidence.json"
            raw = b'{"kind":"fixture"}\n'
            path.write_bytes(raw);path.chmod(0o600)
            value = self.owner._read_inspection_json(path, owner=os.geteuid())
            self.assertEqual(value, ({"kind": "fixture"}, hashlib.sha256(raw).hexdigest()))
            self.assertEqual(path.read_bytes(), raw)
            path.chmod(0o644)
            with self.assertRaises(self.owner.InstalledTransactionBlocked):
                self.owner._read_inspection_json(path, owner=os.geteuid())
            path.chmod(0o600);path.write_text('{"kind": "fixture"}\n')
            with self.assertRaisesRegex(self.owner.InstalledTransactionBlocked, "not_canonical"):
                self.owner._read_inspection_json(path, owner=os.geteuid())
            path.unlink();path.symlink_to("/etc/passwd")
            with self.assertRaises((OSError, self.owner.InstalledTransactionBlocked)):
                self.owner._read_inspection_json(path, owner=os.geteuid())

if __name__ == "__main__":
    unittest.main()
