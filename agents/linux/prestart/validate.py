"""Runs as the installed nonroot control account, never root.

The root broker supplies paths from its fixed root-owned scope descriptor;
the game socket peer cannot choose them. The validator uses the staged
code beside itself, not imports from the mutable Hybrid product tree.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

MAX_STATE_BYTES=2*1024*1024


def _require_unprivileged():
    if os.geteuid()==0 or os.getegid()==0 or 0 in os.getgroups():
        raise PermissionError("validator must run as nonroot control identity")
    status=dict(line.split(":",1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    if any(int(status[name].strip(),16) for name in ("CapEff","CapPrm","CapAmb")):
        raise PermissionError("validator retained process capabilities")
    # With an explicitly ambient-capable parent, Linux can retain an
    # inheritable mask after dropping UID. NoNewPrivs must prevent any
    # later exec from converting that mask into usable privileges.
    if int(status["CapInh"].strip(),16) and status["NoNewPrivs"].strip()!="1":
        raise PermissionError("validator inheritable capabilities without no-new-privileges")


def _token(value):
    if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}",value):
        raise ValueError("invalid identity")
    return value


def _absolute(value):
    if not isinstance(value,str) or not value.startswith("/") or ".." in Path(value).parts or any(c in value for c in ("\x00","\r","\n")):
        raise ValueError("invalid installed scope path")
    return Path(value)


def _load(path, *, optional=False):
    owner=os.geteuid()
    try:
        dfd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    except FileNotFoundError:
        if optional:return None
        raise
    try:
        directory=os.fstat(dfd)
        if directory.st_uid!=owner or directory.st_mode&0o022:
            raise PermissionError("untrusted Agent state directory")
        try:
            fd=os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=dfd)
        except FileNotFoundError:
            if optional:return None
            raise
        with os.fdopen(fd,"rb") as stream:
            info=os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=owner or info.st_mode&0o022 or info.st_size>MAX_STATE_BYTES:
                raise PermissionError("untrusted Agent record")
            data=stream.read(MAX_STATE_BYTES+1)
        if len(data)>MAX_STATE_BYTES:raise ValueError("oversized Agent record")
        value=json.loads(data)
        if not isinstance(value,dict):raise ValueError("invalid Agent record")
        return value
    finally:
        os.close(dfd)


def validate(instance_id,invocation_id,agent_id,state_dir,config_path):
    _require_unprivileged()
    instance_id,agent_id=_token(instance_id),_token(agent_id)
    if not re.fullmatch(r"[0-9a-f]{32}",invocation_id) or invocation_id=="0"*32:
        raise ValueError("bad invocation")
    state,config_path=_absolute(state_dir),_absolute(config_path)
    config=_load(config_path,optional=True)
    if config is None or config.get("agent_id")!=agent_id:
        return {"status":"not-owner"}
    record=_load(state/"instances"/(instance_id+".json"))
    if (record.get("instance_id")!=instance_id or record.get("agent_id")!=agent_id
        or record.get("game_id")!="dayz" or record.get("adapter")!="systemd"):
        raise ValueError("not the local DayZ unit")
    fence=_load(state/"dayz-interval-start-fences"/(instance_id+".json"),optional=True)
    if fence is None or fence.get("authorized") is not True:
        return {"status":"no-ticket"}
    history=_load(state/"dayz-native-restart-history"/(_token(fence.get("preparation_command_id"))+".json"))
    # The staged snapshot includes the minimal shared modules. -I excludes
    # PYTHONPATH and user-site code; root never imports these game validators.
    directory=Path(__file__).resolve().parent
    sys.path.insert(0,str(directory))
    from dayz_interval_reconcile_fence import authorized_prestart_ticket
    boot=Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip().replace("-","")
    ticket=authorized_prestart_ticket(state,record,history,boot_id=boot,invocation_id=invocation_id,
        monotonic_us=time.monotonic_ns()//1000,created_at=datetime.now(timezone.utc))
    return {"status":"ticket","ticket":ticket}


if __name__=="__main__":
    try:
        if len(sys.argv)!=6:raise ValueError("invalid request")
        output=json.dumps(validate(*sys.argv[1:]),allow_nan=False,separators=(",",":"))
        if len(output.encode())>8192:raise ValueError("oversized ticket")
        print(output)
    except Exception as exc:
        # Only immutable code identifiers are reported. The caller may
        # journal this bounded diagnostic, never raw Agent state or XML.
        tb=exc.__traceback__
        while tb is not None and tb.tb_next is not None:tb=tb.tb_next
        location=f"{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}" if tb is not None else "unknown"
        print(f"validator rejected: {type(exc).__name__} at {location}",file=sys.stderr,flush=True)
        raise SystemExit(1)
