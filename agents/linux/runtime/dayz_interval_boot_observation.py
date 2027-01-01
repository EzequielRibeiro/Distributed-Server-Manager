"""Read-only heartbeat evidence from a trusted systemd pre-start producer.

The producer is intentionally not installed by this module. Missing, unsafe
or stale tickets never arm an interval. Do not use game-owned paths for tickets.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat

from dayz_messages import interval_policy_for_command, startup_configuration_sha256

TICKET_DIR = Path("/var/lib/capivara-dayz-prestart")
MAX_TICKET_BYTES = 8192
MAX_OBSERVATIONS = 64


def _trusted(st, owner):
    return st.st_uid == owner and not st.st_mode & 0o022


def read_ticket(instance_id, *, directory=TICKET_DIR, owner=0):
    """Open a root-owned directory and regular file without following symlinks."""
    if not isinstance(instance_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}", instance_id):
        return None
    try:
        dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not _trusted(os.fstat(dfd), owner):
                return None
            fd = os.open(instance_id + ".json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or not _trusted(info, owner) or info.st_size > MAX_TICKET_BYTES:
                    return None
                raw = stream.read(MAX_TICKET_BYTES + 1)
                if len(raw) > MAX_TICKET_BYTES:
                    return None
                value = json.loads(raw)
                return value if isinstance(value, dict) else None
        finally:
            os.close(dfd)
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def boot_observation(record, process, *, ticket, observed_at):
    """Correlate a local ticket with current systemd identity and file digest."""
    if not isinstance(ticket, dict) or not isinstance(process, dict):
        return None
    if (record.get("game_id") != "dayz" or record.get("adapter") != "systemd"
        or ticket.get("kind") != "CapivaraDayZIntervalPreStart"
        or ticket.get("instance_id") != record.get("instance_id")
        or ticket.get("agent_id") != record.get("agent_id")
        or process.get("adapter") != "systemd" or process.get("available") is not True
        or process.get("active_state") != "active"
        or type(process.get("main_pid")) is not int or process["main_pid"] <= 0
        or process.get("exec_main_pid") != process["main_pid"]
        or process.get("main_exit_monotonic_us") not in (None, 0)):
        return None
    for field in ("boot_id","invocation_id"):
        value = ticket.get(field)
        if not isinstance(value,str) or not re.fullmatch(r"[0-9a-f]{32}",value) or value == "0"*32 or value != process.get(field):
            return None
    before, started, sampled = (ticket.get("pre_start_monotonic_us"),
        process.get("main_start_monotonic_us"), process.get("observed_monotonic_us"))
    if (any(type(v) is not int for v in (before,started,sampled))
        or not 0 < before <= started <= sampled or started-before > 300_000_000):
        return None
    try:
        policy = interval_policy_for_command({"payload":ticket.get("interval_policy")})
        if not policy or "policy_revision" not in policy:
            return None
        digest = startup_configuration_sha256(record,policy["interval_seconds"]//60)
        if digest != ticket.get("configuration_sha256"):
            return None
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    fields = ("available","active_state","main_pid","exec_main_pid","boot_id","invocation_id",
              "main_start_monotonic_us","main_exit_monotonic_us","observed_monotonic_us")
    return {"kind":"CapivaraDayZIntervalBootObservation","instance_id":record["instance_id"],
            "agent_id":record["agent_id"],"pre_start":ticket,"configuration_sha256":digest,
            "observed_at":observed_at.astimezone(timezone.utc).isoformat().replace("+00:00","Z"),
            "process":{key:process.get(key) for key in fields}}
