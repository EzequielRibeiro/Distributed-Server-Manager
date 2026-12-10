#!/usr/bin/env python3
"""Crash-consistent operation journal for mutating instance runtime work."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
import tempfile
from typing import Any, Iterator

import instance_runtime
from runtime_lock import instance_lock


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _root() -> Path:
    return Path(instance_runtime.STATE_DIR) / "instance-operations"


def _path(instance_id: str) -> Path:
    return _root() / f"{instance_runtime._token(instance_id, 'instance_id')}.json"


def _existing_owner(path: Path) -> tuple[int, int] | None:
    try:
        current = path.stat()
    except FileNotFoundError:
        return None
    return current.st_uid, current.st_gid


def _preserve_owner(temp: Path, owner: tuple[int, int] | None) -> None:
    if owner is None:
        return
    current = temp.stat()
    if (current.st_uid, current.st_gid) != owner:
        os.chown(temp, owner[0], owner[1])


def _atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = _existing_owner(path)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            stream.flush()
            _preserve_owner(temp, owner)
            os.fsync(stream.fileno())
        os.replace(temp, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def read_operation(instance_id: str) -> dict[str, Any] | None:
    try:
        value = json.loads(_path(instance_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def recover_interrupted_operations(config: dict[str, Any]) -> list[dict[str, Any]]:
    recovered: list[dict[str, Any]] = []
    root = _root()
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return recovered
    local_agent = str(config.get("agent_id") or "").strip()
    for path in paths:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(value, dict) or value.get("status") != "running":
            continue
        if str(value.get("agent_id") or local_agent) != local_agent:
            continue
        value["status"] = "interrupted"
        value["interrupted_at"] = _now()
        value["error"] = "Agent restarted before operation completion"
        _atomic(path, value)
        recovered.append(value)
    return recovered


def read_recovered_migration(instance_id: str) -> dict[str, Any] | None:
    """Read a durable recovered migration record, falling back to current journal."""
    current = read_operation(instance_id)
    if (isinstance(current, dict) and current.get("operation") == "minecraft_serverpack_migration"
            and current.get("status") == "recovered"):
        return current
    path = Path(instance_runtime.STATE_DIR) / "recovery-evidence" / (
        f"{instance_runtime._token(instance_id, 'instance_id')}.json")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("instance_id") != instance_id:
        return None
    return value if value.get("operation") == "minecraft_serverpack_migration" and value.get("status") == "recovered" else None


def _preserve_recovered_migration(instance_id: str, previous: dict[str, Any] | None) -> None:
    """Preserve proof before another operation overwrites the single-slot journal.

    Fail closed on persistence errors; do not allow a new operation to erase
    the only recovered-migration evidence.
    """
    if (not isinstance(previous, dict) or
            previous.get("operation") != "minecraft_serverpack_migration" or
            previous.get("status") != "recovered" or
            previous.get("instance_id") != instance_id):
        return
    path = Path(instance_runtime.STATE_DIR) / "recovery-evidence" / f"{instance_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        # Do not consult read_recovered_migration here: it prefers the current
        # journal and could hide a different archived recovery.
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("recovery evidence archive is unsafe")
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("recovery evidence archive is unreadable") from exc
        if (not isinstance(existing, dict) or existing != previous):
            raise RuntimeError("recovery evidence archive conflicts with the current journal")
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(previous, output, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


@contextmanager
def runtime_operation(config: dict[str, Any], instance_id: str, operation: str, *, lock_timeout_seconds: float = 5.0) -> Iterator[dict[str, Any]]:
    agent_id = str(config.get("agent_id") or "").strip()
    if not agent_id:
        raise ValueError("agent_id is required")
    instance_id = instance_runtime._token(instance_id, "instance_id")
    operation = str(operation or "").strip()
    started = time.monotonic()
    with instance_lock(instance_id, operation, timeout_seconds=lock_timeout_seconds):
        # Never overwrite evidence of a staged Server Pack transaction after a
        # crash. Only a dedicated, separately homologated recovery routine may
        # clear this barrier. Inspect journal under the exclusive instance lock.
        previous = read_operation(instance_id)
        if previous is None and _path(instance_id).exists():
            raise RuntimeError("instance operation journal is unreadable; manual recovery required")
        if (previous and previous.get("operation") == "minecraft_serverpack_migration"
                and previous.get("status") in {"running", "interrupted", "failed", "finalization_pending"}):
            raise RuntimeError("interrupted staged Minecraft migration requires manual recovery; instance operation blocked")
        journal = {
            "schema_version": 1,
            "kind": "CapivaraInstanceRuntimeOperation",
            "agent_id": agent_id,
            "instance_id": instance_id,
            "operation": operation,
            "status": "running",
            "started_at": _now(),
            "previous_interrupted": bool(previous and previous.get("status") in {"running", "interrupted"}),
        }
        _preserve_recovered_migration(instance_id, previous)
        _atomic(_path(instance_id), journal)
        try:
            yield journal
        except Exception as exc:
            journal["status"] = "failed"
            journal["error"] = str(exc)[:2000]
            journal["finished_at"] = _now()
            journal["duration_ms"] = int((time.monotonic() - started) * 1000)
            _atomic(_path(instance_id), journal)
            raise
        else:
            # A committed migration with pending archival is not ready for
            # another operation; retain this durable barrier.
            if journal.get("status") not in {"finalization_pending"}:
                journal["status"] = "completed"
            journal["finished_at"] = _now()
            journal["duration_ms"] = int((time.monotonic() - started) * 1000)
            _atomic(_path(instance_id), journal)


__all__ = ["read_recovered_migration", "read_operation", "recover_interrupted_operations", "runtime_operation"]
