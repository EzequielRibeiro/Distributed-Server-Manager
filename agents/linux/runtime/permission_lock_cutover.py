#!/usr/bin/env python3
"""Conventional, offline migration of Linux Agent backup locks."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, nullcontext
import ctypes
import fcntl
import json
import os
from pathlib import Path
import pwd
import grp
import stat
import subprocess
import sys
import time
from uuid import uuid4

def trusted_runtime(script):
    """Require the reviewed mutating command and its imports under root custody."""
    modules = ("permission_lock_cutover.py", "permission_lock_migration.py", "permission_policy.py",
               "game_uptime_privileged_flock.py", "game_uptime_maintenance_hold.py")
    for path in script.parents:
        meta = path.lstat()
        if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
            raise PermissionError(f"cutover must run from a root-controlled package: {path}")
    for name in modules:
        meta = (script.parent / name).lstat()
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
            raise PermissionError(f"untrusted cutover module: {name}")


# The installer checks an already verified package. The independent root
# migration must also reject execution from a mutable Hybrid install tree.
SCRIPT = Path(__file__).resolve(strict=True)
if __name__ == "__main__" and {"migrate", "rollback"}.intersection(sys.argv[1:]):
    try:
        trusted_runtime(SCRIPT)
    except OSError as error:
        raise SystemExit(str(error)) from error
sys.path.insert(0, str(SCRIPT.parent))
import permission_lock_migration as locks
from permission_policy import LOCK_NAME, MAX_ENTRIES, _hybrid_identity, _open_directory

LIVE = "backup-create-locks"
RETAINED = "backup-create-locks.ppm-retained"
PROFILE_UNITS = {
    "standalone-linux": ("capivara-agent.service", "capivara-agent-*.service"),
    "hybrid-linux": ("dsm-dashboard.service", "dsm-dashboard-worker.service", "dsm-hybrid-agent-*.service"),
}
CONSUMERS = (
    "agent.py", "hybrid_agent_worker.py", "worker.sh", "create_instance_backup.py",
    "game_data_executor.py", "provisioning_executor.py", "configuration_executor.py",
)


def require(condition, reason):
    if not condition:
        raise PermissionError(reason)


def inode(info):
    return [info.st_dev, info.st_ino]


def inactive_units(profile):
    """Only systemd-confirmed inactive/dead consumers permit the transition."""
    def run(*args):
        return subprocess.run(
            ["systemctl", "--no-pager", *args], check=True, capture_output=True,
            text=True, timeout=15,
        ).stdout

    patterns = PROFILE_UNITS[profile]
    result = run("list-units", "--all", "--full", "--plain", "--no-legend", "--type=service", *patterns)
    units = sorted({line.split()[0] for line in result.splitlines() if line.strip()}
                   | {name for name in patterns if "*" not in name})
    for unit in units:
        output = run("show", "--all", "-p", "LoadState,ActiveState,SubState,MainPID,ControlPID", "--", unit)
        fields = dict(line.split("=", 1) for line in output.splitlines())
        require(fields == {"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead",
                           "MainPID": "0", "ControlPID": "0"},
                f"backup consumer is not confirmed drained: {unit}")
    require(not run("list-jobs", "--no-legend", *patterns).strip(),
            "backup consumer jobs are queued")
    return units


def confirm_service_identity(profile, identity):
    unit = ("capivara-agent.service" if profile == "standalone-linux"
            else "dsm-dashboard-worker.service")
    output = subprocess.run(
        ["systemctl", "--no-pager", "show", "--all", "-p", "User,Group", "--", unit],
        check=True, capture_output=True, text=True, timeout=15,
    ).stdout
    fields = dict(line.split("=", 1) for line in output.splitlines())
    user = pwd.getpwnam(fields["User"]) if not fields["User"].isdecimal() else pwd.getpwuid(int(fields["User"]))
    group = fields["Group"]
    gid = (user.pw_gid if not group else int(group) if group.isdecimal()
           else grp.getgrnam(group).gr_gid)
    require((user.pw_uid, gid) == identity, f"configured backup service identity differs from {unit}")


def exchange(parent):
    """Replace the legacy directory by an ENOTDIR barrier in one syscall."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(parent, LIVE.encode(), parent, RETAINED.encode(), 2) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    os.fsync(parent)


