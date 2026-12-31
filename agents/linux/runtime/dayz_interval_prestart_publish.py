"""Root-side publication of a validated pre-start ticket.

Only a dedicated trusted privileged helper may call publish_prestart_ticket.
The game service must never be given a root ExecStartPre command that inherits
its environment. Validation of the Agent fence/history and game-controlled
configuration belongs to an unprivileged Agent-side process. This module
only consumes its bounded ticket and samples systemd independently.

No unit, privilege grant, or directory is installed here.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import time

MAX_TICKET_BYTES = 8192
TICKET_DIR = Path("/var/lib/capivara-dayz-prestart")

_TOKEN = re.compile(r"[A-Za-z0-9._-]{1,191}")
_ID = re.compile(r"[0-9a-f]{32}")
_MAX_AGE_US = 60_000_000
_SYSTEMD_DIR = Path("/etc/systemd/system")


def _valid_token(value):
    return isinstance(value, str) and bool(_TOKEN.fullmatch(value))


def _valid_id(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value)) and value != "0" * 32


def _unit_name(instance_id):
    if not _valid_token(instance_id):
        raise ValueError("invalid pre-start instance identity")
    return f"capivara-instance-{instance_id}.service"


def _check_context(ticket, snapshot, *, boot_id, monotonic_us, now):
    """Reject stale or non-pre-start systemd identity."""
    if not isinstance(ticket, dict) or ticket.get("kind") != "CapivaraDayZIntervalPreStart":
        raise ValueError("invalid pre-start ticket")
    instance_id = ticket.get("instance_id")
    unit = _unit_name(instance_id)
    if not _valid_token(ticket.get("agent_id")) or not _valid_token(ticket.get("preparation_command_id")):
        raise ValueError("invalid pre-start owner")
    invocation = ticket.get("invocation_id")
    if (
        snapshot.get("Id") != unit
        or snapshot.get("LoadState") != "loaded"
        or snapshot.get("ActiveState") != "activating"
        or snapshot.get("SubState") != "start-pre"
        or snapshot.get("MainPID") != "0"
        or not str(snapshot.get("ControlPID", "")).isdigit()
        or int(snapshot["ControlPID"]) <= 0
        or not _valid_id(boot_id)
        or ticket.get("boot_id") != boot_id
        or not _valid_id(invocation)
        or snapshot.get("InvocationID") != invocation
    ):
        raise ValueError("unit is not in the ticket's systemd pre-start invocation")
    issued = ticket.get("pre_start_monotonic_us")
    if type(issued) is not int or not 0 < issued <= monotonic_us or monotonic_us - issued > _MAX_AGE_US:
        raise ValueError("stale pre-start monotonic identity")
    created = datetime.fromisoformat(str(ticket.get("created_at")).replace("Z", "+00:00"))
    if created.tzinfo is None or not 0 <= (now - created).total_seconds() <= 60:
        raise ValueError("stale pre-start UTC identity")
    if abs((now-created).total_seconds() - (monotonic_us-issued)/1_000_000) > 5:
        raise ValueError("inconsistent pre-start clock identity")
    policy = ticket.get("interval_policy")
    if (not isinstance(policy, dict) or policy.get("schedule_mode") != "interval"
        or type(policy.get("interval_seconds")) is not int
        or not 3600 <= policy["interval_seconds"] <= 604800
        or policy["interval_seconds"] % 60
        or type(policy.get("policy_revision")) is not int or policy["policy_revision"] < 1
        or not isinstance(ticket.get("configuration_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", ticket["configuration_sha256"])
        or not isinstance(ticket.get("mission"), str) or not ticket["mission"]):
        raise ValueError("invalid pre-start preparation identity")


def _trusted_file(info, owner):
    return info.st_uid == owner and not info.st_mode & 0o022


def _owned_unit_agent(instance_id, snapshot, *, directory=_SYSTEMD_DIR, owner=0):
    """Read only the actual root-owned fragment and return its canonical Agent."""
    unit = _unit_name(instance_id)
    expected = directory / unit
    if snapshot.get("FragmentPath") != str(expected):
        raise ValueError("unexpected systemd unit fragment")
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not _trusted_file(os.fstat(dfd), owner):
            raise PermissionError("untrusted systemd unit directory")
        fd = os.open(unit, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not _trusted_file(info, owner) or info.st_size > 262144:
                raise PermissionError("untrusted systemd unit fragment")
            raw = stream.read(262145)
            if len(raw) > 262144:
                raise ValueError("oversized systemd unit fragment")
            lines = set(raw.decode("utf-8").splitlines())
        agents = [line.partition("=")[2] for line in lines if line.startswith("X-Capivara-Agent=")]
        if (not {
            "X-Capivara-GeneratedBy=capivara-instance-runtime-v1",
            f"X-Capivara-Instance={instance_id}",
        }.issubset(lines) or len(agents)!=1 or not _valid_token(agents[0])
          or not any(line == "X-Capivara-Runtime=dayz" or line.startswith("X-Capivara-Runtime=dayz.") for line in lines)):
            raise PermissionError("systemd fragment does not match DayZ instance")
        return agents[0]
    finally:
        os.close(dfd)


def _check_unit_file(ticket, snapshot, *, directory=_SYSTEMD_DIR, owner=0):
    if _owned_unit_agent(ticket["instance_id"], snapshot, directory=directory, owner=owner) != ticket["agent_id"]:
        raise PermissionError("systemd fragment does not match ticket owner")


def _atomic_write(ticket, *, directory, owner):
    """Directory-relative, no-follow atomic publication; never create a directory."""
    _unit_name(ticket["instance_id"])
    data = json.dumps(ticket, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(data) > MAX_TICKET_BYTES:
        raise ValueError("oversized pre-start ticket")
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temp = None
    try:
        if not _trusted_file(os.fstat(dfd), owner):
            raise PermissionError("untrusted pre-start ticket directory")
        name = ticket["instance_id"] + ".json"
        candidate = ".ticket-" + secrets.token_hex(16)
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        temp = candidate
        with os.fdopen(fd, "wb") as stream:
            if os.fstat(stream.fileno()).st_uid != owner:
                raise PermissionError("unexpected pre-start ticket writer")
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        temp = None
        os.fsync(dfd)
    finally:
        if temp is not None:
            try:
                os.unlink(temp, dir_fd=dfd)
            except FileNotFoundError:
                pass
        os.close(dfd)


def _snapshot(unit):
    properties = ("Id", "LoadState", "ActiveState", "SubState", "MainPID", "ControlPID", "InvocationID", "FragmentPath", "User")
    result = subprocess.run(
        ["/usr/bin/systemctl", "--system", "--no-pager", "show", unit,
         *[f"--property={name}" for name in properties]],
        capture_output=True, text=True, timeout=5, check=True,
        env={"PATH": "/usr/sbin:/usr/bin", "LANG": "C", "LC_ALL": "C"},
    )
    values = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in properties:
            if key in values:
                raise ValueError("duplicate systemd property")
            values[key] = value
    return values


def publish_prestart_ticket(ticket, *, expected_control_pid=None):
    """Publish only while the owned unit is in the matching real pre-start.

    Requires a root-owned installed code path and a ticket obtained from the
    trusted Agent-side validator in the same blocking pre-start protocol.
    Not a command-line interface and not callable by games.
    """
    if os.geteuid() != 0:
        raise PermissionError("pre-start publication requires trusted root helper")
    if not isinstance(ticket, dict):
        raise ValueError("invalid pre-start ticket")
    unit = _unit_name(ticket.get("instance_id"))
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip().lower().replace("-", "")
    snapshot = _snapshot(unit)
    if expected_control_pid is not None and snapshot.get("ControlPID") != str(expected_control_pid):
        raise PermissionError("pre-start caller changed")
    _check_context(ticket, snapshot, boot_id=boot_id, monotonic_us=time.monotonic_ns()//1000,
                   now=datetime.now(timezone.utc))
    _check_unit_file(ticket, snapshot)
    # Ensure the same pre-start subprocess is still blocking ExecStart.
    fresh = _snapshot(unit)
    if fresh != snapshot:
        raise ValueError("systemd pre-start identity changed before publication")
    _check_context(ticket, fresh, boot_id=boot_id, monotonic_us=time.monotonic_ns()//1000,
                   now=datetime.now(timezone.utc))
    _atomic_write(ticket, directory=TICKET_DIR, owner=0)
