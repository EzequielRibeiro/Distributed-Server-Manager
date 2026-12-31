"""Durable Agent-local ownership of the DayZ interval offline window.

The instance operation lock serializes all writers. Presence of the record,
including an unreadable/corrupt one, forbids automatic start. Only a completed
explicit non-interval lifecycle start may release it. Never expire by time:
the Controller must own the next prepared start after the native game exits.
"""
import json
import os
from pathlib import Path
import re
import tempfile


REASON = "dayz_interval_controller_owns_start"


def _path(state_dir, instance_id):
    if not isinstance(instance_id,str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}",instance_id):
        raise ValueError("invalid instance identity")
    return Path(state_dir)/"dayz-interval-start-fences"/(instance_id+".json")


def _sync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def hold(state_dir, record, command_id, policy, *, authorized=False):
    """Persist before XML modification or explicit interval start."""
    if str(record.get("game_id") or "").lower()!="dayz":
        raise ValueError("DayZ interval fence requires DayZ")
    path=_path(state_dir,record["instance_id"])
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    body={"kind":"CapivaraDayZIntervalStartFence","instance_id":record["instance_id"],
          "agent_id":record["agent_id"],"preparation_command_id":command_id,
          "interval_policy":policy,"authorized":bool(authorized)}
    fd,temp=tempfile.mkstemp(prefix=".fence-",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as stream:
            json.dump(body,stream,sort_keys=True);stream.flush();os.fsync(stream.fileno())
        os.replace(temp,path)
        _sync_dir(path.parent)
        _sync_dir(path.parent.parent)
    finally:
        try:os.unlink(temp)
        except FileNotFoundError:pass
    return body


def is_held(state_dir, record):
    if str(record.get("game_id") or "").lower()!="dayz":
        return False
    try:
        _path(state_dir,record["instance_id"]).lstat()
        return True
    except FileNotFoundError:return False
    except (OSError,ValueError,KeyError):return True



def revoke_prestart_authorization(state_dir, record):
    """An explicit non-interval start cannot reuse the old interval ticket.

    Keep the durable hold until that explicit start actually reaches running.
    A corrupt fence stays held and cannot produce evidence.
    """
    if str(record.get("game_id") or "").lower()!="dayz":
        return
    path=_path(state_dir,record["instance_id"])
    try:
        value=json.loads(path.read_text(encoding="utf-8"))
    except (OSError,ValueError):
        return
    if (isinstance(value,dict) and value.get("kind")=="CapivaraDayZIntervalStartFence"
        and value.get("instance_id")==record["instance_id"]
        and value.get("agent_id")==record["agent_id"] and value.get("authorized") is True):
        hold(state_dir,record,value.get("preparation_command_id"),value.get("interval_policy"),authorized=False)

def release_after_explicit_start(state_dir, record):
    if str(record.get("game_id") or "").lower()!="dayz":
        return
    path=_path(state_dir,record["instance_id"])
    try:path.unlink()
    except FileNotFoundError:return
    _sync_dir(path.parent)


def authorized_prestart_ticket(state_dir,record,history,*,boot_id,invocation_id,monotonic_us,created_at):
    """Prepare an attestation from an authorized fence, not a mere XML receipt.

    This function runs under the Agent identity in a trusted pre-start path;
    the privileged caller must provide real kernel/systemd execution identity.
    It does not launch the game, acquire privilege or install a systemd hook.
    """
    from dayz_interval_prestart import prestart_ticket
    value=json.loads(_path(state_dir,record["instance_id"]).read_text(encoding="utf-8"))
    if (not isinstance(value,dict) or value.get("kind")!="CapivaraDayZIntervalStartFence"
        or value.get("authorized") is not True
        or value.get("instance_id")!=record.get("instance_id")
        or value.get("agent_id")!=record.get("agent_id")
        or value.get("preparation_command_id")!=history.get("command_id")
        or value.get("interval_policy")!=(history.get("result") or {}).get("interval_policy")):
        raise ValueError("no matching authorized interval start fence")
    return prestart_ticket(record,history,boot_id=boot_id,invocation_id=invocation_id,
                           monotonic_us=monotonic_us,created_at=created_at)
