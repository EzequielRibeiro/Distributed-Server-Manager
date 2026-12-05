"""Canonical Hybrid private storage boundary for typed read operations."""

import json
import os
import re
import stat
import time
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path
import grp
import pwd

from permission_policy import _open_directory, installed_permission_identity
from storage_pools import resolve_storage_pool


@contextmanager
def service_directory(path, identity):
    with _open_directory(path) as fd:
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid) != identity or info.st_mode & 0o022:
            raise PermissionError("unsafe Hybrid service directory")
        yield fd


def private_root(instance_id):
    if (not isinstance(instance_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,190}", instance_id)):
        raise ValueError("invalid Hybrid private instance identifier")
    return Path(os.environ.get("CAPIVARA_DSM_ROOT", "/opt/dsm")) / "runtime/hybrid-instance-storage" / instance_id


def canonical_record(record, instance_id):
    root = private_root(instance_id)
    files = Path(str(record.get("files_root") or ""))
    return (record.get("instance_id") == instance_id
            and record.get("adapter") == "systemd"
            and record.get("instance_state_root") == str(root)
            and files.is_relative_to(root) and ".." not in files.parts)


def read_service_json(path, identity):
    """Open only regular, private JSON in the installed service's directories."""
    uid, gid = identity
    with _open_directory(path.parent) as parent:
        directory = os.fstat(parent)
        # The state root uses the capivara-agent traversal group.
        if directory.st_uid != uid or directory.st_mode & 0o022:
            raise PermissionError("unsafe Hybrid state directory")
        pin = os.open(path.name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
        try:
            info = os.fstat(pin)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (info.st_uid, info.st_gid) != (uid, gid)
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise PermissionError("unsafe Hybrid state file")
            with open(f"/proc/self/fd/{pin}", "rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
        finally:
            os.close(pin)
    if len(raw) > 1024 * 1024:
        raise ValueError("Hybrid state file is too large")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid Hybrid state file")
    return value


def service_identity(state, config_path):
    identity = installed_permission_identity(state, "hybrid-linux")
    account = pwd.getpwnam(os.environ["CAPIVARA_AGENT_RESULT_USER"])
    if account.pw_uid != identity[0] or config_path != state / "agent.json":
        raise PermissionError("Hybrid privileged service identity mismatch")
    return identity


def validate_source(config, record, instance_id):
    root = private_root(instance_id)
    if (not config.get("agent_id") or record.get("agent_id") != config["agent_id"]
            or not canonical_record(record, instance_id)
            or resolve_storage_pool(config, record.get("storage_pool_id"))["root_path"] != str(root.parent)):
        raise PermissionError("instance is outside the canonical Hybrid private storage boundary")
    owner = pwd.getpwnam("capivara-instance")
    group = grp.getgrnam("capivara-agent")
    with _open_directory(root.parent) as parent:
        info = os.fstat(parent)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("unsafe Hybrid private storage parent")
        info = os.stat(root.name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o710
                or (info.st_uid, info.st_gid) != (owner.pw_uid, group.gr_gid)):
            raise PermissionError("unsafe Hybrid private instance root")
    return root


def targets_private_storage(record, selected_root, instance_id):
    boundary = private_root(instance_id).parent
    roots = [selected_root]
    for key in ("instance_state_root", "files_root", "configuration_root",
                "working_directory", "path"):
        if record.get(key):
            roots.append(Path(os.path.normpath(record[key])))
    return any(path.is_relative_to(boundary) or path.resolve().is_relative_to(boundary)
               for path in roots)


def measure_private_storage(root, *, max_entries=200000, timeout=2.0):
    """Bounded descriptor-based logical bytes, never follow links or mounts."""
    deadline = time.monotonic() + timeout
    total = entries = 0
    seen = set()
    with _open_directory(root) as fd:
        origin = os.fstat(fd)
        def failed(error):
            raise error
        for _, dirs, files, parent in os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=failed):
            entries += len(dirs) + len(files)
            if entries > max_entries or time.monotonic() >= deadline:
                raise OSError("private storage measurement incomplete")
            if os.fstat(parent).st_dev != origin.st_dev:
                raise OSError("unexpected filesystem in private storage")
            for name in files:
                if time.monotonic() >= deadline:
                    raise OSError("private storage measurement expired")
                item = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISLNK(item.st_mode):
                    continue
                if not stat.S_ISREG(item.st_mode) or item.st_dev != origin.st_dev:
                    raise OSError("unsupported private storage entry")
                key = (item.st_dev, item.st_ino)
                if key not in seen:
                    seen.add(key)
                    total += item.st_size
    return total


def request_storage_usage(config, record, state):
    """Use the existing fenced one-shot helper; unknown on any failed receipt."""
    instance_id = str(record.get("instance_id") or "")
    agent_id = str(config.get("agent_id") or "")
    try:
        valid = canonical_record(record, instance_id)
    except (ValueError, TypeError):
        return None
    if not agent_id or record.get("agent_id") != agent_id or not valid:
        return None
    template = os.environ.get("CAPIVARA_BACKUP_CREATE_UNIT_TEMPLATE", "")
    if template != "dsm-hybrid-agent-backup-create@{command_id}.service":
        return None
    command_id = "storage-" + uuid.uuid4().hex
    folder = Path(state) / "privileged-backup-create"
    request = folder / (command_id + ".request.json")
    result = folder / (command_id + ".result.json")
    payload = {"schema_version": 1, "kind": "CapivaraPrivilegedBackupCreateRequest",
               "action": "storage_usage", "instance_id": instance_id,
               "agent_id": agent_id, "command_id": command_id}
    try:
        with _open_directory(folder) as parent:
            fd = os.open(request.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream)
        finished = subprocess.run(["systemctl", "start", template.format(command_id=command_id),
                                   "--no-pager"], capture_output=True, check=False, timeout=8)
        if finished.returncode:
            return None
        receipt = read_service_json(result, (os.geteuid(), os.getegid()))
        if any(receipt.get(key) != payload[key] for key in ("command_id", "instance_id", "agent_id", "action")):
            return None
        used = receipt.get("operation", {}).get("used_bytes")
        return used if receipt.get("status") == "completed" and type(used) is int and used >= 0 else None
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return None
    finally:
        for path in (request, result):
            try:
                path.unlink()
            except OSError:
                pass
