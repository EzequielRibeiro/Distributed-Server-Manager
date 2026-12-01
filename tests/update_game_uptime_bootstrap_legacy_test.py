from contextlib import contextmanager
import fcntl
import os
import importlib.util
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "dsm928_bootstrap_test", ROOT / "update-manager/game-uptime-bootstrap.py")
bootstrap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bootstrap)

sys.path.insert(0, str(ROOT / "agents/linux/runtime"))
try:
    import game_uptime_maintenance_hold as admission
    import game_uptime_finalization_flock as finalization
finally:
    sys.path.pop(0)


class FixtureFence:
    def __init__(self, root):
        self.updater = root / "updater.lock"
        self.mutator = root / "mutator.lock"
        for path in (self.updater, self.mutator):
            path.touch(mode=0o600)
        self.blocker = None
        self.readiness_blocker = None
        self.generation = 1

    @contextmanager
    def _exclusive(self, path):
        with path.open("rb") as entry:
            try:
                fcntl.flock(entry, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise bootstrap.Blocked("legacy_mutator_active_or_lock_unverified") from exc
            yield

    @contextmanager
    def update_mutex(self):
        with self._exclusive(self.updater):
            yield lambda: self.updater.stat().st_ino

    def check_ready(self):
        if self.readiness_blocker:
            raise bootstrap.Blocked(self.readiness_blocker)

    @contextmanager
    def drained(self, wait):
        with self._exclusive(self.mutator):
            def snapshot():
                if self.blocker:
                    raise bootstrap.Blocked(self.blocker)
                return {"games": (("fixture-game.service", 123),),
                        "daemons": {"generation": self.generation},
                        "queues": {}, "mutator_locks": [self.mutator.stat().st_ino]}
            yield snapshot


class BootstrapTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o755)
        data = self.root / "data"
        data.mkdir(mode=0o755)
        work = self.root / "transaction"
        work.mkdir(mode=0o700)
        self.hold, self.pending = runtime / "hold", data / "pending"
        self.work = work
        self.fence = FixtureFence(data)
        self.source = data / "source"
        self.source.mkdir(mode=0o755)
        (self.source / "payload").write_text("candidate")
        (self.source / "payload").chmod(0o644)
        self.destination = data / "installed"
        self.destination.mkdir(mode=0o755)
        (self.destination / "payload").write_text("original")
        (self.destination / "payload").chmod(0o644)
        self.now = 1000
        self.runner = bootstrap.Bootstrap(
            work, self.hold, self.pending, self.fence,
            lambda *_: ({"snapshot": self.source}, {"review": "fixture"}),
            {"snapshot": self.destination}, boot_id=lambda: "fixture",
            clock=lambda: self.now)

    def blocked_admission(self):
        return admission.observe(
            path=self.hold, pending_path=self.pending, trusted_uid=self.root.stat().st_uid,
            now=self.now)["active"]

    def run_phase(self, phase):
        return self.runner.run("agent", phase)

    def start_mutator(self):
        process = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl, sys; f = open(sys.argv[1]); "
             "fcntl.flock(f, fcntl.LOCK_SH); print('ready', flush=True); sys.stdin.read()",
             str(self.fence.mutator)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 3)
        self.addCleanup(process.stdin.close)
        self.assertEqual(process.stdout.readline().strip(), "ready")
        return process

    def test_controller_layout_recovers_legacy_inventory_before_hybrid_publication(self):
        state = self.work.parent
        libexec = state / "libexec"
        libexec.mkdir()
        old = state / "bootstrap-controller"
        old.mkdir(mode=0o700)
        with patch.multiple(bootstrap.legacy, STATE=state, LIBEXEC=libexec):
            work, destinations = bootstrap._publication_layout("controller", "prepare")
            self.assertEqual(work, old)
            self.assertEqual(destinations["agent"], libexec / "capivara-dsm-928-agent")
            self.assertEqual(set(destinations),
                             {"agent", "updater", "installed-baseline", "supervisor-versions"})
            legacy_entries = set(destinations) - {"agent"}
            bootstrap._record(old / "prepared.json", {"entries": dict.fromkeys(legacy_entries)})
            with self.assertRaisesRegex(bootstrap.Blocked, "recover_legacy_bootstrap"):
                bootstrap._publication_layout("controller", "prepare")
            work, previous = bootstrap._publication_layout("controller", "recover")
            self.assertEqual(work, old)
            self.assertEqual(set(previous), legacy_entries)
            tx = "a" * 32
            bootstrap._record(old / "request.json", {
                "kind": "DSM928LegacyBootstrap", "transaction_id": tx, "role": "controller",
            })
            bootstrap._record(old / "terminal.json", {
                "phase": "applied", "transaction_id": tx, "live_no_drain_authorized": False,
            })
            repair, current = bootstrap._publication_layout("controller", "prepare")
            self.assertEqual(repair, state / "bootstrap-controller-hybrid")
            self.assertEqual(current, destinations)

    def test_active_mutator_blocks_even_with_empty_queues_then_can_finish(self):
        process = self.start_mutator()
        with self.assertRaisesRegex(bootstrap.Blocked, "mutator_active"):
            self.run_phase("prepare")
        self.assertFalse(self.blocked_admission())
        with self.assertRaisesRegex(bootstrap.Blocked, "already_terminal"):
            self.run_phase("apply")
        self.assertFalse((self.work / "apply.json").exists())
        self.assertEqual((self.destination / "payload").read_text(), "original")
        process.stdin.close()
        self.assertEqual(process.wait(3), 0)
        self.assertEqual(self.run_phase("prepare")["phase"], "prepared")
        self.assertEqual(self.run_phase("apply")["phase"], "applied")
        self.assertEqual((self.destination / "payload").read_text(), "candidate")
        self.assertFalse(self.blocked_admission())

    def test_contested_worker_can_complete_through_controller_http(self):
        lease = bootstrap._load("game-uptime-local-scope-lease.py")
        uid = os.geteuid()
        admission_lock = self.fence.updater
        http_lock = self.work.parent / "http.lock"
        http_lock.touch(mode=0o600)
        acquired = []
        with self.fence.mutator.open("rb") as worker:
            fcntl.flock(worker, fcntl.LOCK_SH | fcntl.LOCK_NB)

            def complete_worker(_):
                self.assertEqual(acquired, [])
                with self.fence._exclusive(admission_lock), self.fence._exclusive(http_lock):
                    fcntl.flock(worker, fcntl.LOCK_UN)

            try:
                with patch.object(lease.time, "sleep", side_effect=complete_worker) as retry:
                    lease._acquire_controller_locks(
                        [(path, uid) for path in (admission_lock, http_lock, self.fence.mutator)],
                        acquired, deadline=time.monotonic() + 2)
                self.assertEqual(retry.call_count, 1)
                self.assertEqual(len(acquired), 3)
            finally:
                for fd in acquired:
                    os.close(fd)

    def test_open_admission_when_queue_is_busy_before_or_after_locking(self):
        self.fence.readiness_blocker = "controller_jobs_not_terminal"
        with self.assertRaisesRegex(bootstrap.Blocked, self.fence.readiness_blocker):
            self.run_phase("prepare")
        self.assertFalse((self.work / "request.json").exists())
        self.assertFalse(self.blocked_admission())
        self.fence.readiness_blocker = None
        self.fence.blocker = "controller_jobs_not_terminal"
        with self.assertRaisesRegex(bootstrap.Blocked, self.fence.blocker):
            self.run_phase("prepare")
        self.assertFalse(self.blocked_admission())
        self.assertEqual(bootstrap._read(self.work / "terminal.json")["phase"], "cancelled")

    def test_rearm_recovered_prepared_preserves_prior_journal_and_candidate(self):
        tx = self.run_phase("prepare")["transaction_id"]
        receipt = self.run_phase("recover")
        candidate = self.runner._paths("snapshot", tx)[1]
        fingerprint = bootstrap._fingerprint(candidate)
        self.assertFalse((self.work / "apply.json").exists())
        self.assertNotEqual(self.run_phase("prepare")["transaction_id"], tx)
        archive = self.work.with_name(self.work.name + "-recovered-" + tx)
        self.assertEqual(bootstrap._read(archive / "terminal.json"), receipt)
        self.assertTrue((archive / "prepared.json").is_file())
        self.assertEqual(bootstrap._fingerprint(candidate), fingerprint)
        self.assertEqual((self.destination / "payload").read_text(), "original")

    def test_rearm_refuses_pending_marker_or_candidate_drift(self):
        tx = self.run_phase("prepare")["transaction_id"]
        self.run_phase("recover")
        self.pending.symlink_to(self.pending.with_suffix(".missing"))
        with self.assertRaisesRegex(bootstrap.Blocked, "archive_unverified"):
            self.run_phase("prepare")
        self.pending.unlink()
        candidate = self.runner._paths("snapshot", tx)[1]
        (candidate / "payload").write_text("drift")
        with self.assertRaisesRegex(bootstrap.Blocked, "recovered_entry_changed"):
            self.run_phase("prepare")
        self.assertTrue((self.work / "terminal.json").is_file())
        self.assertFalse(self.blocked_admission())

    def test_cancel_request_only_while_mutator_busy(self):
        process = self.start_mutator()
        with self.assertRaisesRegex(bootstrap.Blocked, "mutator_active"):
            self.run_phase("prepare")
        result = self.run_phase("cancel")
        self.assertEqual(result["phase"], "cancelled")
        self.assertFalse(result["publication_performed"])
        self.assertFalse(result["live_no_drain_authorized"])
        self.assertFalse(self.blocked_admission())
        self.assertEqual((self.destination / "payload").read_text(), "original")
        self.assertEqual(self.run_phase("recover"), result)
        process.stdin.close()
        self.assertEqual(process.wait(3), 0)
        self.assertEqual(self.run_phase("prepare")["phase"], "prepared")
        self.assertTrue(self.work.with_name(self.work.name + "-cancelled-" +
                                           result["transaction_id"]).is_dir())

    def test_cancel_incomplete_staging_and_rotate(self):
        original = bootstrap._record
        def interrupt(path, *args, **kwargs):
            if path.name == "prepared.json":
                raise OSError("interrupted after staging")
            return original(path, *args, **kwargs)
        with patch.object(bootstrap, "_record", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.run_phase("prepare")
        request = bootstrap._read(self.work / "request.json")
        _, incoming, backup = self.runner._paths("snapshot", request["transaction_id"])
        self.assertTrue(incoming.exists())
        self.assertFalse(backup.exists())
        with patch.object(bootstrap, "_rename", side_effect=OSError("interrupted cancel")):
            with self.assertRaisesRegex(OSError, "interrupted cancel"):
                self.run_phase("cancel")
        self.assertTrue(self.blocked_admission())
        with self.assertRaisesRegex(bootstrap.Blocked, "resume_cancel"):
            self.run_phase("prepare")
        result = self.run_phase("cancel")
        self.assertEqual(result["phase"], "cancelled")
        self.assertFalse(result["publication_performed"])
        self.assertFalse(self.blocked_admission())
        self.assertEqual((self.destination / "payload").read_text(), "original")
        self.assertFalse(incoming.exists())
        self.assertEqual((incoming.with_name(incoming.name + ".cancelled") /
                          "payload").read_text(), "candidate")
        self.assertEqual(self.run_phase("prepare")["phase"], "prepared")

    def test_cancel_incomplete_private_bundle_without_candidate(self):
        def incomplete(*args):
            bundle = self.work / "bundle"
            bundle.mkdir(mode=0o700)
            (bundle / "private").write_text("partial")
            raise OSError("interrupted bundle")
        self.runner.stage_inputs = incomplete
        with self.assertRaisesRegex(OSError, "interrupted bundle"):
            self.run_phase("prepare")
        self.assertEqual(self.run_phase("cancel")["phase"], "cancelled")
        self.assertTrue((self.work / "bundle/private").exists())
        self.assertFalse(self.blocked_admission())

    def test_cancel_incomplete_staging_refuses_drift(self):
        original = bootstrap._record
        def interrupt(path, *args, **kwargs):
            if path.name == "prepared.json":
                raise OSError("interrupted after staging")
            return original(path, *args, **kwargs)
        with patch.object(bootstrap, "_record", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.run_phase("prepare")
        (self.destination / "payload").write_text("unexpected")
        with self.assertRaisesRegex(bootstrap.Blocked, "staged_state_changed"):
            self.run_phase("cancel")
        self.assertTrue(self.blocked_admission())

    def test_cancel_refuses_prepared_transaction(self):
        self.run_phase("prepare")
        with self.assertRaisesRegex(bootstrap.Blocked, "cancel_requires_request_only"):
            self.run_phase("cancel")
        self.assertTrue(self.blocked_admission())

    def test_reacquisition_and_unknown_mutators_block_apply(self):
        self.run_phase("prepare")
        self.fence.blocker = "uncovered_legacy_unit:new-mutator.service"
        with self.assertRaisesRegex(bootstrap.Blocked, "uncovered"):
            self.run_phase("apply")
        self.fence.blocker = None
        self.fence.generation += 1
        with self.assertRaisesRegex(bootstrap.Blocked, "witness_changed"):
            self.run_phase("apply")
        self.assertTrue(self.blocked_admission())
        self.assertFalse((self.work / "apply.json").exists())

    def test_recover_after_exchange_before_backup_rename(self):
        self.run_phase("prepare")
        with patch.object(bootstrap, "_rename", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.run_phase("apply")
        self.assertEqual((self.destination / "payload").read_text(), "candidate")
        self.assertTrue(self.blocked_admission())
        with self.assertRaisesRegex(bootstrap.Blocked, "requires_fresh_prepare"):
            self.run_phase("apply")
        self.now += 901
        self.assertEqual(self.run_phase("recover")["phase"], "recovered")
        self.assertEqual((self.destination / "payload").read_text(), "original")
        self.assertFalse(self.blocked_admission())
        self.assertEqual(self.run_phase("recover")["phase"], "recovered")

    def test_interrupted_controller_publication_rolls_back_hybrid_and_updater(self):
        sources, destinations = {}, {}
        for name in ("agent", "updater", "installed-baseline", "supervisor-versions"):
            sources[name] = self.work.parent / ("source-" + name)
            destinations[name] = self.work.parent / ("installed-" + name)
            sources[name].mkdir(mode=0o755)
            destinations[name].mkdir(mode=0o755)
            (sources[name] / "payload").write_text("candidate-" + name)
            (destinations[name] / "payload").write_text("original-" + name)
        self.runner.stage_inputs = lambda *_: (sources, {"review": "fixture"})
        self.runner.destinations = destinations
        self.runner.run("controller", "prepare")
        rename = bootstrap._rename

        def interrupted(source, target):
            if target.name.startswith(".installed-updater.backup-"):
                raise OSError("interrupted updater publication")
            return rename(source, target)

        with patch.object(bootstrap, "_rename", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted updater"):
                self.runner.run("controller", "apply")
        self.assertEqual((destinations["agent"] / "payload").read_text(), "candidate-agent")
        self.assertTrue(self.blocked_admission())
        for _ in range(2):
            self.assertEqual(self.runner.run("controller", "recover")["phase"], "recovered")
            for name, destination in destinations.items():
                self.assertEqual((destination / "payload").read_text(), "original-" + name)
            self.assertFalse(self.blocked_admission())

    def test_pending_marker_blocks_after_runtime_hold_is_lost(self):
        self.run_phase("prepare")
        self.hold.unlink()
        self.assertTrue(self.blocked_admission())
        with self.assertRaises(FileNotFoundError):
            self.run_phase("apply")
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.run_phase("recover")["phase"], "recovered")
        self.assertFalse(self.blocked_admission())

    def test_recover_after_pending_is_written_before_runtime_hold(self):
        original_record = bootstrap._record

        def interrupt(path, *args, **kwargs):
            if path == self.hold:
                raise OSError("interrupted before runtime hold")
            return original_record(path, *args, **kwargs)

        with patch.object(bootstrap, "_record", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.run_phase("prepare")
        self.assertTrue(self.blocked_admission())
        self.assertFalse(self.hold.exists())
        self.assertEqual(self.run_phase("recover")["phase"], "recovered")
        self.assertFalse(self.blocked_admission())
        self.assertEqual((self.destination / "payload").read_text(), "original")

    def test_apply_rejects_replaced_admission_inodes(self):
        self.run_phase("prepare")
        for lock in (self.fence.updater, self.fence.mutator):
            with self.subTest(lock=lock.name):
                previous = lock.with_suffix(".previous")
                lock.rename(previous)
                lock.touch(mode=0o600)
                with self.assertRaisesRegex(bootstrap.Blocked, "witness_changed"):
                    self.run_phase("apply")
                previous.replace(lock)
        self.assertFalse((self.work / "apply.json").exists())
        self.assertTrue(self.blocked_admission())


class FinalizationAdmissionTest(unittest.TestCase):
    def test_closed_hold_never_acquires_shared_lock(self):
        with patch.object(admission, "observe", return_value={"active": True}), \
                patch.object(finalization, "shared_finalization_lock") as shared:
            with finalization.tracked_agent_operation() as allowed:
                self.assertFalse(allowed)
                shared.assert_not_called()

    def test_hold_race_releases_shared_before_denied_caller(self):
        events = []

        @contextmanager
        def shared():
            events.append("acquire")
            try:
                yield True
            finally:
                events.append("release")

        with patch.object(admission, "observe", side_effect=[{"active": False}, {"active": True}]), \
                patch.object(finalization, "shared_finalization_lock", shared):
            with finalization.tracked_agent_operation() as allowed:
                self.assertFalse(allowed)
                self.assertEqual(events, ["acquire", "release"])

    def test_bounded_kernel_wait_times_out_then_acquires(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "private"
            root.mkdir(mode=0o700)
            path = root / "finalization.lock"
            path.touch(mode=0o660)
            path.chmod(0o660)
            kwargs = {"path": path, "trusted_uid": path.stat().st_uid,
                      "group_gid": path.stat().st_gid, "wait_seconds": 0.1}
            with path.open("rb") as holder:
                fcntl.flock(holder, fcntl.LOCK_SH)
                start = time.monotonic()
                with self.assertRaisesRegex(finalization.FinalizationFenceUnavailable,
                                            "finalization_lock_busy"):
                    with finalization.exclusive_finalization_lock(**kwargs):
                        self.fail("shared owner was not drained")
                self.assertLess(time.monotonic() - start, 2)
            with finalization.exclusive_finalization_lock(**kwargs):
                pass


class LegacyContractTest(unittest.TestCase):
    def test_legacy_bytecode_dropin_preserves_signed_command_order_and_flags(self):
        original = (b"[Service]\nExecStartPre=+/usr/bin/python3 -I /opt/provision.py --first\n"
                    b"ExecStartPre=+/usr/bin/python3 -I /opt/provision.py --second\n"
                    b"ExecStart=/usr/bin/python3 /opt/restore.py %i\n")
        self.assertEqual(bootstrap.legacy.bytecode_dropin(original), (
            b"[Service]\nEnvironment=PYTHONDONTWRITEBYTECODE=1\nExecStartPre=\n"
            b"ExecStartPre=+/usr/bin/python3 -B -I /opt/provision.py --first\n"
            b"ExecStartPre=+/usr/bin/python3 -B -I /opt/provision.py --second\n"
            b"ExecStart=\nExecStart=/usr/bin/python3 -B /opt/restore.py %i\n"))
        with self.assertRaisesRegex(bootstrap.Blocked, "unverified_legacy_python_command"):
            bootstrap.legacy.bytecode_dropin(original.replace(b"/usr/bin/python3", b"/bin/sh"))

    def test_scheduler_gate_requires_exact_identity_and_retained_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = root / "proc"
            proc.mkdir()
            uid = os.getuid() or 996
            lock = root / "scheduler_worker.lock"
            lock.touch(mode=0o600)
            if os.getuid() == 0:
                os.chown(lock, uid, os.getgid())
            group = b"/system.slice/dsm-dashboard-worker.service"
            gate = b"/opt/dsm/dashboard/workers/maintenance_hold_gate.py"
            scheduler = b"/opt/dsm/dashboard/workers/scheduler_worker.sh"
            argv = [b"python3", b"-B", gate, b"--scheduler-tick"]
            def process(pid, parent, ticks, args):
                p = proc / str(pid)
                p.mkdir()
                fields = ["S", str(parent)] + ["0"] * 17 + [str(ticks)]
                (p / "stat").write_text(f"{pid} (fixture) " + " ".join(fields))
                (p / "status").write_text("Uid: " + " ".join([str(uid)] * 4))
                (p / "cgroup").write_bytes(b"0::" + group + b"\n")
                (p / "cmdline").write_bytes(b"\0".join(args) + b"\0")
                return p
            parent = process(111, 1, 100, [b"bash", scheduler, b"daemon"])
            child = process(222, 111, 200, argv)
            (child / "exe").symlink_to("/usr/bin/python3")
            fence = bootstrap.legacy.InstalledFence(
                "controller", (SimpleNamespace(WORKER_LOCK_DIR=root,
                    _mutator_bytes=lambda *a, **k: (b"verified", 0)),
                    None, None, None, None, None), root, None)
            daemons = ((), (), (("scheduler_worker", 111, 100),))
            with lock.open("rb") as stream:
                fd = stream.fileno()
                fcntl.flock(fd, fcntl.LOCK_EX)
                def covered(args=argv, groups={group}, lock_fd=fd):
                    return fence._scheduler_gate_covered(
                        child, args, groups, daemons, uid=uid, lock_fd=lock_fd)
                self.assertTrue(covered())
                self.assertFalse(covered(lock_fd=None))
                self.assertFalse(covered(args=argv + [b"--once"]))
                self.assertFalse(covered(groups={b"/other.slice"}))
                for shell in (b"bash", b"/bin/bash", b"/usr/bin/bash"):
                    (parent / "cmdline").write_bytes(
                        b"\0".join([shell, scheduler, b"daemon"]) + b"\0")
                    self.assertTrue(covered())
                for args in ([b"bash", scheduler],
                             [b"bash", scheduler, b"--once"],
                             [b"bash", scheduler, b"daemon", b"extra"]):
                    (parent / "cmdline").write_bytes(b"\0".join(args) + b"\0")
                    self.assertFalse(covered())
                (parent / "cmdline").write_bytes(
                    b"\0".join([b"bash", scheduler, b"daemon"]) + b"\0")
                with patch.object(fence.scope, "_mutator_bytes",
                                  side_effect=[(b"changed", 0), (b"signed", 0)]):
                    self.assertFalse(covered())
                (parent / "stat").write_text("111 (fixture) S 1 " +
                    " ".join(["0"] * 17 + ["101"]))
                self.assertFalse(covered())


    def test_unknown_installed_unit_fails_even_with_empty_live_listing(self):
        scope = SimpleNamespace(_systemd_read=lambda verb, *_: (
            "dsm-extra-mutation.service disabled -\n" if verb == "list-unit-files" else ""))
        fence = bootstrap.legacy.InstalledFence(
            "controller", (scope, None, None, None, None, None), ROOT, {})
        with self.assertRaisesRegex(bootstrap.Blocked, "uncovered_legacy_unit:dsm-extra-mutation"):
            fence._installed_units(bootstrap.legacy.CONTROLLER_SERVICES)

    def test_reviewed_agent_steam_dropin_is_pinned_and_rejects_extra_directives(self):
        legacy = bootstrap.legacy
        with tempfile.TemporaryDirectory() as temp:
            units = Path(temp)
            unit = "capivara-agent.service"
            folder = units / (unit + ".d")
            folder.mkdir(mode=0o755)
            fragment = units / unit
            fragment.write_bytes(b"fixture")
            steam = folder / "30-steam-account.conf"
            steam.write_text('[Service]\nEnvironment="DSM_STEAM_USER=fixture_user"\n')
            def show(*args):
                return "\n".join(("LoadState=loaded", "FragmentPath=" + str(fragment),
                    "NeedDaemonReload=no", "KillMode=control-group",
                    "DropInPaths=" + " ".join(str(p) for p in sorted(folder.glob("*.conf")))))
            scope = SimpleNamespace(_systemd_read=show,
                _mutator_bytes=lambda path, owner=None: (path.read_bytes(), path.stat().st_ctime_ns))
            fence = legacy.InstalledFence("agent", (scope, None, None, None, None, None), ROOT, {})
            original = Path.lstat
            def lstat(path):
                info = original(path)
                if path == folder:
                    return SimpleNamespace(st_mode=info.st_mode, st_uid=0)
                return info
            with patch.object(legacy, "UNITS", units), patch.object(Path, "lstat", lstat):
                self.assertEqual(len(fence._unit(unit, b"fixture")), 1)
                steam.write_text(steam.read_text() + "ExecStart=/bin/false\n")
                with self.assertRaisesRegex(bootstrap.Blocked, "unverified_rc9_agent_dropin"):
                    fence._unit(unit, b"fixture")

    def test_reviewed_worker_dropins_are_pinned_and_unknown_or_changed_block(self):
        legacy = bootstrap.legacy
        with tempfile.TemporaryDirectory() as temp:
            units = Path(temp)
            unit = "dsm-dashboard-worker.service"
            folder = units / (unit + ".d")
            folder.mkdir(mode=0o755)
            fragment = units / unit
            fragment.write_bytes(b"fixture")
            profiles = {
                "40-hybrid-backup-restore.conf":
                    "Environment=CAPIVARA_BACKUP_RESTORE_UNIT_TEMPLATE=dsm-hybrid-agent-backup-restore@{command_id}.service",
                "45-hybrid-native-command.conf":
                    "Environment=CAPIVARA_NATIVE_COMMAND_UNIT_TEMPLATE=dsm-hybrid-agent-native-command@{command_id}.service",
                "30-backup-retention.conf": "Environment=DSM_TRACKED_BACKUP_RETENTION_ENABLED=1",
            }
            for name, value in profiles.items():
                (folder / name).write_text("[Service]\n" + value + "\n")
            def show(*args):
                return "\n".join(("LoadState=loaded", "FragmentPath=" + str(fragment),
                    "NeedDaemonReload=no", "KillMode=control-group",
                    "DropInPaths=" + " ".join(str(p) for p in sorted(folder.glob("*.conf")))))
            scope = SimpleNamespace(_systemd_read=show,
                _mutator_bytes=lambda path, owner=None: (path.read_bytes(), path.stat().st_ctime_ns))
            fence = legacy.InstalledFence("controller", (scope, None, None, None, None, None), ROOT, {})
            # CI runs unprivileged; only the directory owner observation is
            # substituted. The real bytes and inode identities are checked.
            original = Path.lstat
            def lstat(path):
                info = original(path)
                if path == folder:
                    return SimpleNamespace(st_mode=info.st_mode, st_uid=0)
                return info
            with patch.object(legacy, "UNITS", units), patch.object(Path, "lstat", lstat):
                first = fence._unit(unit, b"fixture")
                self.assertEqual(len(first), 3)
                extra = folder / "70-workshop-update-detection.conf"
                extra.write_text("[Service]\nEnvironment=DSM_WORKSHOP_UPDATE_DETECTION_ENABLED=1\n")
                self.assertNotEqual(first, fence._unit(unit, b"fixture"))
                extra.write_text("[Service]\nExecStart=/bin/false\n")
                with self.assertRaisesRegex(bootstrap.Blocked, "unverified_rc12_dropin"):
                    fence._unit(unit, b"fixture")
                extra.unlink()
                unknown = folder / "99-unknown.conf"
                unknown.touch()
                with self.assertRaisesRegex(bootstrap.Blocked, "unverified_rc12_controller_unit"):
                    fence._unit(unit, b"fixture")
                unknown.unlink()
                (folder / "60-minecraft005-migration.conf").touch()
                with self.assertRaisesRegex(bootstrap.Blocked, "migration_requires_review"):
                    fence._unit(unit, b"fixture")

    @unittest.skipUnless(shutil.which("node"), "Node is required for the polkit rule fixture")
    def test_rc12_direct_systemd_admission_rule(self):
        source = ROOT / "update-manager/game-uptime-bootstrap-polkit.rules"
        program = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
let rule, held = false;
const polkit = {
    addRule: callback => { rule = callback; },
    Result: {YES: 'yes', NO: 'no'},
    spawn: args => {
        const script = args[2];
        assert.ok(script.includes('no-drain-pending.json'));
        assert.ok(script.includes('no-drain-maintenance.json'));
        if (held) throw Error('marker exists');
    }
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), {polkit});
function check(unit, verb, user = 'dsm') {
    const values = {unit, verb};
    return rule({id: 'org.freedesktop.systemd1.manage-units',
                 lookup: name => values[name]}, {user});
}
const game = 'capivara-instance-dayz-002.service';
const probe = 'dsm928-bootstrap-policy-probe.service';
assert.equal(check(game, 'stop'), undefined);
assert.equal(check(probe, 'dsm928-bootstrap-probe'), 'no');
held = true;
assert.equal(check(game, 'stop'), 'no');
assert.equal(check(game, 'restart'), 'no');
assert.equal(check('capivara-agent-materialize@dayz-002.service', 'start'), 'no');
assert.equal(check('dsm-hybrid-agent-native-command@dayz-002.service', 'start'), 'no');
assert.equal(check(probe, 'dsm928-bootstrap-probe'), 'yes');
assert.equal(check('ssh.service', 'restart'), undefined);
"""
        subprocess.run(["node", "-e", program, str(source)], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
