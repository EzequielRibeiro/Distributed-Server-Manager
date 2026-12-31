"""Opt-in disposable chroot rehearsal: actual kernel locks, real unlink/fsync.

All fixed installed paths resolve INSIDE a newly created private chroot.
Systemd/process observations are injected; no host service is inspected or
controlled. Run as root in CI or with an isolated user namespace locally.
"""
import fcntl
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
        self.tx = "a" * 32
        self.scope = {"transaction_id": self.tx, "release_sha256": "b" * 64,
                      "issued_at": 1000, "expires_at": 1900,
                      "expected_agent_ids": ["hybrid", "standalone"]}
        self.decision = {"outcome": "verified", "journal_sha256": "c" * 64}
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
        terminal = self.c._agent_terminal_payload(self.scope, "standalone", self.decision)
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
                        "release_sha256": self.scope["release_sha256"], "agent_id": "standalone",
                        "snapshot": {"original_boot": "fixture"}, "live_no_drain_authorized": False}, 0o600)
        self.write(self.state + "/quiescence-ack-" + self.tx + ".json",
                   {"kind": "DSM928AgentQuiescenceAck", "schema_version": 1, **self.scope,
                    "agent_id": "standalone", "cooperating_local_lock_families_retained": 2,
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
                result = self.c.finalize_archived_standalone_recovery(self.tx, "standalone", self.digest)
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