def write_record(parent, name, data, mode):
    scratch = f".ppm-{uuid4().hex}.tmp"
    fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(scratch, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(scratch, dir_fd=parent)
        except FileNotFoundError:
            pass


def read_journal(parent, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= 262144,
                "unsafe backup migration journal")
        return json.loads(stream.read(262145))


def layout(parent, journal):
    live = os.stat(LIVE, dir_fd=parent, follow_symlinks=False)
    retained = os.stat(RETAINED, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISREG(live.st_mode) and stat.S_ISDIR(retained.st_mode):
        marker, old, protected = live, retained, True
    else:
        marker, old, protected = retained, live, False
    require(stat.S_ISDIR(old.st_mode) and inode(old) == journal["directory"]
            and stat.S_ISREG(marker.st_mode) and inode(marker) == journal["barrier"]
            and marker.st_uid == 0 and marker.st_gid == 0 and marker.st_nlink == 1
            and marker.st_size == 0 and stat.S_IMODE(marker.st_mode) == 0o400,
            "legacy directory or namespace barrier identity changed")
    return protected


@contextmanager
def drain_legacy(parent, journal):
    """Take every retained legacy flock, including root:root 0600 inodes."""
    with ExitStack() as stack:
        directory = os.open(RETAINED, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        stack.callback(os.close, directory)
        require(inode(os.fstat(directory)) == journal["directory"], "legacy directory changed")
        inventory = {}
        with os.scandir(directory) as entries:
            for entry in entries:
                require(len(inventory) < MAX_ENTRIES and LOCK_NAME.fullmatch(entry.name),
                        "legacy lock inventory is invalid or over limit")
                pin = os.open(entry.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, pin)
                meta = os.fstat(pin)
                require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and meta.st_size == 0
                        and stat.S_IMODE(meta.st_mode) == 0o600
                        and (meta.st_uid, meta.st_gid) in {(0, 0), tuple(journal["identity"])},
                        "legacy lock metadata requires review")
                fd = os.open(f"/proc/self/fd/{pin}", os.O_RDONLY | os.O_CLOEXEC)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                inventory[entry.name] = inode(meta)
        require(journal.get("legacy_inodes") is None or inventory == journal["legacy_inodes"],
                "legacy lock inventory changed since cutover")
        yield inventory


def detached_consumers(inodes):
    """Reject old waiters holding an inode or directory even outside systemd."""
    own_pid = os.getpid()
    deadline = time.monotonic() + 12
    checked = 0
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal() or int(process.name) == own_pid:
            continue
        try:
            argv = (process / "cmdline").read_bytes().split(b"\0")
            require(not any(Path(os.fsdecode(arg)).name in CONSUMERS
                            and (b"/capivara-agent/" in arg or b"/opt/dsm/" in arg) for arg in argv),
                    f"standalone backup consumer still present: PID {process.name}")
            with os.scandir(process / "fd") as descriptors:
                for descriptor in descriptors:
                    checked += 1
                    require(checked <= 262144 and time.monotonic() < deadline,
                            "backup descriptor inventory timed out")
                    try:
                        identity = tuple(inode(os.stat(descriptor.path)))
                    except FileNotFoundError:
                        continue
                    require(identity not in inodes, f"legacy backup descriptor still held: PID {process.name}")
            for link in ("cwd", "root"):
                try:
                    identity = tuple(inode((process / link).stat()))
                except FileNotFoundError:
                    continue
                require(identity not in inodes, f"legacy backup directory still used: PID {process.name}")
        except (FileNotFoundError, ProcessLookupError):
            continue
    return checked


def probe_service(profile, uid, gid, path, expected):
    # The kernel enforces the actual unprivileged service UID and primary GID.
    code = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from permission_lock_migration import trusted_backup_lock
with trusted_backup_lock(sys.argv[2], service_gid=int(sys.argv[3]), directory=Path(sys.argv[4])) as identity:
    print(json.dumps(identity))
"""
    module = Path(__file__).resolve().parent
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(module), profile, str(gid), str(path)],
        user=uid, group=gid, extra_groups=[], check=True, timeout=10, text=True, capture_output=True,
    )
    require(json.loads(result.stdout) == expected, "service opened a different protected lock inode")


def cutover(profile, state, identity, target, *, systemd_check=inactive_units,
            fd_check=detached_consumers):
    """Under host update admission, converge to the explicitly requested namespace."""
    require(os.geteuid() == 0 and target in {"protected-v1", "legacy"}, "invalid cutover authority")
    uid, gid = identity
    require(uid > 0 and gid > 0, "invalid service identity")
    if not locks.SELECTION_ROOT.exists():
        locks.SELECTION_ROOT.mkdir(mode=0o755, exist_ok=True)
        with _open_directory(locks.SELECTION_ROOT) as new:
            require(os.fstat(new).st_uid == 0, "unsafe selection directory")
            os.fchmod(new, 0o755)
            os.fsync(new)
        with _open_directory(locks.SELECTION_ROOT.parent) as new_parent:
            os.fsync(new_parent)
    journal_name = profile + ".cutover.json"
    receipt = profile + ".selection"
    with locks._folder(locks.SELECTION_ROOT, 0) as admin, _open_directory(state) as parent:
        units = systemd_check(profile)
        journal = read_journal(admin, journal_name)
        if journal is None:
            require(target == "protected-v1" and locks.selected_backup_namespace(profile) == "legacy",
                    "legacy cutover evidence is missing")
            try:
                old = os.stat(LIVE, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                os.mkdir(LIVE, mode=0o700, dir_fd=parent)
                fd = os.open(LIVE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    require(os.fstat(fd).st_uid == 0, "new legacy directory owner changed")
                    os.fchown(fd, uid, gid)
                    os.fchmod(fd, 0o700)
                    os.fsync(fd)
                    old = os.fstat(fd)
                finally:
                    os.close(fd)
                os.fsync(parent)
            require(stat.S_ISDIR(old.st_mode) and (old.st_uid, old.st_gid) == identity
                    and not old.st_mode & 0o022, "unsafe legacy lock directory")
            # An unpublished empty root marker is safe to reuse after a
            # crash between marker creation and the first journal write.
            try:
                fd = os.open(RETAINED, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o400, dir_fd=parent)
            except FileExistsError:
                marker = os.stat(RETAINED, dir_fd=parent, follow_symlinks=False)
            else:
                try:
                    os.fchmod(fd, 0o400)
                    os.fsync(fd)
                    marker = os.fstat(fd)
                finally:
                    os.close(fd)
                os.fsync(parent)
            journal = {"profile": profile, "identity": list(identity), "previous": "legacy",
                       "directory": inode(old), "barrier": inode(marker), "phase": "prepared",
                       "legacy_inodes": None}
        require(journal["profile"] == profile and journal["identity"] == list(identity),
                "migration service identity changed")

        def persist(phase):
            journal.update(phase=phase, target=target, drained_units=units)
            write_record(admin, journal_name, (json.dumps(journal, sort_keys=True) + "\n").encode(), 0o600)

        protected = layout(parent, journal)
        if (journal["phase"] == "complete" and journal.get("target") == target
                and protected == (target == "protected-v1")
                and locks.selected_backup_namespace(profile) == target):
            return journal
        if journal["phase"] == "complete" and journal.get("target") == "legacy":
            journal["legacy_inodes"] = None
        switching_back_before_publication = (
            target == "legacy" and journal.get("protected_inode") is None
        )
        persist("prepared")
        # All admission-aware consumers reject this durable receipt. Old code
        # that ignores the receipt encounters the atomic ENOTDIR barrier.
        write_record(admin, receipt, b"blocked-v1\n", 0o644)
        if not protected:
            exchange(parent)
        require(layout(parent, journal), "legacy namespace barrier was not installed")
        with drain_legacy(parent, journal) as inventory:
            identities = {tuple(journal["directory"]), *(tuple(value) for value in inventory.values())}
            journal["checked_descriptors"] = fd_check(identities)
            journal["legacy_inodes"] = inventory
            if target == "protected-v1":
                path = locks.prepare_backup_namespace(profile, service_gid=gid, directory=locks.LOCK_ROOT)
                with locks.trusted_backup_lock(profile, service_gid=gid, directory=locks.LOCK_ROOT) as protected_inode:
                    pass
                probe_service(profile, uid, gid, path.parent, protected_inode)
                require(journal.get("protected_inode") in (None, protected_inode), "protected lock inode changed")
                journal["protected_inode"] = protected_inode
            # Keep the protected inode exclusively held through publication in
            # either direction. No protected backup can overlap rollback.
            guard = (nullcontext(None) if switching_back_before_publication else
                     locks.trusted_backup_lock(profile, service_gid=gid, directory=locks.LOCK_ROOT))
            with guard as protected_inode:
                require(journal.get("protected_inode") == protected_inode, "protected lock identity is unverified")
                require(systemd_check(profile) == units and layout(parent, journal),
                        "maintenance evidence changed")
                journal["checked_descriptors"] += fd_check(identities)
                persist("validated")
                if target == "legacy":
                    exchange(parent)
                    require(not layout(parent, journal), "legacy directory was not restored")
                write_record(admin, receipt, (target + "\n").encode(), 0o644)
                persist("complete")
        return journal


def check_installation(profile, state):
    selected = locks.selected_backup_namespace(profile)
    try:
        with locks._folder(locks.SELECTION_ROOT, 0) as admin:
            journal = read_journal(admin, profile + ".cutover.json")
    except FileNotFoundError:
        journal = None
    if journal is not None:
        require(journal.get("phase") == "complete" and journal.get("target") == selected,
                "backup namespace migration must be resumed or rolled back first")
        with _open_directory(state) as parent:
            require(layout(parent, journal) == (selected == "protected-v1"),
                    "backup namespace barrier disagrees with administrative selection")
        if selected == "protected-v1":
            with locks._folder(locks.LOCK_ROOT, 0) as folder:
                info = os.stat(locks.PROFILES[profile], dir_fd=folder, follow_symlinks=False)
                locks._validate_inode(info, 0, journal["identity"][1])
                require(inode(info) == journal.get("protected_inode"), "protected backup lock inode changed")
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("migrate", "rollback", "check"))
    parser.add_argument("profile", choices=locks.PROFILES)
    args = parser.parse_args()
    try:
        state = (Path("/opt/dsm/runtime/hybrid-agent-state") if args.profile == "hybrid-linux"
                 else Path("/var/lib/capivara-agent"))
        if args.action == "check":
            print(check_installation(args.profile, state))
            return 0
        from game_uptime_privileged_flock import exclusive_update_admission
        from game_uptime_maintenance_hold import observe
        if args.profile == "hybrid-linux":
            identity = _hybrid_identity(Path("/opt/dsm"))
        else:
            identity = (pwd.getpwnam("capivara-agent").pw_uid, grp.getgrnam("capivara-agent").gr_gid)
        with exclusive_update_admission():
            require(observe().get("active") is False, "existing DSM maintenance or recovery must finish first")
            confirm_service_identity(args.profile, identity)
            result = cutover(args.profile, state, identity,
                             "protected-v1" if args.action == "migrate" else "legacy")
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Backup lock migration blocked: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
