"""Explicit operator staging from a root-owned, verified release source.

Does not call systemctl, reload units, restart games, or enable the hook.
A separate activation decision creates the root-owned 'enabled' marker.
"""
import argparse
import json
import os
import pwd
from pathlib import Path
import stat
import tempfile

SOURCE=Path(__file__).absolute().parent
TARGET=Path("/usr/lib/capivara-agent/dayz-prestart")
UNITS=Path("/etc/systemd/system")
TICKETS=Path("/var/lib/capivara-dayz-prestart")


def _trusted(path, directory=False):
    for entry in (path,*path.parents):
        st=entry.lstat()
        if st.st_uid!=0 or st.st_mode & 0o022 or stat.S_ISLNK(st.st_mode):
            raise PermissionError("untrusted staging location")
    if not (stat.S_ISDIR(path.lstat().st_mode) if directory else stat.S_ISREG(path.lstat().st_mode)):
        raise PermissionError("unexpected staging file type")


def _directory(path):
    if not path.exists():
        _directory(path.parent)
        path.mkdir(mode=0o755)
    _trusted(path,directory=True)


def _write(target,data,mode=0o644):
    _trusted(target.parent,directory=True)
    if target.exists() or target.is_symlink():_trusted(target)
    fd,name=tempfile.mkstemp(prefix=".staging-",dir=target.parent)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(data);stream.flush()
            os.fchmod(stream.fileno(),mode);os.fsync(stream.fileno())
        os.replace(name,target)
        dfd=os.open(target.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(dfd)
        finally:os.close(dfd)
    finally:
        try:os.unlink(name)
        except FileNotFoundError:pass


def _copy(source,target):
    _trusted(source)
    _write(target,source.read_bytes())


def _scope(role,state,config,user):
    if role not in {"standalone","hybrid"}:
        raise ValueError("invalid installation role")
    for path in (state,config):
        if not isinstance(path,str) or not path.startswith("/") or ".." in Path(path).parts or any(c in path for c in ("\x00","\r","\n")):
            raise ValueError("invalid installed scope path")
    identity=pwd.getpwnam(user)
    if (identity.pw_uid<=0 or identity.pw_gid<=0 or user in {"root","capivara-instance"}
        or 0 in os.getgrouplist(user,identity.pw_gid)):
        raise PermissionError("invalid nonroot control identity")
    return {"control_user":user,"state_dir":state,"config_path":config}


def stage(role="standalone",state="/var/lib/capivara-agent",config="/etc/capivara-agent/agent.json",user="capivara-agent"):
    if os.geteuid()!=0:raise PermissionError("operator staging requires root")
    _trusted(SOURCE/"stage.py")
    scope=_scope(role,state,config,user)
    # Resolve all fixed sources and require root-owned custody before writing.
    common=SOURCE.parent/"common"
    if not common.is_dir():common=SOURCE.parent.parent/"common"
    files={name:SOURCE/name for name in ("client.py","broker.py","validate.py")}
    for name in ("dayz_interval_prestart_publish.py","dayz_interval_reconcile_fence.py"):
        files[name]=SOURCE.parent/"runtime"/name
    for name in ("dayz_interval_prestart.py","dayz_messages.py"):
        files[name]=common/name
    for source in (*files.values(),SOURCE/"capivara-dayz-prestart.socket",SOURCE/"capivara-dayz-prestart@.service"):
        _trusted(source)
    for path in (TARGET,UNITS,TICKETS):_directory(path)
    if (TARGET/"enabled").exists() or (TARGET/"enabled").is_symlink():
        raise RuntimeError("active integration must be updated via the approved upgrade flow")
    if Path("/run/capivara-dayz-prestart.sock").exists():
        raise RuntimeError("socket integration must be inactive before staging")
    for name,source in files.items():
        _copy(source,TARGET/name)
    for name in ("capivara-dayz-prestart.socket","capivara-dayz-prestart@.service"):
        _copy(SOURCE/name,UNITS/name)
    _write(TARGET/(role+".json"),json.dumps(scope,sort_keys=True,separators=(",",":")).encode("utf-8"),0o600)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role",choices=("standalone","hybrid"),default="standalone")
    parser.add_argument("--state-dir")
    parser.add_argument("--config-path")
    parser.add_argument("--control-user")
    args=parser.parse_args()
    if args.role=="hybrid" and not all((args.state_dir,args.config_path,args.control_user)):
        parser.error("Hybrid requires explicit state directory, config path and control identity")
    stage(args.role,args.state_dir or "/var/lib/capivara-agent",
          args.config_path or "/etc/capivara-agent/agent.json",args.control_user or "capivara-agent")


if __name__=="__main__":
    main()
