"""Opt-in disposable chroot rehearsal: actual kernel locks, real unlink/fsync.

All fixed installed paths resolve INSIDE a newly created private chroot.
Systemd/process observations are injected; no host service is inspected or
controlled. Run as root in CI or with an isolated user namespace locally.
"""
import fcntl
import encodings.ascii  # preload before chroot without a system Python tree
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ENABLED = os.environ.get("CAPIVARA_DSM928_ARCHIVED_RELEASE_E2E") == "1"


@unittest.skipUnless(ENABLED, "opt-in private chroot rehearsal")
class ArchivedReleaseChrootRehearsal(unittest.TestCase):
    def setUp(self):
        self.assertEqual(os.geteuid(), 0, "root or mapped root required")
        self.assertTrue(hasattr(os, "chroot") and hasattr(os, "fork"))
        runtime = str(ROOT / "agents/linux/runtime")
        sys.path.insert(0, runtime)
        self.addCleanup(sys.path.remove, runtime)
        import game_uptime_hold_coordinator as coordinator
        import game_uptime_ssh_transport  # preload dependencies before chroot
        import game_uptime_privileged_flock
        import game_uptime_finalization_flock
        self.c = coordinator
        self.temp = tempfile.TemporaryDirectory(prefix="dsm928-archive-rehearsal-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.assertEqual(self.root.stat().st_uid, 0)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.agent_id = getattr(self, "AGENT_ID", "standalone")
        self.tx = "a" * 32
        self.scope = {"transaction_id": self.tx, "release_sha256": "b" * 64,
                      "issued_at": 1000, "expires_at": 1900,
                      "expected_agent_ids": list(getattr(self, "AGENT_IDS", ["hybrid", "standalone"]))}
        self.decision = getattr(self, "DECISION", {"outcome": "verified", "journal_sha256": "c" * 64})
        self.confirmation = self.c._installed_confirmation(
            self.scope, "hybrid", self.scope["expected_agent_ids"], **self.decision)
        self.digest = hashlib.sha256(self.c._recovery_bytes(self.confirmation)).hexdigest()
        self.state = "/var/lib/capivara-dsm-928"
        self.run = "/run/capivara-dsm"
        for directory in ("etc", "run/capivara-dsm", "var/lib/capivara-dsm-928"):
            (self.root / directory).mkdir(parents=True, mode=0o755)
        (self.root / "etc/group").write_text("capivara-agent:x:0:\n")
        (self.root / "etc/nsswitch.conf").write_text("group: files\n")
        self.lock_paths = [self.state + "/updater-admission.lock",
                           self.run + "/agent-finalization-operations.lock",
                           self.run + "/agent-privileged-operations.lock"]
        for path, mode in zip(self.lock_paths, (0o600, 0o660, 0o600)):
            target = self.path(path)
            target.touch()
            target.chmod(mode)
        self.sentinels = self.c._recovery_expected_sentinels(self.scope)
        self.sentinel_paths = {name: (self.run if name == "no-drain-maintenance.json" else self.state) + "/" + name
                               for name in self.sentinels}
        for name, body in self.sentinels.items():
            self.write(self.sentinel_paths[name], body,
                       0o644 if name in ("no-drain-maintenance.json", "no-drain-release-binding.json") else 0o600)
        terminal = self.c._agent_terminal_payload(self.scope, self.agent_id, self.decision)
        evidence = {}
        for name, body in self.sentinels.items():
            raw = self.c._recovery_bytes(body)
            evidence[name] = {"content": raw.decode(), "sha256": hashlib.sha256(raw).hexdigest()}
        archive = {"kind": "DSM928ArchivedInstalledHold", "schema_version": 1,
                   "transaction_id": self.tx, **self.decision,
                   "confirmation_sha256": self.digest, "evidence": evidence,
                   "live_no_drain_authorized": False}
        self.write(self.state + "/terminal-" + self.tx + ".json", terminal, 0o600)
        self.write(self.state + "/terminal-confirmation-" + self.tx + ".json", self.confirmation, 0o600)
        self.write(self.state + "/released-" + self.tx + ".json", archive, 0o600)
        for prefix, kind in (("game-witness-", "DSM928InstalledGameIdentityWitness"),
                             ("agent-daemon-witness-", "DSM928InstalledStandaloneAgentWitness")):
            self.write(self.state + "/" + prefix + self.tx + ".json",
                       {"kind": kind, "schema_version": 1, "transaction_id": self.tx,
                        "release_sha256": self.scope["release_sha256"], "agent_id": self.agent_id,
                        "snapshot": {"original_boot": "fixture"}, "live_no_drain_authorized": False}, 0o600)
        self.write(self.state + "/quiescence-ack-" + self.tx + ".json",
                   {"kind": "DSM928AgentQuiescenceAck", "schema_version": 1, **self.scope,
                    "agent_id": self.agent_id, "cooperating_local_lock_families_retained": 2,
                    "persistent_hold_prepared": True, "managed_systemd_work_quiescent": True,
                    "managed_cron_inventory_clear": True, "live_no_drain_authorized": False}, 0o600)
        self.immutable = self.immutable_bytes()
        self.lock_inodes = [self.path(path).stat().st_ino for path in self.lock_paths]

    def path(self, path):
        return self.root / path.lstrip("/")

    def write(self, path, value, mode):
        target = self.path(path)
        target.write_bytes(self.c._recovery_bytes(value))
        target.chmod(mode)

    def immutable_bytes(self):
        return {path.name: path.read_bytes() for path in sorted(self.path(self.state).glob("*-" + self.tx + ".json"))}

    def assert_preserved(self):
        self.assertEqual(self.immutable_bytes(), self.immutable)
        self.assertEqual([self.path(path).stat().st_ino for path in self.lock_paths], self.lock_inodes)

    def remaining(self):
        return [name for name in self.c._ARCHIVED_RELEASE_ORDER if self.path(self.sentinel_paths[name]).exists()]

    def invoke(self, *, crash_after=None, close_fd=None):
        """Fork before chroot; child cannot address the host's installed paths."""
        reader, writer = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(reader)
            if close_fd is not None:
                os.close(close_fd)
            try:
                os.chroot(self.root)
                os.chdir("/")
                # Deliberate boundary: actual lock, trusted-file and unlink/fsync
                # implementations are unchanged; no host systemd calls.
                self.c._check_installed_systemd_work = lambda: None
                self.c._installed_game_snapshot = lambda: {"boot_id": "new-boot", "units": []}
                self.c._installed_agent_daemon_snapshot = lambda: {"pid": 123, "start_ticks": 456}
                if crash_after is not None:
                    real_fsync = os.fsync
                    calls = 0
                    def interrupt(fd):
                        nonlocal calls
                        real_fsync(fd)
                        calls += 1
                        if calls == crash_after:
                            os._exit(97)
                    os.fsync = interrupt
                result = self.c.finalize_archived_standalone_recovery(self.tx, self.agent_id, self.digest)
                os.write(writer, json.dumps(result).encode())
                os._exit(0)
            except (OSError, RuntimeError, ValueError) as exc:
                os.write(writer, json.dumps({"blocked": str(exc), "type": type(exc).__name__}).encode())
                os._exit(2)
            except BaseException as exc:
                os.write(writer, json.dumps({"unexpected": repr(exc)}).encode())
                os._exit(3)
        os.close(writer)
        with os.fdopen(reader, "rb") as pipe:
            raw = pipe.read()
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status), json.loads(raw) if raw else None

    def test_three_independent_contended_kernel_locks_block_without_mutation(self):
        for path in self.lock_paths:
            with self.subTest(lock=path):
                fd = os.open(self.path(path), os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    code, result = self.invoke(close_fd=fd)
                    self.assertEqual(code, 2, result)
                    self.assertIn("busy", result["blocked"])
                finally:
                    os.close(fd)
                self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER))
                self.assert_preserved()
        code, result = self.invoke()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["removed_sentinels"], list(self.c._ARCHIVED_RELEASE_ORDER))
        self.assert_preserved()

    def test_crash_after_first_fsync_then_resume_with_pending_last(self):
        code, result = self.invoke(crash_after=1)
        self.assertEqual((code, result), (97, None))
        self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER[1:]))
        self.assert_preserved()
        code, result = self.invoke(crash_after=1)
        self.assertEqual((code, result), (97, None))
        self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER[2:]))
        self.assert_preserved()
        code, result = self.invoke(crash_after=1)
        self.assertEqual((code, result), (97, None))
        self.assertEqual(self.remaining(), ["no-drain-pending.json"])
        self.assert_preserved()
        code, result = self.invoke(crash_after=1)
        self.assertEqual((code, result), (97, None))
        self.assertEqual(self.remaining(), [])
        self.assert_preserved()
        code, result = self.invoke()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "archived_release_already_complete")
        self.assertEqual(result["removed_sentinels"], [])
        self.assertFalse(result["original_game_uptime_verified"])
        self.assert_preserved()

    def test_missing_lock_is_not_provisioned_and_unsafe_sentinel_is_not_removed(self):
        binding = self.path(self.sentinel_paths["no-drain-release-binding.json"])
        binding.chmod(0o666)
        code, result = self.invoke()
        self.assertEqual(code, 2, result)
        self.assertIn("mode_invalid", result["blocked"])
        self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER))
        binding.chmod(0o644)
        # A symlink to a genuine artifact is not a trustworthy sentinel.
        real = binding.with_name("fixture-binding-original.json")
        binding.rename(real)
        binding.symlink_to(real.name)
        code, result = self.invoke()
        self.assertEqual(code, 2, result)
        self.assertTrue(binding.is_symlink())
        self.assert_preserved()
        binding.unlink()
        real.rename(binding)
        missing = self.path(self.lock_paths[0])
        missing.unlink()
        code, result = self.invoke()
        self.assertEqual(code, 2, result)
        self.assertFalse(missing.exists())
        self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER))
        self.assertEqual(self.immutable_bytes(), self.immutable)

    def test_volatile_marker_loss_and_corrupt_binding_remain_blocked(self):
        self.path(self.sentinel_paths["no-drain-maintenance.json"]).unlink()
        binding = self.sentinel_paths["no-drain-release-binding.json"]
        self.write(binding, {**self.sentinels["no-drain-release-binding.json"], "release_sha256": "f"*64}, 0o644)
        code, result = self.invoke()
        self.assertEqual(code, 2, result)
        self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER[1:]))
        self.assert_preserved()
        self.write(binding, self.sentinels["no-drain-release-binding.json"], 0o644)
        code, result = self.invoke()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["removed_sentinels"], list(self.c._ARCHIVED_RELEASE_ORDER[1:]))
        self.assertFalse(result["lease_renewed"])
        self.assert_preserved()


