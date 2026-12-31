"""Read-only detection of explicitly staged root-owned pre-start integration."""
from pathlib import Path
import stat

ROOT=Path("/usr/lib/capivara-agent/dayz-prestart")
SYSTEMD=Path("/etc/systemd/system")
TICKETS=Path("/var/lib/capivara-dayz-prestart")
SOCKET_UNIT="capivara-dayz-prestart.socket"


def _trusted(path, *, directory=False):
    try:
        info=path.lstat()
        if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
            return False
        for entry in (path,*path.parents):
            info=entry.lstat()
            if info.st_uid!=0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
                return False
        return True
    except OSError:return False


def installed_client():
    """Only a root-staged activation marker enables the optional game hook."""
    for name in ("enabled","client.py","broker.py","validate.py","dayz_interval_prestart_publish.py",
                 "dayz_interval_reconcile_fence.py","dayz_interval_prestart.py","dayz_messages.py"):
        if not _trusted(ROOT/name):return None
    lock=ROOT/".lifecycle.lock"
    if not _trusted(lock):return None
    try:
        info=lock.lstat()
        if stat.S_IMODE(info.st_mode)!=0o600 or info.st_nlink!=1 or info.st_size!=0:return None
    except OSError:return None
    if not any(_trusted(ROOT/name) for name in ("standalone.json","hybrid.json")):return None
    for name in (SOCKET_UNIT,"capivara-dayz-prestart@.service"):
        if not _trusted(SYSTEMD/name):return None
    if not _trusted(TICKETS,directory=True):return None
    return ROOT/"client.py"
