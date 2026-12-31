"""Explicit operator staging from a root-owned, verified release source.

Staging never calls systemctl or enables the hook. Explicit activation,
deactivation and role retirement manage only the attestation socket; never
rewrite a game unit, restart a game or erase a ticket.
"""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
import pwd
from pathlib import Path
import stat
import subprocess
import tempfile

SOURCE=Path(__file__).absolute().parent
TARGET=Path("/usr/lib/capivara-agent/dayz-prestart")
UNITS=Path("/etc/systemd/system")
TICKETS=Path("/var/lib/capivara-dayz-prestart")
SOCKET_UNIT="capivara-dayz-prestart.socket"
SERVICE_UNIT="capivara-dayz-prestart@.service"
LOCK_NAME=".lifecycle.lock"
_ROOT_UID=0


def _trusted(path, directory=False):
    for entry in (path,*path.parents):
        st=entry.lstat()
        if st.st_uid!=_ROOT_UID or st.st_mode & 0o022 or stat.S_ISLNK(st.st_mode):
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


def _require_root():
    if os.geteuid()!=0:raise PermissionError("operator action requires root")
    _trusted(SOURCE/"stage.py")


def _present(path):
    return os.path.lexists(path)


@contextmanager
def _exclusive():
    """One stable lock inode shared with the broker; never unlink it."""
    _trusted(TARGET,directory=True)
    fd=os.open(TARGET/LOCK_NAME,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,0o600)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=_ROOT_UID
            or stat.S_IMODE(info.st_mode)!=0o600 or info.st_nlink!=1 or info.st_size!=0):
            raise PermissionError("unsafe lifecycle lock")
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _unlink(path):
    if _present(path):
        _trusted(path)
        path.unlink()
        fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)


def _systemctl(*args):
    subprocess.run(("/usr/bin/systemctl","--system","--no-pager","--no-ask-password",*args),
                   check=True,timeout=30,stdin=subprocess.DEVNULL,capture_output=True,
                   env={"PATH":"/usr/sbin:/usr/bin","LANG":"C","LC_ALL":"C"})


def _roles():
    roles=[]
    for role in ("standalone","hybrid"):
        path=TARGET/(role+".json")
        if _present(path):
            _trusted(path)
            info=path.stat()
            if stat.S_IMODE(info.st_mode)!=0o600 or info.st_nlink!=1 or not 0<info.st_size<=8192:
                raise PermissionError("unsafe staged scope")
            with path.open("rb") as stream:
                value=json.loads(stream.read(8193))
            if not isinstance(value,dict) or set(value)!={"control_user","state_dir","config_path"}:
                raise ValueError("invalid staged scope")
            _scope(role,value["state_dir"],value["config_path"],value["control_user"])
            roles.append(role)
    return roles


def activate():
    _require_root()
    with _exclusive():
        if not _roles():raise RuntimeError("no staged scope")
        for name,source in _sources().items():
            _trusted(source)
            _trusted(TARGET/name)
            if (TARGET/name).read_bytes()!=source.read_bytes():
                raise RuntimeError("installed code differs from verified staging source")
        _trusted(TICKETS,directory=True)
        for name in (SOCKET_UNIT,SERVICE_UNIT):
            _trusted(UNITS/name)
            _trusted(SOURCE/name)
            if (UNITS/name).read_bytes()!=(SOURCE/name).read_bytes():
                raise RuntimeError("installed unit differs from verified staging source")
        marker=TARGET/"enabled"
        if _present(marker):
            _trusted(marker)
            _systemctl("start",SOCKET_UNIT)
            _systemctl("is-active","--quiet",SOCKET_UNIT)
            return
        # The running listener cannot attest until the marker is committed.
        _systemctl("daemon-reload")
        try:
            _systemctl("start",SOCKET_UNIT)
            _systemctl("is-active","--quiet",SOCKET_UNIT)
            _write(marker,b"v1\n",0o644)
        except Exception:
            _unlink(marker)
            # Fail closed even when the listener cannot be stopped.
            try:_systemctl("stop",SOCKET_UNIT)
            except Exception:pass
            raise


def _deactivate_locked():
    # Existing game units may have Wants=socket. Even if they pull it back
    # in, the broker's shared lock + marker gate denies new attestations.
    _unlink(TARGET/"enabled")
    if _present(UNITS/SOCKET_UNIT):
        _trusted(UNITS/SOCKET_UNIT)
        _systemctl("stop",SOCKET_UNIT)


def deactivate():
    _require_root()
    if not _present(TARGET):return
    with _exclusive():_deactivate_locked()


def retire(role):
    """Remove only the selected scope. Last scope disables attestation.

    Retain inert code, unit definitions and existing tickets: a previously
    materialized game unit may still reference them on its next boot.
    """
    _require_root()
    if role not in {"standalone","hybrid"}:raise ValueError("invalid installation role")
    if not _present(TARGET):return
    with _exclusive():
        path=TARGET/(role+".json")
        if not _present(path):return
        _trusted(path)
        other=TARGET/(("hybrid" if role=="standalone" else "standalone")+".json")
        if _present(other):
            _trusted(other)
        else:
            _deactivate_locked()
        _unlink(path)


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


def _sources():
    common=SOURCE.parent/"common"
    if not common.is_dir():common=SOURCE.parent.parent/"common"
    files={name:SOURCE/name for name in ("client.py","broker.py","validate.py")}
    for name in ("dayz_interval_prestart_publish.py","dayz_interval_reconcile_fence.py"):
        files[name]=SOURCE.parent/"runtime"/name
    for name in ("dayz_interval_prestart.py","dayz_messages.py"):
        files[name]=common/name
    return files


def stage(role="standalone",state="/var/lib/capivara-agent",config="/etc/capivara-agent/agent.json",user="capivara-agent"):
    _require_root()
    scope=_scope(role,state,config,user)
    # Resolve all fixed sources and require root-owned custody before writing.
    files=_sources()
    for source in (*files.values(),SOURCE/SOCKET_UNIT,SOURCE/SERVICE_UNIT):
        _trusted(source)
    for path in (TARGET,UNITS,TICKETS):_directory(path)
    with _exclusive():
        if _present(TARGET/"enabled"):
            raise RuntimeError("active integration must be updated via the approved upgrade flow")
        if _present(Path("/run/capivara-dayz-prestart.sock")):
            raise RuntimeError("socket integration must be inactive before staging")
        for name,source in files.items():
            _copy(source,TARGET/name)
        for name in (SOCKET_UNIT,SERVICE_UNIT):
            _copy(SOURCE/name,UNITS/name)
        _write(TARGET/(role+".json"),json.dumps(scope,sort_keys=True,separators=(",",":")).encode("utf-8"),0o600)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action",choices=("stage","activate","deactivate","retire"),default="stage")
    parser.add_argument("--role",choices=("standalone","hybrid"),default="standalone")
    parser.add_argument("--state-dir")
    parser.add_argument("--config-path")
    parser.add_argument("--control-user")
    args=parser.parse_args()
    if args.action!="stage":
        if any((args.state_dir,args.config_path,args.control_user)):parser.error("scope paths are only valid for staging")
        if args.action=="activate":activate()
        elif args.action=="deactivate":deactivate()
        else:retire(args.role)
        return
    if args.role=="hybrid" and not all((args.state_dir,args.config_path,args.control_user)):
        parser.error("Hybrid requires explicit state directory, config path and control identity")
    stage(args.role,args.state_dir or "/var/lib/capivara-agent",
          args.config_path or "/etc/capivara-agent/agent.json",args.control_user or "capivara-agent")


if __name__=="__main__":
    main()