@unittest.skipUnless(ENABLED, "opt-in private chroot rehearsal")
class ArchivedControllerChrootRehearsal(unittest.TestCase):
    """Exercise the exact Controller owner with fixed paths inside a chroot.

    Kernel locks, journal reader, product-byte reconciliation and unlink/fsync
    remain real. Systemd/DB/SSH and signature trust are fixture observations.
    A single-UID local user namespace can explicitly simulate only lock owner
    metadata; CI running as root must use real separate-UID lock ownership.
    """
    path = ArchivedReleaseChrootRehearsal.path
    write = ArchivedReleaseChrootRehearsal.write
    immutable_bytes = ArchivedReleaseChrootRehearsal.immutable_bytes

    def setUp(self):
        import importlib.util
        from importlib.machinery import SourceFileLoader
        ArchivedReleaseChrootRehearsal.setUp(self)
        def load(name):
            loader = SourceFileLoader("rehearsal_" + name.replace("-", "_"), str(ROOT / "update-manager" / name))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            module = importlib.util.module_from_spec(spec)
            loader.exec_module(module)
            return module
        self.owner = load("game-uptime-installed-transaction.py")
        self.lease = load("game-uptime-local-scope-lease.py")
        self.plan = load("game-uptime-plan.py")
        self.uid = 1001
        self.mapped = os.environ.get("CAPIVARA_DSM928_MAPPED_ROOT_FIXTURE") == "1"
        if self.mapped:
            mapping = Path("/proc/self/uid_map").read_text().split()
            self.assertEqual(len(mapping), 3)
            self.assertEqual((mapping[0], mapping[2]), ("0", "1"))
        workers = self.path(self.run + "/worker-operations")
        workers.mkdir(mode=0o755)
        self.controller_locks = [self.run + "/controller-agent-http-admission.lock",
                                 self.run + "/controller-agent-http.lock",
                                 *(self.run + "/worker-operations/" + name + ".lock" for name in self.lease.WORKERS)]
        for path in self.controller_locks:
            lock = self.path(path)
            lock.touch()
            lock.chmod(0o600)
            if not self.mapped:
                os.chown(lock, self.uid, self.uid)
        self.lock_paths += self.controller_locks
        self.lock_inodes = [self.path(path).stat().st_ino for path in self.lock_paths]
        self.controller_inodes = {(self.path(path).stat().st_dev, self.path(path).stat().st_ino) for path in self.controller_locks}
        workspace = self.state + "/transaction-" + self.tx
        self.path(workspace).mkdir(mode=0o700)
        self.boot = "22222222-2222-2222-2222-222222222222"
        self.path("/proc/sys/kernel/random").mkdir(parents=True)
        self.path("/proc/sys/kernel/random/boot_id").write_text(self.boot + "\n")
        for folder in ("/usr/local/libexec/capivara-dsm-928-updater/update-manager",
                       "/usr/local/libexec/capivara-dsm-928-agent", "/opt/dsm",
                       self.state + "/installed-baseline/payload"):
            self.path(folder).mkdir(parents=True, exist_ok=True)
        snapshot = self.path("/usr/local/libexec/capivara-dsm-928-updater/update-manager")
        for filename in ("game-uptime-installed-transaction.py", "game-uptime-local-scope-lease.py",
                         "game-uptime-plan.py"):
            target = snapshot / filename
            target.write_bytes((ROOT / "update-manager" / filename).read_bytes())
            target.chmod(0o644)
        for folder in ("/opt/dsm", self.state + "/installed-baseline/payload"):
            self.write(folder + "/release-manifest.json", {"version": "fixture"}, 0o644)
            self.path(folder + "/version").write_text("2.0.133-fixture\n")
            self.path(folder + "/version").chmod(0o644)
        identity = [self.uid, self.uid]
        admission = {"kind": "DSM928InstalledAdmission", "schema_version": 1, "scope": self.scope,
                     "local_hybrid_agent_id": "hybrid", "product_identity": identity,
                     "product_file_journal_sha256": None, "planned_paths": ["version"],
                     "restart_required": False, "live_no_drain_authorized": False}
        self.write(workspace + "/admission.json", admission, 0o600)
        product = {"kind": "DSM928ProductFileTransaction", "schema_version": 1,
                   "transaction_id": self.tx, "release_sha256": self.scope["release_sha256"],
                   "product_identity": identity, "installed_execution": True,
                   "entries": [{"path": "version", "before": {}, "after": {}}], "live_no_drain_authorized": False}
        self.write(workspace + "/dsm928-product-files.json", product, 0o600)
        report = {"kind": "DSM928InstalledUptimeTransaction", "schema_version": 2, "scope": self.scope,
                  "local_hybrid_agent_id": "hybrid", "product_identity": identity,
                  "product_file_journal_sha256": hashlib.sha256(self.c._recovery_bytes(product)).hexdigest(),
                  "recovery_mode": "product_transaction", "status": "verified", "live_no_drain_authorized": False}
        self.write(workspace + "/game-uptime-transaction.json", report, 0o600)
        self.decision = {"outcome": "verified", "journal_sha256": hashlib.sha256(self.c._recovery_bytes(report)).hexdigest()}
        binding = {key: self.scope[key] for key in ("transaction_id", "release_sha256", "issued_at", "expires_at")}
        self.write(self.state + "/distributed-transaction-" + self.tx + ".json",
                   {"kind": "DSM928DistributedTransaction", "schema_version": 1, **binding,
                    "participant_agent_ids": self.scope["expected_agent_ids"], "local_hybrid_agent_id": "hybrid",
                    "standalone_agent_ids": self.scope["expected_agent_ids"][1:], "live_no_drain_authorized": False}, 0o600)
        for phase, prefix in (("prepared", "distributed-prepared-"), ("apply_started", "distributed-apply-started-")):
            self.write(self.state + "/" + prefix + self.tx + ".json",
                       {"kind": "DSM928DistributedPhase", "schema_version": 1,
                        "transaction_id": self.tx, "release_sha256": self.scope["release_sha256"],
                        "participant_agent_ids": self.scope["expected_agent_ids"], "phase": phase,
                        "live_no_drain_authorized": False}, 0o600)
        self.write(self.state + "/game-witness-" + self.tx + ".json",
                   {"kind": "DSM928InstalledGameIdentityWitness", "schema_version": 1,
                    "transaction_id": self.tx, "release_sha256": self.scope["release_sha256"], "agent_id": "hybrid",
                    "snapshot": {"boot_id": "11111111-1111-1111-1111-111111111111", "units": []},
                    "live_no_drain_authorized": False}, 0o600)
        self.write(self.state + "/daemon-witness-" + self.tx + ".json",
                   {"kind": "DSM928InstalledDaemonInventoryWitness", "schema_version": 1, **self.scope,
                    "local_hybrid_agent_id": "hybrid", "controller_uid": self.uid,
                    "inventory_sha256": "c"*64, "live_no_drain_authorized": False}, 0o600)
        for agent_id in self.scope["expected_agent_ids"][1:]:
            ack = {"kind": "DSM928AgentQuiescenceAck", "schema_version": 1,
                   **self.scope, "agent_id": agent_id, "cooperating_local_lock_families_retained": 2,
                   "persistent_hold_prepared": True, "managed_systemd_work_quiescent": True,
                   "managed_cron_inventory_clear": True, "live_no_drain_authorized": False}
            self.write(self.state + "/distributed-ack-" + self.tx + "-" + agent_id + ".json",
                       {"kind": "DSM928ControllerReceivedAgentAck", "schema_version": 1, **binding,
                        "agent_id": agent_id, "recovery_scope": True,
                        "ack": {**ack, "sha256": hashlib.sha256(self.c._recovery_bytes(ack)).hexdigest()},
                        "live_no_drain_authorized": False}, 0o600)
        self.write(self.state + "/distributed-local-ack-" + self.tx + ".json",
                   {"kind": "DSM928ControllerQuiescenceAck", "schema_version": 1, **binding,
                    "local_hybrid_agent_id": "hybrid", "expected_agent_ids": self.scope["expected_agent_ids"],
                    "controller_registry_inventory_matched": True, "controller_worker_flocks_retained": True,
                    "managed_mutator_coverage_clear": True, "managed_systemd_work_quiescent": True,
                    "live_no_drain_authorized": False}, 0o600)
        # Replace the standalone archive from the common setup with the
        # exact Controller archive (which has no confirmation digest field).
        archive_path = self.state + "/released-" + self.tx + ".json"
        archive = json.loads(self.path(archive_path).read_bytes())
        archive.pop("confirmation_sha256")
        archive.update(self.decision)
        self.write(archive_path, archive, 0o600)
        self.digest = hashlib.sha256(self.c._recovery_bytes(archive)).hexdigest()
        self.immutable = self.immutable_controller()

    def immutable_controller(self):
        excluded = {self.path(path) for path in self.sentinel_paths.values()} | {self.path(path) for path in self.lock_paths}
        return {str(path.relative_to(self.root)): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file() and path not in excluded}

    def assert_preserved(self):
        self.assertEqual(self.immutable_controller(), self.immutable)
        self.assertEqual([self.path(path).stat().st_ino for path in self.lock_paths], self.lock_inodes)

    def remaining(self):
        return [name for name in self.c._ARCHIVED_RELEASE_ORDER if self.path(self.sentinel_paths[name]).exists()]

    def invoke(self, *, crash_after=None, close_fd=None, remote_lost=False, signature_bad=False, protocol_channels=None, archive_only=False, reboot_archive=False, baseline_digest=None, admission_abort=False, restored_product=False, inspect_mixed=False,
               distributed_terminal=False):
        from contextlib import nullcontext, contextmanager
        import time
        from types import SimpleNamespace
        import game_uptime_ssh_transport as transport
        reader, writer = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(reader)
            if close_fd is not None:
                os.close(close_fd)
            try:
                os.chroot(self.root)
                os.chdir("/")
                if self.mapped:
                    # Local namespace has only UID 0 mapped; simulate owner
                    # metadata for these exact fixture lock inodes only.
                    # Normal CI never enters this branch.
                    real_lstat, real_fstat = Path.lstat, os.fstat
                    class OwnerView:
                        def __init__(self, info):
                            self.info = info
                        def __getattr__(self, key):
                            return self.uid if key == "st_uid" else getattr(self.info, key)
                        uid = self.uid
                    def view(info):
                        return OwnerView(info) if (info.st_dev, info.st_ino) in self.controller_inodes else info
                    Path.lstat = lambda path: view(real_lstat(path))
                    os.fstat = lambda fd: view(real_fstat(fd))
                # Verify the real root directory/owner guard with a fixed
                # source path inside this disposable chroot; audited imports
                # are preloaded and mapped explicitly below.
                self.owner.__file__ = str(self.owner.SNAPSHOT / "update-manager/game-uptime-installed-transaction.py")
                runtime = Path("/usr/local/libexec/capivara-dsm-928-agent")
                sys.path.insert(0, str(runtime))
                self.owner._installed_runtime_imports = lambda: nullcontext()
                self.lease._runtime_dir = lambda installed: runtime
                self.lease._read_installed_controller_agents = lambda *a, **kw: ("stable-registry", "stable-queues")
                self.lease._check_controller_topology_settled = lambda: None
                self.lease.observe_managed_mutator_coverage = lambda **kw: ()
                self.c._check_installed_systemd_work = lambda: None
                self.c._installed_game_snapshot = lambda: {"boot_id": self.boot, "units": []}
                proof = {"artifact_origin_verified": not signature_bad, "target_tree_bound_to_signed_tar": True,
                         "verified_archive_sha256": baseline_digest or self.scope["release_sha256"]}
                review = SimpleNamespace(verify_installed_baseline=lambda: proof,
                    verify_reviewed_artifact=lambda _: {**proof, "verified_archive_sha256": self.scope["release_sha256"]})
                self.owner._load = lambda name: {"game-uptime-local-scope-lease.py": self.lease,
                    "game-uptime-operational-release-review.py": review, "game-uptime-plan.py": self.plan}[name]
                observation = {"state": "archive_matched_sentinels_absent",
                               "sentinels": {name: "missing" for name in self.sentinels},
                               "terminal_matched": True, "confirmation_matched": True, "archive_matched": True}
                if admission_abort or restored_product:
                    observation = {"state": "sentinels_without_terminal",
                        "sentinels": {name: "matched" for name in self.sentinels},
                        "terminal_matched": False, "confirmation_matched": False, "archive_matched": False}
                remote_calls = 0
                def remote(**kw):
                    nonlocal remote_calls
                    remote_calls += 1
                    if remote_lost and remote_calls == (1 if archive_only or admission_abort else 2):
                        return {a: {"state": "blocked_or_unreachable"} for a in self.scope["expected_agent_ids"][1:]}
                    return {a: observation for a in self.scope["expected_agent_ids"][1:]}
                if protocol_channels is None:
                    transport.inspect_ssh_agent_recovery = remote
                else:
                    transport.__file__ = str(transport.REMOTE_SCRIPT)
                    @contextmanager
                    def socket_session(agent, endpoint, known_hosts, identity, *, bootstrap=False):
                        if not protocol_channels[agent]:
                            raise OSError("fixture link unavailable")
                        channel = protocol_channels[agent].pop(0)
                        fd = channel.fileno()
                        try:
                            hello = self.c._session_read(fd, time.monotonic() + 10)
                            if self.c._session_bytes(hello) != self.c._session_bytes({
                                "protocol": "dsm928-ssh-agent-session-v1",
                                "status": "authenticated_endpoint_ready", "agent_id": agent,
                                "live_no_drain_authorized": False}):
                                raise transport.SSHTransportBlocked("ssh_agent_identity_mismatch")
                            os.set_blocking(fd, False)
                            yield fd, fd
                        finally:
                            channel.close()
                    transport._open_ssh_session = socket_session
                if crash_after is not None:
                    real_fsync = os.fsync
                    calls = 0
                    def interrupt(fd):
                        nonlocal calls
                        real_fsync(fd)
                        calls += 1
                        if calls == crash_after:
                            os._exit(97)
                    os.fsync = interrupt
                if admission_abort or restored_product:
                    result = self.owner.record_expired_admission_abort(self.tx, self.digest,
                                                                        restored_product=restored_product, inspect_mixed=inspect_mixed)
                else:
                    result = self.owner.finalize_archived_controller_recovery(
                        self.tx, self.decision["journal_sha256"] if archive_only or distributed_terminal else self.digest,
                        archive_only=archive_only, reboot_archive=reboot_archive, distributed=distributed_terminal)
                os.write(writer, json.dumps(result).encode())
                os._exit(0)
            except (OSError, RuntimeError, ValueError) as exc:
                os.write(writer, json.dumps({"blocked": str(exc), "type": type(exc).__name__}).encode())
                os._exit(2)
            except BaseException as exc:
                os.write(writer, json.dumps({"unexpected": repr(exc)}).encode())
                os._exit(3)
        os.close(writer)
        with os.fdopen(reader, "rb") as pipe:
            raw = pipe.read()
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status), json.loads(raw) if raw else None

    def test_missing_controller_archive_created_without_releasing_original_sentinels(self):
        archive = self.path(self.state + "/released-" + self.tx + ".json")
        witness = self.state + "/game-witness-" + self.tx + ".json"
        data = json.loads(self.path(witness).read_bytes())
        data["snapshot"]["boot_id"] = self.boot
        self.write(witness, data, 0o600)
        self.immutable = self.immutable_controller()
        original_bytes = archive.read_bytes()
        archive.unlink()
        sentinels = {name: self.path(path).read_bytes() for name, path in self.sentinel_paths.items()}
        for kw in ({"remote_lost": True}, {"signature_bad": True}):
            code, result = self.invoke(archive_only=True, **kw)
            self.assertEqual(code, 2, result)
            self.assertFalse(archive.exists())
        code, result = self.invoke(archive_only=True)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "terminal_controller_archive_created")
        self.assertEqual(result["archive_sha256"], self.digest)
        self.assertFalse(result["hold_release_performed"])
        self.assertEqual(archive.read_bytes(), original_bytes)
        self.assertEqual({name: self.path(path).read_bytes() for name, path in self.sentinel_paths.items()}, sentinels)
        self.assert_preserved()
        code, result = self.invoke(archive_only=True)
        self.assertEqual(code, 2, result)
        self.assert_preserved()
        # A separately requested existing archive finalization remains possible.
        code, result = self.invoke()
        self.assertEqual(code, 0, result)
        self.assertEqual(self.remaining(), [])
        self.assert_preserved()

    def test_controller_reboot_missing_volatile_archive_only_then_separate_release(self):
        archive = self.path(self.state + "/released-" + self.tx + ".json")
        archive.unlink()
        hold = self.path(self.sentinel_paths["no-drain-maintenance.json"])
        hold.unlink()
        persistent = {name: self.path(path).read_bytes()
                      for name, path in self.sentinel_paths.items() if self.path(path).exists()}
        for kw in ({"remote_lost": True}, {"signature_bad": True}):
            code, result = self.invoke(archive_only=True, reboot_archive=True, **kw)
            self.assertEqual(code, 2, result)
            self.assertFalse(archive.exists())
        code, result = self.invoke(archive_only=True)
        self.assertEqual(code, 2, result)
        self.assertFalse(archive.exists())
        code, result = self.invoke(archive_only=True, reboot_archive=True)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["archive_kind"], "DSM928ArchivedControllerRebootHold")
        self.assertFalse(result["hold_release_performed"])
        self.assertFalse(result["original_game_uptime_verified"])
        payload = json.loads(archive.read_bytes())
        self.assertNotIn("no-drain-maintenance.json", payload["evidence"])
        self.assertFalse(hold.exists())
        self.assertEqual({name: self.path(path).read_bytes()
                          for name, path in self.sentinel_paths.items() if self.path(path).exists()}, persistent)
        self.digest = result["archive_sha256"]
        self.immutable = self.immutable_controller()
        code, result = self.invoke(remote_lost=True)
        self.assertEqual(code, 2, result)
        self.assertTrue(self.path(self.sentinel_paths["no-drain-pending.json"]).exists())
        self.assert_preserved()
        code, result = self.invoke()
        self.assertEqual(code, 0, result)
        self.assertFalse(result["original_game_uptime_verified"])
        self.assertEqual(self.remaining(), [])
        self.assert_preserved()

    def test_controller_reboot_rollback_requires_original_signed_baseline_then_separate_release(self):
        import base64
        if self.mapped:
            self.skipTest("requires real distinct product UID for file metadata")
        archive = self.path(self.state + "/released-" + self.tx + ".json")
        archive.unlink()
        self.path(self.sentinel_paths["no-drain-maintenance.json"]).unlink()
        workspace = self.state + "/transaction-" + self.tx
        admission_path = workspace + "/admission.json"
        product_path = workspace + "/dsm928-product-files.json"
        report_path = workspace + "/game-uptime-transaction.json"
        previous = "d"*64
        file = self.path("/opt/dsm/version")
        os.chown(file, self.uid, self.uid)
        raw = file.read_bytes()
        product = json.loads(self.path(product_path).read_bytes())
        product["entries"][0]["before"] = {"sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": base64.b64encode(raw).decode(), "mode": 0o644, "uid": self.uid, "gid": self.uid}
        self.write(product_path, product, 0o600)
        report = json.loads(self.path(report_path).read_bytes())
        report.update(status="rolled_back", product_file_journal_sha256=hashlib.sha256(self.c._recovery_bytes(product)).hexdigest())
        self.write(report_path, report, 0o600)
        self.decision = {"outcome": "rolled_back", "journal_sha256": hashlib.sha256(self.c._recovery_bytes(report)).hexdigest()}
        code, result = self.invoke(archive_only=True, reboot_archive=True, baseline_digest=previous)
        self.assertEqual(code, 2, result)  # legacy admission is insufficient
        self.assertFalse(archive.exists())
        admission = json.loads(self.path(admission_path).read_bytes())
        admission.update(schema_version=2, baseline_sha256=previous)
        self.write(admission_path, admission, 0o600)
        code, result = self.invoke(archive_only=True, reboot_archive=True)
        self.assertEqual(code, 2, result)  # valid but wrong signed baseline digest
        self.assertFalse(archive.exists())
        code, result = self.invoke(archive_only=True, reboot_archive=True, baseline_digest=previous)
        self.assertEqual(code, 0, result)
        self.assertFalse(result["hold_release_performed"])
        self.assertEqual(json.loads(archive.read_bytes())["reboot_observation"]["baseline_sha256"], previous)
        self.digest = result["archive_sha256"]
        self.immutable = self.immutable_controller()
        code, result = self.invoke()
        self.assertEqual(code, 2, result)
        self.assertTrue(self.path(self.sentinel_paths["no-drain-pending.json"]).exists())
        self.assert_preserved()
        code, result = self.invoke(baseline_digest=previous)
        self.assertEqual(code, 0, result)
        self.assertEqual(self.remaining(), [])
        self.assert_preserved()

    def test_expired_admission_abort_records_report_and_retains_every_persistent_sentinel(self):
        archive = self.path(self.state + "/released-" + self.tx + ".json")
        archive.unlink()
        self.path(self.sentinel_paths["no-drain-maintenance.json"]).unlink()
        workspace = self.state + "/transaction-" + self.tx
        admission = workspace + "/admission.json"
        product = self.path(workspace + "/dsm928-product-files.json")
        report = self.path(workspace + "/game-uptime-transaction.json")
        apply = self.path(self.state + "/distributed-apply-started-" + self.tx + ".json")
        product_bytes = product.read_bytes()
        for path in (product, report, apply):
            path.unlink()
        previous = "d"*64
        value = json.loads(self.path(admission).read_bytes())
        value.update(schema_version=2, baseline_sha256=previous)
        self.write(admission, value, 0o600)
        self.digest = hashlib.sha256(self.c._recovery_bytes(value)).hexdigest()
        original = self.immutable_controller()
        sentinels = {name: self.path(path).read_bytes() for name, path in self.sentinel_paths.items()
                     if self.path(path).exists()}
        for kw in ({"remote_lost": True}, {"signature_bad": True}):
            code, result = self.invoke(admission_abort=True, baseline_digest=previous, **kw)
            self.assertEqual(code, 2, result)
            self.assertFalse(report.exists())
        product.write_bytes(product_bytes)
        product.chmod(0o600)
        code, result = self.invoke(admission_abort=True, baseline_digest=previous)
        self.assertEqual(code, 2, result)
        self.assertFalse(report.exists())
        product.unlink()
        code, result = self.invoke(admission_abort=True, baseline_digest=previous)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "expired_admission_abort_recorded")
        self.assertFalse(result["hold_release_performed"])
        self.assertFalse(result["remote_terminal_written"])
        value = json.loads(report.read_bytes())
        self.assertEqual(value["recovery_mode"], "admission_only")
        self.assertEqual(value["product_file_journal_sha256"], self.digest)
        self.assertEqual({name: self.path(path).read_bytes() for name, path in self.sentinel_paths.items()
                          if self.path(path).exists()}, sentinels)
        actual = self.immutable_controller()
        self.assertEqual(actual.pop(str(report.relative_to(self.root))), self.c._recovery_bytes(value))
        self.assertEqual(actual, original)
        self.assertFalse(archive.exists())
        code, result = self.invoke(admission_abort=True, baseline_digest=previous)
        self.assertEqual(code, 2, result)  # no overwrite or repeat
        self.assertEqual(report.read_bytes(), self.c._recovery_bytes(value))

    def test_expired_restored_product_rejects_drift_and_retains_original_prepared_report(self):
        import base64
        if self.mapped:
            self.skipTest("requires real distinct product UID for file metadata")
        archive = self.path(self.state + "/released-" + self.tx + ".json")
        archive.unlink()
        self.path(self.sentinel_paths["no-drain-maintenance.json"]).unlink()
        workspace = self.state + "/transaction-" + self.tx
        admission = workspace + "/admission.json"
        product = workspace + "/dsm928-product-files.json"
        report = workspace + "/game-uptime-transaction.json"
        witness = self.path(workspace + "/expired-restored-product-witness.json")
        previous = "d"*64
        body = json.loads(self.path(admission).read_bytes())
        body.update(schema_version=2, baseline_sha256=previous)
        self.write(admission, body, 0o600)
        file = self.path("/opt/dsm/version")
        os.chown(file, self.uid, self.uid)
        original = file.read_bytes()
        journal = json.loads(self.path(product).read_bytes())
        journal["entries"][0]["before"] = {"sha256": hashlib.sha256(original).hexdigest(),
            "bytes": base64.b64encode(original).decode(), "mode": 0o644, "uid": self.uid, "gid": self.uid}
        self.write(product, journal, 0o600)
        prepared = json.loads(self.path(report).read_bytes())
        prepared.update(status="prepared", product_file_journal_sha256=hashlib.sha256(self.c._recovery_bytes(journal)).hexdigest())
        self.write(report, prepared, 0o600)
        self.digest = hashlib.sha256(self.c._recovery_bytes(prepared)).hexdigest()
        file.write_bytes(b"mixed or drifted\n")
        code, result = self.invoke(restored_product=True, baseline_digest=previous)
        self.assertEqual(code, 2, result)
        self.assertFalse(witness.exists())
        file.write_bytes(original)
        code, result = self.invoke(restored_product=True, baseline_digest=previous, remote_lost=True)
        self.assertEqual(code, 2, result)
        self.assertTrue(witness.exists())
        self.assertEqual(self.path(report).read_bytes(), self.c._recovery_bytes(prepared))
        saved = witness.read_bytes()
        sentinels = {name: self.path(path).read_bytes() for name, path in self.sentinel_paths.items()
                     if self.path(path).exists()}
        code, result = self.invoke(restored_product=True, baseline_digest=previous)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "expired_restored_product_recorded")
        self.assertFalse(result["product_changed"])
        self.assertFalse(result["hold_release_performed"])
        self.assertEqual(witness.read_bytes(), saved)
        self.assertEqual(json.loads(saved)["prepared_report"], prepared)
        self.assertEqual(json.loads(self.path(report).read_bytes())["status"], "recovered_rollback")
        self.assertEqual(file.read_bytes(), original)
        self.assertEqual({name: self.path(path).read_bytes() for name, path in self.sentinel_paths.items()
                          if self.path(path).exists()}, sentinels)
        self.assertFalse(archive.exists())

    def test_mixed_product_plan_reads_exact_signed_states_without_mutating_any_evidence(self):
        import base64
        if self.mapped:
            self.skipTest("requires real distinct product UID for file metadata")
        self.path(self.state + "/released-" + self.tx + ".json").unlink()
        self.path(self.sentinel_paths["no-drain-maintenance.json"]).unlink()
        workspace = self.state + "/transaction-" + self.tx
        admission, product, report = (workspace + "/" + name for name in
            ("admission.json", "dsm928-product-files.json", "game-uptime-transaction.json"))
        previous = "d"*64
        names = ["release-manifest.json", "version"]
        body = json.loads(self.path(admission).read_bytes())
        body.update(schema_version=2, baseline_sha256=previous, planned_paths=names)
        self.write(admission, body, 0o600)
        target = self.path(self.state + "/reviewed-release/payload")
        target.mkdir(parents=True)
        entries = []
        for name in names:
            path = self.path("/opt/dsm/" + name)
            os.chown(path, self.uid, self.uid)
            before = path.read_bytes()
            after = ("updated-" + name + "\n").encode()
            (target / name).write_bytes(after)
            (target / name).chmod(0o644)
            if name == "version":
                path.write_bytes(after)
            def snapshot(raw):
                return {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": base64.b64encode(raw).decode(),
                        "mode": 0o644, "uid": self.uid, "gid": self.uid}
            entries.append({"path": name, "before": snapshot(before), "after": snapshot(after)})
        journal = json.loads(self.path(product).read_bytes())
        journal["entries"] = entries
        self.write(product, journal, 0o600)
        prepared = json.loads(self.path(report).read_bytes())
        prepared.update(status="prepared", product_file_journal_sha256=hashlib.sha256(self.c._recovery_bytes(journal)).hexdigest())
        self.write(report, prepared, 0o600)
        self.digest = hashlib.sha256(self.c._recovery_bytes(prepared)).hexdigest()
        self.immutable = self.immutable_controller()
        before = {name: self.path(path).read_bytes() for name, path in self.sentinel_paths.items()
                  if self.path(path).exists()}
        code, result = self.invoke(restored_product=True, inspect_mixed=True, baseline_digest=previous)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "mixed_product_rollback_plan_only")
        self.assertEqual(result["product_state"], "mixed")
        self.assertEqual(result["rollback_order"], ["version"])
        self.assertFalse(result["rollback_authorized"])
        self.assertFalse(result["current_remote_fences_retained"])
        self.assert_preserved()
        self.assertEqual({name: self.path(path).read_bytes() for name, path in self.sentinel_paths.items()
                          if self.path(path).exists()}, before)
        self.path("/opt/dsm/version").write_bytes(b"unknown state")
        code, result = self.invoke(restored_product=True, inspect_mixed=True, baseline_digest=previous)
        self.assertEqual(code, 2, result)

    def test_controller_all_fourteen_locks_contended_independently(self):
        self.assertEqual(len(self.lock_paths), 14)
        for path in self.lock_paths:
            with self.subTest(path=path):
                fd = os.open(self.path(path), os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    code, result = self.invoke(close_fd=fd)
                    self.assertEqual(code, 2, result)
                    self.assertRegex(result["blocked"], "busy|in_flight|agent_operation_lock_unavailable")
                finally:
                    os.close(fd)
                self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER))
                self.assert_preserved()
        code, result = self.invoke()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "archived_controller_release_completed")
        self.assertEqual(self.remaining(), [])
        self.assert_preserved()

    def test_controller_abrupt_death_after_each_fsync_and_retry(self):
        for count in range(1, 5):
            code, result = self.invoke(crash_after=1)
            self.assertEqual((code, result), (97, None))
            self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER[count:]))
            self.assert_preserved()
        code, result = self.invoke()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "archived_controller_release_already_complete")
        self.assertFalse(result["global_release_verified"])
        self.assertFalse(result["original_game_uptime_verified"])
        self.assert_preserved()

    def test_controller_remote_loss_signature_and_product_drift_keep_pending(self):
        code, result = self.invoke(signature_bad=True)
        self.assertEqual(code, 2, result)
        self.assertIn("signed_baseline_mismatch", result["blocked"])
        self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER))
        version = self.path("/opt/dsm/version")
        original = version.read_bytes()
        version.write_text("changed")
        code, result = self.invoke()
        self.assertEqual(code, 2, result)
        self.assertIn("baseline drift", result["blocked"])
        self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER))
        version.write_bytes(original)
        code, result = self.invoke(remote_lost=True)
        self.assertEqual(code, 2, result)
        self.assertIn("remote_completion_unverified", result["blocked"])
        self.assertEqual(self.remaining(), ["no-drain-pending.json"])
        self.assert_preserved()
        code, result = self.invoke()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["removed_sentinels"], ["pending"])
        self.assert_preserved()



