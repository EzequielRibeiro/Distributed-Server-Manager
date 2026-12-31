"""Socket-activated root broker; the peer must be the actual systemd ControlPID.

Install this file and the standalone publisher in a root-owned immutable code
directory. Never import any Agent-writable Python module as root.
"""
import json
import os
from pathlib import Path
import pwd
import socket
import stat
import struct
import subprocess
import sys

ROOT=Path("/usr/lib/capivara-agent/dayz-prestart")
CLEAN_ENV={"PATH":"/usr/sbin:/usr/bin","LANG":"C","LC_ALL":"C"}


def trusted_code(path):
    for entry in (path,*path.parents):
        info=entry.lstat()
        if info.st_uid!=0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise PermissionError("untrusted pre-start code location")
    if not stat.S_ISREG(path.lstat().st_mode):
        raise PermissionError("pre-start code must be regular")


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
    if (snapshot.get("Id")!=unit or snapshot.get("LoadState")!="loaded"
        or snapshot.get("ActiveState")!="activating" or snapshot.get("SubState")!="start-pre"
        or snapshot.get("MainPID")!="0" or snapshot.get("ControlPID")!=str(pid)
        or uid<=0 or pid<=0):
        raise PermissionError("peer is not systemd pre-start ControlPID")
    account=user_lookup(snapshot.get("User") or "")
    if account.pw_uid!=uid:raise PermissionError("peer is not the runtime user")
    invocation=snapshot.get("InvocationID")
    import re
    if not isinstance(invocation,str) or not re.fullmatch(r"[0-9a-f]{32}",invocation) or invocation=="0"*32:
        raise ValueError("invalid invocation")
    return invocation


def agent_ticket(instance_id,invocation,agent_user):
    account=pwd.getpwnam(agent_user)
    groups=os.getgrouplist(account.pw_name,account.pw_gid)
    if account.pw_uid<=0 or account.pw_gid<=0 or 0 in groups:
        raise PermissionError("validator requires nonroot Agent identity")
    script=ROOT/"validate.py"
    trusted_code(script)
    result=subprocess.run(["/usr/bin/python3","-I",str(script),instance_id,invocation],
        stdin=subprocess.DEVNULL,capture_output=True,timeout=15,check=True,
        user=account.pw_uid,group=account.pw_gid,extra_groups=groups,
        cwd="/",env=CLEAN_ENV)
    if len(result.stdout)>8192:raise ValueError("oversized ticket")
    return json.loads(result.stdout)


def handle(connection,agent_user):
    publisher=ROOT/"dayz_interval_prestart_publish.py"
    trusted_code(publisher)
    sys.path.insert(0,str(ROOT))
    from dayz_interval_prestart_publish import _unit_name,_snapshot,publish_prestart_ticket
    pid,uid,_=struct.unpack("3i",connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize("3i")))
    instance_id=request_id(connection)
    unit=_unit_name(instance_id)
    first=_snapshot(unit)
    invocation=check_peer(first,unit=unit,pid=pid,uid=uid)
    ticket=agent_ticket(instance_id,invocation,agent_user)
    if _snapshot(unit)!=first:raise PermissionError("pre-start peer changed")
    if ticket is not None:
        if ticket.get("instance_id")!=instance_id or ticket.get("invocation_id")!=invocation:
            raise ValueError("validator ticket mismatch")
        publish_prestart_ticket(ticket,expected_control_pid=pid)


def main():
    if os.geteuid()!=0 or len(sys.argv)!=2:return 1
    trusted_code(ROOT/"broker.py")
    with socket.socket(fileno=os.dup(0)) as connection:
        try:
            handle(connection,sys.argv[1])
            connection.sendall(b"ok\n")
            return 0
        except Exception:
            try:connection.sendall(b"no\n")
            except OSError:pass
            return 1


if __name__=="__main__":
    raise SystemExit(main())
