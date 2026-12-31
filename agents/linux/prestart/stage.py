"""Explicit operator staging from a root-owned, verified release source.

Does not call systemctl, reload units, restart games, or enable the hook.
A separate activation decision creates the root-owned 'enabled' marker.
"""
import os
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


def _copy(source,target):
    _trusted(source)
    _trusted(target.parent,directory=True)
    if target.exists() or target.is_symlink():_trusted(target)
    fd,name=tempfile.mkstemp(prefix=".staging-",dir=target.parent)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(source.read_bytes());stream.flush()
            os.fchmod(stream.fileno(),0o644);os.fsync(stream.fileno())
        os.replace(name,target)
        dfd=os.open(target.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(dfd)
        finally:os.close(dfd)
    finally:
        try:os.unlink(name)
        except FileNotFoundError:pass


def stage():
    if os.geteuid()!=0:raise PermissionError("operator staging requires root")
    _trusted(SOURCE/"stage.py")
    for path in (TARGET,UNITS,TICKETS):_directory(path)
    if (TARGET/"enabled").exists() or (TARGET/"enabled").is_symlink():
        raise RuntimeError("active integration must be updated via the approved upgrade flow")
    for name in ("client.py","broker.py","validate.py"):
        _copy(SOURCE/name,TARGET/name)
    name="dayz_interval_prestart_publish.py"
    _copy(SOURCE.parent/"runtime"/name,TARGET/name)
    for name in ("capivara-dayz-prestart.socket","capivara-dayz-prestart@.service"):
        _copy(SOURCE/name,UNITS/name)


if __name__=="__main__":
    stage()