@unittest.skipUnless(ENABLED, "opt-in distributed chroot rehearsal")
class ArchivedDistributedChrootRehearsal(unittest.TestCase):
    """Actual recovery frames over independent sockets; SSH itself is not run."""
    AGENT_IDS = ["hybrid", "standalone", "standalone-b"]
    path = ArchivedControllerChrootRehearsal.path
    write = ArchivedControllerChrootRehearsal.write
    immutable_bytes = ArchivedControllerChrootRehearsal.immutable_bytes
    immutable_controller = ArchivedControllerChrootRehearsal.immutable_controller
    assert_preserved = ArchivedControllerChrootRehearsal.assert_preserved
    remaining = ArchivedControllerChrootRehearsal.remaining
    invoke = ArchivedControllerChrootRehearsal.invoke

    def setUp(self):
        import base64
        ArchivedControllerChrootRehearsal.setUp(self)
        import game_uptime_ssh_transport as transport
        self.agents = {}
        for agent_id in self.AGENT_IDS[1:]:
            agent = ArchivedReleaseChrootRehearsal("test_crash_after_first_fsync_then_resume_with_pending_last")
            agent.AGENT_ID = agent_id
            agent.AGENT_IDS = self.AGENT_IDS
            agent.DECISION = self.decision
            self.addCleanup(agent.doCleanups)
            agent.setUp()
            self.agents[agent_id] = agent
        self.path("/tmp").mkdir(mode=0o700)
        self.path("/etc/capivara-dsm").mkdir(mode=0o700)
        for path, data in ((transport.LOCAL_ID, b"hybrid\n"), (transport.IDENTITY_KEY, b"fixture-only\n")):
            target = self.path(str(path))
            target.write_bytes(data)
            target.chmod(0o600)
        inventory = {}
        for idx, agent_id in enumerate(self.AGENT_IDS[1:], 1):
            key = base64.b64encode(bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020") + bytes([idx])*32).decode("ascii")
            inventory[agent_id] = {"host": "127.0.0.1", "port": 2200+idx, "host_key": "ssh-ed25519 "+key}
        self.write(str(transport.ENDPOINTS), inventory, 0o600)
        for filename in transport.MODULES:
            target = self.path(str(transport.LIBEXEC / filename))
            target.write_bytes((ROOT / "agents/linux/runtime" / filename).read_bytes())
            target.chmod(0o644)
        self.immutable = self.immutable_controller()

    def distributed(self, counts, **options):
        import socket
        import time
        pairs = [(agent_id, *socket.socketpair()) for agent_id, count in counts.items() for _ in range(count)]
        children = []
        channels = {agent_id: [] for agent_id in self.agents}
        try:
            for agent_id, client, server in pairs:
                pid = os.fork()
                if pid == 0:
                    try:
                        for _, other_client, other_server in pairs:
                            other_client.close()
                            if other_server is not server:
                                other_server.close()
                        agent = self.agents[agent_id]
                        os.chroot(agent.root)
                        os.chdir("/")
                        # The private chroot still exercises actual root
                        # records, kernel locks, protocol and fsync/unlink.
                        self.c._check_installed_systemd_work = lambda: None
                        self.c._installed_game_snapshot = lambda: {"original_boot": "fixture"}
                        self.c._installed_agent_daemon_snapshot = lambda: {"original_boot": "fixture"}
                        fd = server.fileno()
                        self.c._session_write(fd, {"protocol": "dsm928-ssh-agent-session-v1",
                            "status": "authenticated_endpoint_ready", "agent_id": agent_id,
                            "live_no_drain_authorized": False}, time.monotonic() + 10)
                        self.c.serve_prepared_agent_session(fd, fd, local_agent_id=agent_id)
                        os._exit(0)
                    except (OSError, RuntimeError, ValueError):
                        os._exit(2)
                    except BaseException:
                        os._exit(3)
                children.append(pid)
                channels[agent_id].append(client)
            for _, _, server in pairs:
                server.close()
            return self.invoke(protocol_channels=channels, **options)
        finally:
            for _, client, server in pairs:
                client.close()
                server.close()
            for pid in children:
                _, status = os.waitpid(pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 0, "recovery peer did not complete its protocol")

    def test_distributed_terminal_creates_all_remote_archives_and_releases_controller_last(self):
        for agent in self.agents.values():
            for prefix in ("terminal-", "terminal-confirmation-", "released-"):
                agent.path(agent.state + "/" + prefix + agent.tx + ".json").unlink()
        code, result = self.distributed({"standalone": 1, "standalone-b": 1}, distributed_terminal=True)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "expired_distributed_terminal_reconciled")
        self.assertTrue(result["remote_terminal_release_verified"])
        self.assertFalse(result["live_no_drain_authorized"])
        for fixture in (self, *self.agents.values()):
            self.assertEqual(fixture.remaining(), [])
            fixture.assert_preserved()
        # The same original reviewed report remains the retry key.
        code, result = self.distributed({"standalone": 1, "standalone-b": 1}, distributed_terminal=True)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["removed_sentinels"], [])

    def test_distributed_partial_release_reboot_marker_loss_remote_loss_and_retry(self):
        a, b = self.agents.values()
        for fixture in (self, a, b):
            fixture.path(fixture.sentinel_paths["no-drain-maintenance.json"]).unlink()
            self.assertEqual(fixture.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER[1:]))
        code, result = self.distributed({"standalone": 1, "standalone-b": 1})
        self.assertEqual(code, 2, result)
        self.assertIn("remote_completion_unverified", result["blocked"])
        self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER[1:]))
        self.assertEqual(a.invoke(crash_after=1), (97, None))
        self.assertEqual(a.invoke()[0], 0)
        self.assertEqual(b.invoke(crash_after=2), (97, None))
        self.assertEqual(b.remaining(), ["no-drain-pending.json"])
        code, result = self.distributed({"standalone": 1, "standalone-b": 0})
        self.assertEqual(code, 2, result)
        self.assertIn("remote_completion_unverified", result["blocked"])
        self.assertEqual(self.remaining(), list(self.c._ARCHIVED_RELEASE_ORDER[1:]))
        self.assertEqual(b.invoke()[0], 0)
        code, result = self.distributed({"standalone": 2, "standalone-b": 1})
        self.assertEqual(code, 2, result)
        self.assertIn("remote_completion_unverified", result["blocked"])
        self.assertEqual(self.remaining(), ["no-drain-pending.json"])
        self.assertEqual(self.distributed({"standalone": 2, "standalone-b": 2}, crash_after=1), (97, None))
        code, result = self.distributed({"standalone": 1, "standalone-b": 1})
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "archived_controller_release_already_complete")
        for flag in ("lease_renewed", "product_changed", "original_game_uptime_verified",
                     "global_release_verified", "live_no_drain_authorized"):
            self.assertFalse(result[flag])
        for fixture in (self, a, b):
            self.assertEqual(fixture.remaining(), [])
            fixture.assert_preserved()

if __name__ == "__main__":
    unittest.main(verbosity=2)
