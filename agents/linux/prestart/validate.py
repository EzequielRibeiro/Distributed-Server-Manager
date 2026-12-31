"""Runs as the Agent account, never root; validates local authorized evidence."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time

STATE=Path("/var/lib/capivara-agent")
INSTALL=Path("/opt/capivara-agent")


def _token(value):
    if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}",value):
        raise ValueError("invalid identity")
    return value


def _load(path):
    with path.open("rb") as stream:
        data=stream.read(262145)
    if len(data)>262144:raise ValueError("oversized Agent record")
    value=json.loads(data)
    if not isinstance(value,dict):raise ValueError("invalid Agent record")
    return value


def validate(instance_id,invocation_id):
    if os.geteuid()==0:raise PermissionError("validator must not run as root")
    instance_id=_token(instance_id)
    if not re.fullmatch(r"[0-9a-f]{32}",invocation_id):raise ValueError("bad invocation")
    record=_load(STATE/"instances"/(instance_id+".json"))
    if (record.get("instance_id")!=instance_id or record.get("game_id")!="dayz"
        or record.get("adapter")!="systemd"):
        raise ValueError("not a local DayZ unit")
    try:fence=_load(STATE/"dayz-interval-start-fences"/(instance_id+".json"))
    except FileNotFoundError:return None
    history=_load(STATE/"dayz-native-restart-history"/(_token(fence.get("preparation_command_id"))+".json"))
    for directory in (INSTALL/"runtime",INSTALL/"common"):
        sys.path.insert(0,str(directory))
    from dayz_interval_reconcile_fence import authorized_prestart_ticket
    boot=Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip().replace("-","")
    return authorized_prestart_ticket(STATE,record,history,boot_id=boot,invocation_id=invocation_id,
        monotonic_us=time.monotonic_ns()//1000,created_at=datetime.now(timezone.utc))


if __name__=="__main__":
    try:
        if len(sys.argv)!=3:raise ValueError("invalid request")
        output=json.dumps(validate(*sys.argv[1:]),allow_nan=False,separators=(",",":"))
        if len(output.encode())>8192:raise ValueError("oversized ticket")
        print(output)
    except Exception:
        raise SystemExit(1)
