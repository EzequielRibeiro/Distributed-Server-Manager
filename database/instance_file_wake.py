"""Bounded in-process wake hints for committed instance-file queue changes.

Notifications are not delivery claims. A timeout always returns to the durable
queue; another process may enqueue without reaching this registry.
"""
from contextlib import contextmanager
from threading import Event, Lock

_MAX_WAITERS = 64
_lock = Lock()
_waiters = {}


class FileWakeBusy(RuntimeError):
    pass


@contextmanager
def file_waiter(agent_id):
    event = Event()
    with _lock:
        if agent_id in _waiters or len(_waiters) >= _MAX_WAITERS:
            raise FileWakeBusy("file wake already pending or limit reached")
        _waiters[agent_id] = event
    try:
        yield event
    finally:
        with _lock:
            if _waiters.get(agent_id) is event:
                del _waiters[agent_id]


def notify_file_queue(agent_id):
    with _lock:
        event = _waiters.get(agent_id)
        if event is not None:
            event.set()
