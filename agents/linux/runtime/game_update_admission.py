"""Cooperative game-update admission; not a privileged authorization boundary.

Order: installation lock, sorted update gates, instance lock, backup lock.
The synchronous stopped-backup helper uses the ordinary instance lock and
verifies that the parent retains exclusive admission, without taking it again.
"""
from contextlib import ExitStack, contextmanager
import fcntl
import os
from pathlib import Path
import re
import stat
import threading
import time

_local = threading.local()


class UpdateAdmissionBusy(RuntimeError):
    pass


def _key(state, instance):
    instance = str(instance)
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,191}", instance) or instance in {".", ".."}:
        raise ValueError("invalid game update admission identity")
    return Path(state).absolute() / "instance-locks", instance + ".update-gate"


def _open(state, instance, *, existing_only=False):
    directory, name = _key(state, instance)
    if not existing_only:
        directory.parent.mkdir(parents=True, exist_ok=True)
        owner = directory.parent.lstat()
        if not stat.S_ISDIR(owner.st_mode):
            raise PermissionError("unsafe game update state root")
        if owner.st_uid == os.geteuid():
            directory.mkdir(mode=0o700, exist_ok=True)
        else:
            existing_only = True
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(parent)
        state_info = directory.parent.lstat()
        if (not stat.S_ISDIR(state_info.st_mode) or info.st_uid != state_info.st_uid
                or info.st_mode & 0o022):
            raise PermissionError("unsafe game update admission directory")
        if info.st_uid != os.geteuid():
            existing_only = True
        flags = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        fd = os.open(name, flags | (os.O_RDONLY if existing_only else os.O_RDWR | os.O_CREAT),
                     0o600, dir_fd=parent)
        try:
            before = os.fstat(fd)
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                    or before.st_uid != info.st_uid or before.st_dev != info.st_dev
                    or stat.S_IMODE(before.st_mode) != 0o600):
                raise PermissionError("unsafe game update admission inode")
            return parent, fd, name, before
        except BaseException:
            os.close(fd)
            raise
    except BaseException:
        os.close(parent)
        raise


def _verify(parent, fd, name, before):
    named = os.stat(name, dir_fd=parent, follow_symlinks=False)
    current = os.fstat(fd)
    if any((x.st_dev, x.st_ino, x.st_uid, x.st_nlink, stat.S_IMODE(x.st_mode))
           != (before.st_dev, before.st_ino, before.st_uid, 1, 0o600)
           for x in (named, current)):
        raise PermissionError("game update admission inode changed")


@contextmanager
def operation_gate(state, instance, *, exclusive=False, timeout=3.0):
    directory, name = _key(state, instance)
    key = (os.getpid(), str(directory), name)
    held = getattr(_local, "held", None)
    if held is None:
        held = _local.held = {}
    if key in held:
        if exclusive and not held[key]:
            raise UpdateAdmissionBusy("cannot upgrade a shared game update admission")
        yield
        return
    parent, fd, name, before = _open(state, instance)
    try:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise UpdateAdmissionBusy("game update admission busy: " + str(instance)) from exc
                time.sleep(0.05)
        _verify(parent, fd, name, before)
        held[key] = exclusive
        try:
            yield
        finally:
            held.pop(key, None)
    finally:
        os.close(fd)
        os.close(parent)


@contextmanager
def update_admission(state, instances, *, timeout=3.0):
    with ExitStack() as stack:
        for instance in sorted(set(instances)):
            stack.enter_context(operation_gate(state, instance, exclusive=True, timeout=timeout))
        yield


def require_delegated_update(state, instance):
    """Require a live exclusive gate, using the Agent's existing read-only inode."""
    parent, fd, name, before = _open(state, instance, existing_only=True)
    try:
        _verify(parent, fd, name, before)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        raise UpdateAdmissionBusy("delegated game update admission is not held")
    finally:
        os.close(fd)
        os.close(parent)
