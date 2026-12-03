#!/usr/bin/env python3
"""Drain a running Minecraft Java instance through its installed console."""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import ExitStack, contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import sys
import time


PROPERTIES = (
    "Id,LoadState,ActiveState,SubState,MainPID,ControlGroup,InvocationID,Result,"
    "ExecMainPID,ExecMainCode,ExecMainStatus,ExecMainStartTimestampMonotonic,"
    "ExecMainExitTimestampMonotonic,Restart"
)
CGROUP_ROOT = Path("/sys/fs/cgroup")
SUPERVISOR = Path(__file__).resolve().parents[1] / "agents/linux/runtime/console_supervisor.py"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("deadline expired while waiting for native Minecraft shutdown")
    return seconds


@contextmanager
def retain_unit(unit, deadline):
    # Keeping the D-Bus connection open pins the unit's exit status through
    # deactivation, including for units systemd would otherwise unload.
    lib = ctypes.CDLL("libsystemd.so.0")
    lib.sd_bus_open_system.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.sd_bus_set_method_call_timeout.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
    lib.sd_bus_call_method.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
        ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p,
    ]
    lib.sd_bus_unref.argtypes = [ctypes.c_void_p]
    lib.sd_bus_unref.restype = ctypes.c_void_p

    def check(result):
        if result < 0:
            raise OSError(-result, f"systemd unit reference: {os.strerror(-result)}")

    bus = ctypes.c_void_p()
    if address := os.environ.get("SYSTEMD_BUS_ADDRESS"):
        os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = address
    check(lib.sd_bus_open_system(ctypes.byref(bus)))
    try:
        check(lib.sd_bus_set_method_call_timeout(bus, int(min(5, remaining(deadline)) * 1_000_000)))
        check(lib.sd_bus_call_method(
            bus, b"org.freedesktop.systemd1", b"/org/freedesktop/systemd1",
            b"org.freedesktop.systemd1.Manager", b"RefUnit", None, None, b"s",
            unit.encode(),
        ))
        yield
    finally:
        lib.sd_bus_unref(bus)


def unit_state(unit, deadline):
    result = subprocess.run(
        ["systemctl", "show", "--all", "--property=" + PROPERTIES, "--", unit],
        capture_output=True, text=True, timeout=min(5, remaining(deadline)),
    )
    require(result.returncode == 0,
            f"systemctl query failed ({result.returncode}): {result.stderr.strip()[:500]}")
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines())
    require(fields.keys() >= set(PROPERTIES.split(",")), "incomplete systemd state")
    require(fields["Id"] == unit and fields["LoadState"] == "loaded", "unit identity is inconclusive")
    return fields


def read_process(pid):
    proc = Path(f"/proc/{pid}")
    fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    return int(fields[1]), int(fields[19])


def process_in_group(pid, group):
    return f"0::{group}" in Path(f"/proc/{pid}/cgroup").read_text().splitlines()


def process_matches(pid, start):
    try:
        return read_process(pid)[1] == start
    except FileNotFoundError:
        return False


def process_environment(pid):
    # Check only the identity fields. Never log the process environment.
    entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    return dict(entry.split(b"=", 1) for entry in entries if b"=" in entry)


def configured_java_identity(proc, executable):
    """Resolve absolute and relative links within the supervisor's root."""
    require(Path(executable).is_absolute(), "configured Java executable must be absolute")
    pending = deque(executable.split("/"))
    links = 0
    with ExitStack() as files:
        root_fd = os.open(proc / "root", os.O_PATH | os.O_DIRECTORY)
        files.callback(os.close, root_fd)
        directories = [root_fd]
        while pending:
            name = pending.popleft()
            if name in {"", "."}:
                continue
            if name == "..":
                if len(directories) > 1:
                    directories.pop()
                continue
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directories[-1])
            files.callback(os.close, fd)
            info = os.fstat(fd)
            if stat.S_ISLNK(info.st_mode):
                links += 1
                require(links <= 40, "too many symbolic links in configured Java executable")
                target = os.readlink("", dir_fd=fd)
                if target.startswith("/"):
                    directories = [root_fd]
                pending.extendleft(reversed(target.split("/")))
            elif pending:
                require(stat.S_ISDIR(info.st_mode), "invalid configured Java executable path")
                directories.append(fd)
            else:
                require(stat.S_ISREG(info.st_mode) and info.st_mode & 0o111,
                        "configured Java executable is not an executable regular file")
                return info.st_dev, info.st_ino
    raise ValueError("configured Java executable does not resolve to a file")


def verify_java_identity(java, uid, expected):
    proc = Path(f"/proc/{java}")
    actual = (proc / "exe").stat()
    require((actual.st_dev, actual.st_ino) == expected and proc.stat().st_uid == uid,
            "running Java executable or user differs from the configured instance identity")


def cgroup_populated(group_path):
    try:
        events = dict(line.split() for line in (group_path / "cgroup.events").read_text().splitlines())
    except FileNotFoundError:
        if not group_path.exists():
            return False
        raise
    require(events.get("populated") in {"0", "1"}, "inconclusive cgroup population")
    return events["populated"] == "1"


