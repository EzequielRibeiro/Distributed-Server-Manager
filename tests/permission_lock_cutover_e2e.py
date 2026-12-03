#!/usr/bin/env python3
"""Root-only cutover exercise for a disposable Linux guest."""
import fcntl
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
from unittest.mock import patch

SOURCE_RUNTIME = Path(__file__).resolve().parents[1] / "agents/linux/runtime"

PROFILE = "standalone-linux"
STATE = Path("/var/lib/capivara-agent")
INSTANCE = "test-dayz"


def run(profile):
    global PROFILE, STATE
    PROFILE = profile
    hybrid = profile == "hybrid-linux"
    STATE = (Path("/opt/dsm/runtime/hybrid-agent-state") if hybrid
             else Path("/var/lib/capivara-agent"))
    assert os.geteuid() == 0, "requires disposable root guest"
    assert os.environ.get("DSM_TEST_PERMISSION_CUTOVER") == "1"
    assert not any(path.exists() or path.is_symlink() for path in (
        STATE, locks.LOCK_ROOT, locks.SELECTION_ROOT, Path("/opt/dsm"), Path("/opt/capivara-agent")
    )), "refuse installed DSM host"
    guest = pwd.getpwnam("nobody")
    identity = (guest.pw_uid, guest.pw_gid)
    STATE.mkdir(mode=0o700, parents=True)
    os.chown(STATE, *identity)
    legacy = STATE / cutover.LIVE
    legacy.mkdir(mode=0o700)
    os.chown(legacy, *identity)
    old = legacy / (INSTANCE + ".lock")
    old.touch(mode=0o600)
    old.chmod(0o600)
    snapshot = old.stat()
    private = STATE / "instance-private"
    private.mkdir()
    private.chmod(0o710)
    identity_probe = """
import json, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import permission_policy as policy
from permission_lock_migration import trusted_backup_lock
with patch.object(policy, 'installed_permission_identity', return_value=(int(sys.argv[2]), int(sys.argv[3]))):
    with policy.backup_create_lock(Path(sys.argv[4]), 'test-dayz'):
        print('backup admitted')
"""
    def agent():
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", identity_probe, str(RUNTIME), *map(str, identity), str(STATE)],
            env={"CAPIVARA_AGENT_MODE": "hybrid" if hybrid else "standalone", "CAPIVARA_DSM_ROOT": "/opt/dsm"},
            user=identity[0], group=identity[1], extra_groups=[], capture_output=True, text=True, timeout=10,
        )

    def transition(target):
        return cutover.cutover(PROFILE, STATE, identity, target, systemd_check=units)

    def installation():
        with patch.object(cutover, "service_identity", return_value=identity):
            return cutover.check_installation(PROFILE, STATE)

    # On a disposable VM the test uses an actual unit. The container variant
    # still exercises real Linux inodes, /proc, flock, and UID/GID changes.
    use_systemd = os.environ.get("DSM_TEST_PERMISSION_SYSTEMD") == "1"
    services = ("dsm-dashboard.service", "dsm-dashboard-worker.service") if hybrid else ("capivara-agent.service",)
    unit_files = [Path("/run/systemd/system") / name for name in services]
    if use_systemd:
        assert all(not file.exists() for file in unit_files)
        for file in unit_files:
            file.write_text(f"[Service]\nUser={identity[0]}\nGroup={identity[1]}\nExecStart=/usr/bin/sleep 90\n")
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
    units = cutover.inactive_units if use_systemd else lambda _: ["container-fixture-drained"]

    try:
        if use_systemd:
            subprocess.run(["systemctl", "start", services[0]], check=True, timeout=15)
            try:
                transition("protected-v1")
            except PermissionError as exc:
                assert "not confirmed drained" in str(exc)
            else:
                raise AssertionError("active service failed to block cutover")
            subprocess.run(["systemctl", "stop", services[0]], check=True, timeout=15)
            cutover.confirm_service_identity(PROFILE, identity)

        denied = agent()
        assert denied.returncode != 0 and "backup_lock_access_denied" in denied.stderr, denied
        # An external holder is not represented by the systemd inventory.
        holder = os.open(old, os.O_RDONLY)
        try:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                transition("protected-v1")
            except BlockingIOError:
                pass
            else:
                raise AssertionError("live legacy lock failed to block cutover")
            assert not legacy.is_dir() and (STATE / cutover.RETAINED / old.name).stat().st_ino == snapshot.st_ino
        finally:
            os.close(holder)

        retained_fd = os.open(STATE / cutover.RETAINED / old.name, os.O_RDONLY)
        waiter = subprocess.Popen(["/usr/bin/sleep", "30"], pass_fds=(retained_fd,))
        try:
            try:
                transition("protected-v1")
            except PermissionError as exc:
                assert "legacy backup descriptor still held" in str(exc), exc
            else:
                raise AssertionError("external legacy descriptor failed to block cutover")
        finally:
            waiter.terminate()
            waiter.wait(timeout=5)
            os.close(retained_fd)

        original = cutover.write_record
        def interrupt(parent, name, data, mode, **ownership):
            if name == PROFILE + ".selection" and data == b"protected-v1\n":
                os._exit(73)
            original(parent, name, data, mode, **ownership)

        child = os.fork()
        if child == 0:
            with patch.object(cutover, "write_record", interrupt):
                transition("protected-v1")
            os._exit(91)
        assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 73
        try:
            locks.selected_backup_namespace(PROFILE)
        except PermissionError:
            pass
        else:
            raise AssertionError("interrupted transaction permitted fallback")

        journal = transition("protected-v1")
        assert journal["phase"] == "complete"
        assert journal["legacy_inodes"][old.name] == [snapshot.st_dev, snapshot.st_ino]
        assert installation() == "protected-v1"
        try:
            os.open(old, os.O_RDONLY)
        except NotADirectoryError:
            pass
        else:
            raise AssertionError("legacy path admitted an old root consumer")
        admitted = agent()
        assert admitted.returncode == 0 and admitted.stdout.strip() == "backup admitted", admitted
        with locks.trusted_backup_lock(PROFILE, service_gid=identity[1]) as root_inode:
            assert root_inode == journal["protected_inode"]
            blocked = agent()
            assert blocked.returncode != 0 and "permission_lock_busy" in blocked.stderr, blocked
        assert agent().returncode == 0
        receipt = locks.SELECTION_ROOT / (PROFILE + ".selection")
        original_receipt = receipt.read_bytes()
        receipt.unlink()
        assert agent().returncode != 0, "lost receipt silently selected legacy"
        receipt.write_bytes(original_receipt)
        receipt.chmod(0o644)

        def refused():
            assert agent().returncode != 0
            try:
                installation()
            except (OSError, ValueError):
                return
            raise AssertionError("unsafe evidence permitted installation/update")

        journal_path = locks.SELECTION_ROOT / (PROFILE + ".cutover.json")
        saved_journal = journal_path.with_suffix(".saved")
        journal_path.rename(saved_journal)
        refused()
        saved_journal.rename(journal_path)

        # The Agent can rename the root-owned marker via its writable parent.
        # Same mode and ownership on a replacement must not satisfy the journal.
        saved_barrier = STATE / "displaced-marker"
        subprocess.run([sys.executable, "-c", "import os,sys; os.rename(*sys.argv[1:])",
                        str(legacy), str(saved_barrier)], user=identity[0], group=identity[1],
                       extra_groups=[], check=True, timeout=10)
        refused()
        legacy.touch(mode=0o400)
        refused()
        legacy.unlink()
        saved_barrier.rename(legacy)
        assert agent().returncode == 0

        protected_path = locks.LOCK_ROOT / locks.PROFILES[PROFILE]
        saved_lock = protected_path.with_suffix(".saved")
        protected_path.rename(saved_lock)
        protected_path.touch(mode=0o640)
        os.chown(protected_path, 0, identity[1])
        refused()
        protected_path.unlink()
        saved_lock.rename(protected_path)
        assert agent().returncode == 0

        def interrupt_rollback(parent, name, data, mode, **ownership):
            if name == PROFILE + ".selection" and data == b"legacy\n":
                os._exit(74)
            original(parent, name, data, mode, **ownership)

        child = os.fork()
        if child == 0:
            with patch.object(cutover, "write_record", interrupt_rollback):
                transition("legacy")
            os._exit(92)
        assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 74
        assert agent().returncode != 0
        restored = transition("legacy")
        assert restored == transition("legacy")
        after = old.stat()
        assert (after.st_ino, after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode)) == (
            snapshot.st_ino, 0, 0, 0o600,
        )
        assert stat.S_IMODE(private.stat().st_mode) == 0o710
        assert installation() == "legacy"
        assert agent().returncode != 0
        print(json.dumps({"migration": journal, "rollback": restored, "systemd": use_systemd}))
    finally:
        if use_systemd:
            subprocess.run(["systemctl", "stop", services[0]], check=False, timeout=15)
            for file in unit_files:
                file.unlink()
            subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
        for path in (Path("/opt/dsm") if hybrid else STATE, locks.LOCK_ROOT, locks.SELECTION_ROOT):
            if path.exists():
                shutil.rmtree(path)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="ppm-cutover-fixture-") as tmp:
        RUNTIME = Path(tmp)
        RUNTIME.chmod(0o755)
        for module in ("permission_lock_cutover.py", "permission_lock_migration.py", "permission_policy.py"):
            target = RUNTIME / module
            shutil.copyfile(SOURCE_RUNTIME / module, target)
            target.chmod(0o644)
        sys.path.insert(0, str(RUNTIME))
        import permission_lock_cutover as cutover
        import permission_lock_migration as locks
        for fixture_profile in ("standalone-linux", "hybrid-linux"):
            run(fixture_profile)
