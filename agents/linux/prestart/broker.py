"""Socket-activated root broker; the peer must be the actual systemd ControlPID.

Install this file and the standalone publisher in a root-owned immutable code
directory. Never import any Agent-writable Python module as root.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import struct
import subprocess
import sys

ROOT=Path("/usr/lib/capivara-agent/dayz-prestart")
CLEAN_ENV={"PATH":"/usr/sbin:/usr/bin","LANG":"C","LC_ALL":"C"}
_ROOT_UID=0


def _rejection_diagnostic(exc):
    """Log code location only; never request data, paths, XML or raw stderr."""
    tb=exc.__traceback__
    frames=[]
    while tb is not None:
        frames.append(f"{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}")
        tb=tb.tb_next
    location=" > ".join(frames[-8:]) if frames else "unknown"
    detail=f"pre-start rejected: {type(exc).__name__} at {location}"
    if isinstance(exc,subprocess.CalledProcessError):
        detail+=f" (exit={exc.returncode})"
        # Accept only the fixed diagnostic format from the immutable validator.
        child=exc.stderr
        if isinstance(child,bytes):
            child=child.decode("ascii",errors="replace").strip()
            if re.fullmatch(r"validator rejected: [A-Za-z_][A-Za-z0-9_]* at (?:[A-Za-z_][A-Za-z0-9_]*|<module>):[0-9]{1,6}",child):
                detail+="; "+child
    elif isinstance(exc,OSError) and exc.errno is not None:
        detail+=f" (errno={exc.errno})"
        if exc.errno==1:
            # Report only the capabilities needed to switch to a lesser UID;
            # never the process environment or the raw contents of /proc.
            try:
                status=dict(line.split(":",1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
                effective=int(status["CapEff"].strip(),16)
                detail+=f" (setuid={bool(effective & (1<<7))},setgid={bool(effective & (1<<6))},no_new_privs={status['NoNewPrivs'].strip()=='1'})"
            except (OSError,KeyError,ValueError):pass
    return detail


def trusted_code(path):
    for entry in (path,*path.parents):
        info=entry.lstat()
        if info.st_uid!=0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise PermissionError("untrusted pre-start code location")
    if not stat.S_ISREG(path.lstat().st_mode):
        raise PermissionError("pre-start code must be regular")


@contextmanager
def enabled_session():
    """Serialize marker/role changes against attestation and publication."""
    path=ROOT/".lifecycle.lock"
    trusted_code(path)
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=_ROOT_UID
            or stat.S_IMODE(info.st_mode)!=0o600 or info.st_nlink!=1 or info.st_size!=0):
            raise PermissionError("unsafe lifecycle lock")
        fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
        trusted_code(ROOT/"enabled")
        yield
    finally:
        os.close(fd)


def request_id(connection):
    connection.settimeout(3)
    data=bytearray()
    while len(data)<=512:
        block=connection.recv(513-len(data))
        if not block:break
        data.extend(block)
    if len(data)>512:raise ValueError("oversized request")
    request=json.loads(data)
    if not isinstance(request,dict) or set(request)!={"instance_id"}:
        raise ValueError("invalid request")
    return request["instance_id"]


def check_peer(snapshot, *, unit, pid, uid, user_lookup=pwd.getpwnam):
    failed=tuple(name for name,ok in (
        ("unit",snapshot.get("Id")==unit),
        ("loaded",snapshot.get("LoadState")=="loaded"),
        ("activating",snapshot.get("ActiveState")=="activating"),
        ("start-pre",snapshot.get("SubState")=="start-pre"),
        ("no-main-pid",snapshot.get("MainPID")=="0"),
        ("control-pid",snapshot.get("ControlPID")==str(pid)),
        ("nonroot-peer",uid>0 and pid>0),
    ) if not ok)
    if failed:
        print("pre-start peer rejected: "+",".join(failed),file=sys.stderr,flush=True)
        raise PermissionError("peer is not systemd pre-start ControlPID")
    account=user_lookup(snapshot.get("User") or "")
    if account.pw_uid!=uid:raise PermissionError("peer is not the runtime user")
    invocation=snapshot.get("InvocationID")
    if not isinstance(invocation,str) or not re.fullmatch(r"[0-9a-f]{32}",invocation) or invocation=="0"*32:
        raise ValueError("invalid invocation")
    return invocation


def _scope(name):
    path=ROOT/name
    try:trusted_code(path)
    except FileNotFoundError:return None
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022 or info.st_size>8192:
            raise PermissionError("unsafe installed validator scope")
        raw=stream.read(8193)
    if len(raw)>8192:raise ValueError("oversized installed validator scope")
    scope=json.loads(raw)
    if not isinstance(scope,dict) or set(scope)!={"control_user","state_dir","config_path"}:
        raise ValueError("invalid installed validator scope")
    return scope


def agent_ticket(instance_id,invocation,agent_user,*,agent_id=None,state_dir=None,config_path=None,peer_uid=None):
    account=pwd.getpwnam(agent_user)
    groups=os.getgrouplist(account.pw_name,account.pw_gid)
    if account.pw_uid<=0 or account.pw_gid<=0 or 0 in groups or account.pw_uid==peer_uid:
        raise PermissionError("validator requires distinct nonroot Agent identity")
    for path in (state_dir,config_path):
        if not isinstance(path,str) or not path.startswith("/") or ".." in Path(path).parts or any(c in path for c in ("\x00","\r","\n")):
            raise ValueError("invalid installed validator path")
    script=ROOT/"validate.py"
    trusted_code(script)
    for name in ("dayz_interval_reconcile_fence.py","dayz_interval_prestart.py","dayz_messages.py"):
        trusted_code(ROOT/name)
    result=subprocess.run(["/usr/bin/python3","-I","-B",str(script),instance_id,invocation,
        agent_id,state_dir,config_path],stdin=subprocess.DEVNULL,capture_output=True,timeout=8,check=True,
        user=account.pw_uid,group=account.pw_gid,extra_groups=groups,
        cwd="/",env=CLEAN_ENV)
    if len(result.stdout)>8192:raise ValueError("oversized ticket")
    value=json.loads(result.stdout)
    if not isinstance(value,dict) or value.get("status") not in {"not-owner","no-ticket","ticket"}:
        raise ValueError("invalid validator result")
    return value


def handle(connection):
    publisher=ROOT/"dayz_interval_prestart_publish.py"
    trusted_code(publisher)
    sys.path.insert(0,str(ROOT))
    from dayz_interval_prestart_publish import _unit_name,_snapshot,_owned_unit_agent,publish_prestart_ticket
    pid,uid,_=struct.unpack("3i",connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize("3i")))
    instance_id=request_id(connection)
    unit=_unit_name(instance_id)
    first=_snapshot(unit)
    invocation=check_peer(first,unit=unit,pid=pid,uid=uid)
    agent_id=_owned_unit_agent(instance_id,first)
    owned=[]
    for name in ("standalone.json","hybrid.json"):
        scope=_scope(name)
        if scope is None:continue
        result=agent_ticket(instance_id,invocation,scope["control_user"],agent_id=agent_id,
            state_dir=scope["state_dir"],config_path=scope["config_path"],peer_uid=uid)
        if result["status"]!="not-owner":owned.append(result)
    if len(owned)!=1:raise PermissionError("no unique installed Agent/Hybrid owner")
    if _snapshot(unit)!=first:raise PermissionError("pre-start peer changed")
    if owned[0]["status"]=="ticket":
        ticket=owned[0].get("ticket")
        if (not isinstance(ticket,dict) or ticket.get("instance_id")!=instance_id
            or ticket.get("agent_id")!=agent_id or ticket.get("invocation_id")!=invocation):
            raise ValueError("validator ticket mismatch")
        publish_prestart_ticket(ticket,expected_control_pid=pid)


def main():
    if os.geteuid()!=0 or len(sys.argv)!=1:return 1
    trusted_code(ROOT/"broker.py")
    with socket.socket(fileno=os.dup(0)) as connection:
        try:
            with enabled_session():
                handle(connection)
            connection.sendall(b"ok\n")
            return 0
        except Exception as exc:
            print(_rejection_diagnostic(exc),file=sys.stderr,flush=True)
            try:connection.sendall(b"no\n")
            except OSError:pass
            return 1


if __name__=="__main__":
    raise SystemExit(main())