def stop_minecraft(unit, timeout):
    match = re.fullmatch(r"capivara-instance-([A-Za-z0-9][A-Za-z0-9_.-]*)\.service", unit)
    require(match, "invalid Minecraft instance unit")
    require(timeout > 0, "shutdown timeout must be positive")
    instance = match[1]
    console = Path(f"/run/capivara-instance-console-{instance}/console.sock")
    deadline = time.monotonic() + timeout

    with retain_unit(unit, deadline):
        initial = unit_state(unit, deadline)
        require(initial["ActiveState"] == "active" and initial["SubState"] == "running"
                and initial["Result"] == "success" and initial["Restart"] == "no",
                "Minecraft unit is not in a confirmed running state")
        pid = int(initial["MainPID"])
        started = int(initial["ExecMainStartTimestampMonotonic"])
        invocation = initial["InvocationID"]
        group = initial["ControlGroup"]
        require(pid > 1 and initial["ExecMainPID"] == str(pid) and started > 0
                and re.fullmatch(r"[0-9a-f]{32}", invocation) and int(invocation, 16) != 0,
                "missing supervisor invocation identity")
        require(group.startswith("/") and Path(group).name == unit and ".." not in Path(group).parts,
                "invalid instance cgroup")
        group_path = CGROUP_ROOT / group.lstrip("/")
        supervisor_start = read_process(pid)[1]
        require(process_in_group(pid, group), "supervisor cgroup differs from systemd")
        env = process_environment(pid)
        require(env.get(b"CAPIVARA_INSTANCE_ID") == instance.encode()
                and env.get(b"CAPIVARA_GAME_ID") == b"minecraft"
                and env.get(b"CAPIVARA_ENVIRONMENT_ID", b"").startswith(b"minecraft.java."),
                "running supervisor belongs to a different instance or runtime")
        proc = Path(f"/proc/{pid}")
        argv = os.fsdecode((proc / "cmdline").read_bytes()).rstrip("\0").split("\0")
        require(len(argv) >= 6 and argv[0] == "/usr/bin/python3"
                and argv[2:5] == ["--socket", str(console), "--"]
                and Path(argv[1]).is_absolute() and Path(argv[5]).is_absolute(), "unexpected supervisor console command line")
        installed = proc / "root" / argv[1].lstrip("/")
        require(installed.is_file() and installed.stat().st_size == SUPERVISOR.stat().st_size
                and hashlib.sha256(installed.read_bytes()).digest()
                == hashlib.sha256(SUPERVISOR.read_bytes()).digest(),
                "running supervisor script does not match the supported console protocol")

        children = []
        for value in (group_path / "cgroup.procs").read_text().split():
            member = int(value)
            if member == pid:
                continue
            parent, start = read_process(member)
            if parent == pid and Path(os.readlink(f"/proc/{member}/exe")).name == "java":
                children.append((member, start))
        require(len(children) == 1, "could not identify exactly one Java child of the supervisor")
        java, java_start = children[0]
        require(process_in_group(java, group), "Java cgroup differs from systemd")
        uid = proc.stat().st_uid
        executable = configured_java_identity(proc, argv[5])
        verify_java_identity(java, uid, executable)
        console_stat = console.lstat()
        require(stat.S_ISSOCK(console_stat.st_mode) and console_stat.st_uid == uid,
                "invalid native console socket")

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(min(5, remaining(deadline)))
            peer.connect(str(console))
            peer_pid, peer_uid, _ = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            )
            require((peer_pid, peer_uid) == (pid, uid), "console peer is not the running supervisor")
            require(unit_state(unit, deadline) == initial
                    and process_matches(pid, supervisor_start) and process_matches(java, java_start)
                    and process_in_group(pid, group) and process_in_group(java, group),
                    "instance identity changed before writing to the native console")
            require(configured_java_identity(proc, argv[5]) == executable,
                    "configured Java executable changed before writing to the native console")
            verify_java_identity(java, uid, executable)
            peer.settimeout(min(5, remaining(deadline)))
            peer.sendall(b"stop\n")
            reply = bytearray()
            while b"\n" not in reply and len(reply) < 64:
                peer.settimeout(min(5, remaining(deadline)))
                chunk = peer.recv(64 - len(reply))
                if not chunk:
                    break
                reply.extend(chunk)
            require(reply == b"OK\n", "native console did not acknowledge the stop command")

        while True:
            state = unit_state(unit, deadline)
            require(state["InvocationID"] in {invocation, "", "0" * 32}
                    and int(state["ExecMainPID"]) == pid
                    and int(state["ExecMainStartTimestampMonotonic"]) == started
                    and state["ControlGroup"] in {group, ""}
                    and int(state["MainPID"]) in {pid, 0},
                    "instance invocation changed during shutdown")
            require(state["ActiveState"] != "failed" and state["Result"] == "success",
                    f"unclean Minecraft shutdown (state={state['ActiveState']}, "
                    f"result={state['Result']}, status={state['ExecMainStatus']})")
            if state["ActiveState"] == "inactive":
                require(state["SubState"] == "dead" and state["MainPID"] == "0"
                        and state["ExecMainCode"] == "1" and state["ExecMainStatus"] == "0"
                        and int(state["ExecMainExitTimestampMonotonic"]) >= started,
                        "systemd did not confirm a clean supervisor exit")
                require(not process_matches(pid, supervisor_start)
                        and not process_matches(java, java_start) and not cgroup_populated(group_path),
                        "Minecraft supervisor, Java or cgroup processes remain after shutdown")
                print(f"Native Minecraft shutdown confirmed: {unit} (supervisor={pid}, java={java})")
                return
            require(state["ActiveState"] in {"active", "deactivating"}, "inconclusive shutdown state")
            time.sleep(min(0.1, remaining(deadline)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("unit")
    parser.add_argument("timeout", type=int)
    args = parser.parse_args()
    try:
        stop_minecraft(args.unit, args.timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"[ERROR] Native Minecraft shutdown blocked for {args.unit}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
