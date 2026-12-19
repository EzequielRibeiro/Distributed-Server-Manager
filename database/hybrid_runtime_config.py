"""Publish the embedded Agent's service-owned configuration."""
from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any


def ensure_hybrid_runtime_config(root: Path, agent_id: str) -> tuple[Path, dict[str, Any]]:
    state = root / "runtime" / "hybrid-agent-state"
    storage = root / "runtime" / "hybrid-instance-storage"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    storage.mkdir(parents=True, exist_ok=True)
    path = state / "agent.json"
    config = {
        "agent_id": str(agent_id),
        "instance_storage_root": str(storage),
        "heartbeat_interval_seconds": 30,
        "degraded_after_seconds": 60,
        "offline_after_seconds": 120,
    }

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        pass
    else:
        with os.fdopen(fd, encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError("unsafe Hybrid runtime configuration")
            if (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid()):
                raise PermissionError("Hybrid runtime configuration has unexpected ownership")
            previous = json.load(stream)
        if not isinstance(previous, dict):
            raise ValueError("Hybrid runtime configuration must be a JSON object")
        if previous.get("agent_id") == agent_id:
            config.update(previous)
        if config == previous and stat.S_IMODE(info.st_mode) == 0o600:
            return path, config

    directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd, name = tempfile.mkstemp(prefix=".agent.json.", dir=state)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(config, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary = Path(name).name
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            Path(name).unlink(missing_ok=True)
    finally:
        os.close(directory)
    return path, config
