#!/usr/bin/env python3
"""Constrained root helper for backing up protected external instance trees.

The unprivileged Agent remains the only Controller endpoint.  The helper
accepts one fixed action and one validated local instance, never arbitrary
systemd units, source directories, output paths or shell commands.
"""
from __future__ import annotations

import json
import fcntl
import subprocess
import uuid
from contextlib import contextmanager
import os
import pwd
import grp
import stat
import sys
from pathlib import Path
from typing import Any

INSTALL_ROOT = Path(os.environ.get("CAPIVARA_AGENT_ROOT", "/opt/capivara-agent"))
RUNTIME = INSTALL_ROOT / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))
if str(INSTALL_ROOT / "privileged") not in sys.path:
    sys.path.insert(0, str(INSTALL_ROOT / "privileged"))

import backup_client
from hybrid_private_storage import (
    STORAGE_OBSERVATION_SECONDS, read_service_json, service_directory, service_identity, validate_source,
)
from game_update_admission import operation_gate
from game_update_admission import require_delegated_update
from game_uptime_privileged_admission import (
    fence_privileged_helper_run, require_privileged_mutation_admission,
)
from restore_instance_backup import (
    _token, _write_result, _validate_external_target,
)

STATE = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent"))
CONFIG_PATH = Path(os.environ.get("CAPIVARA_AGENT_CONFIG", "/etc/capivara-agent/agent.json"))
REQUEST_ROOT = STATE / "privileged-backup-create"
EXPECTED_BACKUPS = STATE / "backups"



def _stopped_snapshot(instance_id: str) -> dict[str, str]:
    # Do not trust cached observed_state, which also maps deactivating to
    # stopped. Never call lifecycle from the privileged backup helper.
    from adapters.systemd import unit_for_instance
    unit = unit_for_instance({"instance_id": instance_id})
    names = ("LoadState", "ActiveState", "SubState", "MainPID", "ControlPID",
             "Job", "InvocationID", "InactiveEnterTimestampMonotonic",
             "InactiveExitTimestampMonotonic")
    result = subprocess.run(
        ["systemctl", "show", unit, "--all", "--no-pager",
         *["--property=" + name for name in names]],
        capture_output=True, text=True, check=True, timeout=10,
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if (not all(name in fields for name in names)
            or fields["LoadState"] != "loaded"
            or fields["ActiveState"] != "inactive" or fields["SubState"] != "dead"
            or fields["MainPID"] != "0" or fields["ControlPID"] != "0"
            or fields["Job"] not in {"", "0"}):
        raise RuntimeError("game-update backup requires an actually stopped systemd instance")
    return {name: fields[name] for name in names}


@contextmanager
def _stopped_guard(config, instance_id, agent, group, source_root, witness, *, hybrid_identity=None):
    """Pin the existing runtime lock without privileged metadata writes.

    The Agent provisions this inode before dispatch. The helper independently
    acquires it, blocking cooperative runtime operations and reconciliation.
    A separate administrator bypassing DSM locks is not covered by this fence.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    if STATE.resolve() != STATE:
        raise PermissionError("unsafe game-update backup state directory")
    state_fd = os.open(STATE, flags)
    directory_fd = fd = None
    try:
        directory_fd = os.open("instance-locks", flags, dir_fd=state_fd)
        directory = os.fstat(directory_fd)
        if (directory.st_uid != agent.pw_uid or directory.st_gid != group.gr_gid
                or directory.st_mode & 0o022):
            raise PermissionError("unsafe game-update instance lock directory")
        name = instance_id + ".lock"
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=directory_fd)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != agent.pw_uid or info.st_gid != group.gr_gid
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_dev != directory.st_dev):
            raise PermissionError("unsafe game-update instance lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require_delegated_update(STATE, instance_id, witness)
        source = source_root.stat()
        baseline = _stopped_snapshot(instance_id)

        def check():
            require_delegated_update(STATE, instance_id, witness)
            current_dir = os.stat(STATE / "instance-locks", follow_symlinks=False)
            current_lock = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            current_source = source_root.lstat()
            if hybrid_identity is None:
                record, root = backup_client._owned(config, instance_id)
            else:
                record = read_service_json(STATE / "instances" / f"{instance_id}.json", hybrid_identity)
                root = validate_source(config, record, instance_id)
            if ((current_dir.st_dev, current_dir.st_ino) != (directory.st_dev, directory.st_ino)
                    or (current_lock.st_dev, current_lock.st_ino) != (info.st_dev, info.st_ino)
                    or current_lock.st_nlink != 1
                    or not stat.S_ISDIR(current_source.st_mode)
                    or (current_source.st_dev, current_source.st_ino) != (source.st_dev, source.st_ino)
                    or root != source_root
                    or record.get("adapter") != "systemd"
                    or record.get("desired_state") != "stopped"
                    or _stopped_snapshot(instance_id) != baseline):
                raise RuntimeError("game-update backup stopped-state or source identity changed")

        check()
        yield check
    finally:
        if fd is not None:
            os.close(fd)
        if directory_fd is not None:
            os.close(directory_fd)
        os.close(state_fd)


@fence_privileged_helper_run
def run(command_id: str) -> dict[str, Any]:
    if os.geteuid() != 0:
        raise RuntimeError("privileged backup creator must run as root")
    require_privileged_mutation_admission()
    hybrid = os.environ.get("CAPIVARA_AGENT_MODE") == "hybrid"
    identity = service_identity(STATE, CONFIG_PATH) if hybrid else None
    command_id = _token(command_id, "command_id")
    request_path = REQUEST_ROOT / f"{command_id}.request.json"
    result_path = REQUEST_ROOT / f"{command_id}.result.json"
    if request_path.is_symlink() or REQUEST_ROOT.is_symlink():
        raise PermissionError("unsafe privileged backup request")
    request = (read_service_json(request_path, identity) if hybrid
               else json.loads(request_path.read_text(encoding="utf-8")))
    if not isinstance(request, dict) or request.get("kind") != "CapivaraPrivilegedBackupCreateRequest":
        raise ValueError("invalid privileged backup create request")
    action = request.get("action")
    update = request.get("purpose") == "game-update"
    if hybrid and request.get("schema_version") != 1:
        raise ValueError("invalid Hybrid backup request")
    allowed = {"preflight", "create"} if update else {"create", "storage_usage"} if hybrid else {"create"}
    if (request.get("command_id") != command_id
            or action not in allowed
            or (not update and request.get("purpose") is not None)):
        raise ValueError("privileged backup create command mismatch")

    config = (read_service_json(CONFIG_PATH, identity) if hybrid
              else json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    if not isinstance(config, dict):
        raise RuntimeError("invalid local Agent config")
    agent_id = _token(config.get("agent_id"), "agent_id")
    if str(request.get("agent_id") or "") != agent_id:
        raise PermissionError("privileged backup create belongs to another Agent")
    instance_id = _token(request.get("instance_id"), "instance_id")
    if action == "storage_usage":
        if set(request) != {"schema_version", "kind", "action", "command_id", "agent_id", "instance_id"}:
            raise ValueError("invalid storage measurement request")
        record = read_service_json(STATE / "instances" / f"{instance_id}.json", identity)
        root = validate_source(config, record, instance_id)
        from backup_storage_accounting import measure_instance_storage
        import time
        storage = measure_instance_storage(root, deadline=time.monotonic() + STORAGE_OBSERVATION_SECONDS)
        with service_directory(REQUEST_ROOT, identity) as parent:
            result = {"status": "completed", "action": action, "command_id": command_id,
                      "instance_id": instance_id, "agent_id": agent_id,
                      "operation": {"used_bytes": sum(storage.values()), "storage": storage}}
            _write_hybrid_result(parent, result_path.name, result, identity)
            return result
    if not hybrid:
        _validate_external_target(config, instance_id)
        record, root = backup_client._owned(config, instance_id)
        expected = Path("/var/lib/capivara-instances") / instance_id
        if root != expected or root.is_symlink():
            raise PermissionError("unsafe backup source boundary")
        owner = pwd.getpwnam("capivara-instance")
        group = grp.getgrnam("capivara-agent")
        st = root.stat()
        if (st.st_uid != owner.pw_uid or st.st_gid != group.gr_gid
                or stat.S_IMODE(st.st_mode) not in (0o700, 0o710)):
            raise PermissionError("protected instance ownership or root permissions differ")
    if backup_client.BACKUP_ROOT != EXPECTED_BACKUPS.resolve():
        raise PermissionError("noncanonical backup destination")
    if EXPECTED_BACKUPS.is_symlink() or (hybrid and backup_client.BACKUP_ROOT != EXPECTED_BACKUPS):
        raise PermissionError("backup root is a symlink")

    policy = request.get("policy")
    if (not isinstance(policy, dict)
            or str(policy.get("consistency") or "live") != ("stopped" if update else "live")):
        raise ValueError("privileged backup consistency does not match its purpose")
    if update and (policy.get("mode") != "full" or policy.get("include_paths") or policy.get("exclude_paths")):
        raise ValueError("game-update backup requires a full instance selection")
    for key in ("include_paths", "exclude_paths"):
        values = policy.get(key) or []
        if not isinstance(values, list) or len(values) > 256 or any(
            not isinstance(v, str) or len(v) > 1024 for v in values
        ):
            raise ValueError("invalid privileged backup path selection")

    if hybrid:
        if backup_client.STATE_ROOT != STATE:
            raise PermissionError("Hybrid backup state mismatch")
        from contextlib import nullcontext

        record = read_service_json(STATE / "instances" / f"{instance_id}.json", identity)
        root = validate_source(config, record, instance_id)
        witness = request.get("admission_token")
        stopped = update and action == "create"
        guard = (_stopped_guard(config, instance_id, pwd.getpwuid(identity[0]),
                                grp.getgrgid(identity[1]), root, witness, hybrid_identity=identity)
                 if stopped else nullcontext())
        gate = nullcontext() if update else operation_gate(STATE, instance_id)
        with gate, guard as stopped_check, service_directory(REQUEST_ROOT, identity) as parent:
            if update:
                require_delegated_update(STATE, instance_id, witness)
            operation = backup_client.create_hybrid_live_archive(
                record, root, policy, identity, preflight=action == "preflight",
                stopped_check=stopped_check,
            )
            result = {"status": "completed", "action": action, "command_id": command_id,
                      "instance_id": instance_id, "agent_id": agent_id, "operation": operation}
            if update:
                require_delegated_update(STATE, instance_id, witness)
                result.update(purpose="game-update", policy=policy, admission_token=witness)
            if stopped:
                stopped_check()
            _write_hybrid_result(parent, result_path.name, result, identity)
            return result

    agent = pwd.getpwnam("capivara-agent")
    identity = (agent.pw_uid, group.gr_gid)
    command = {"command_id": command_id, "instance_id": instance_id,
               "action": "create", "policy": policy}
    if update and action == "preflight":
        with backup_client.backup_create_lock(STATE, instance_id, existing_identity=identity):
            backup_client.preflight_create_storage(config, instance_id)
        result = {"status": "completed", "action": action, "command_id": command_id,
                  "instance_id": instance_id, "agent_id": agent_id,
                  "purpose": "game-update", "policy": policy,
                  "operation": {"preflight": True}}
        _write_result(result_path, result)
        return result
    if update:
        witness = request.get("admission_token")
        with _stopped_guard(config, instance_id, agent, group, root, witness) as stopped_check:
            operation = backup_client._create(config, command,
                privileged_lock_identity=identity, stopped_check=stopped_check)
    else:
        operation = backup_client._create(config, command, privileged_lock_identity=identity)
    archive = Path(str(operation.get("artifact_path") or ""))
    expected_parent = EXPECTED_BACKUPS / instance_id
    if (archive.is_symlink() or not archive.is_file()
            or archive.parent != expected_parent or not archive.name.endswith((".tar", ".tar.gz"))):
        raise PermissionError("unexpected privileged backup artifact")
    # The helper reads the protected tree but must return the archive to the
    # unprivileged Agent's custody for verification, inventory and download.
    os.chown(archive, agent.pw_uid, agent.pw_gid, follow_symlinks=False)
    os.chmod(archive, 0o600)

    result = {
        "status": "completed",
        "action": "create",
        "command_id": command_id,
        "instance_id": instance_id,
        "agent_id": agent_id,
        "operation": operation,
    }
    if update:
        require_delegated_update(STATE, instance_id, witness)
        result.update(purpose="game-update", policy=policy, admission_token=witness)
    _write_result(result_path, result)
    return result



def _write_hybrid_result(parent, name, payload, identity):
    temp = f".backup-result-{uuid.uuid4().hex}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(temp, flags, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fchown(stream.fileno(), *identity)
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(temp, dir_fd=parent)
        except FileNotFoundError:
            pass

def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: create_instance_backup.py COMMAND_ID", file=sys.stderr)
        return 2
    try:
        command_id = _token(args[0], "command_id")
    except Exception as exc:
        print(f"privileged backup create: {exc}", file=sys.stderr)
        return 1
    try:
        result = run(command_id)
        print(json.dumps(result, sort_keys=True), flush=True)
        return 0
    except Exception as exc:
        if os.environ.get("CAPIVARA_AGENT_MODE") != "hybrid":
            _write_result(REQUEST_ROOT / f"{command_id}.result.json", {
                "status": "failed", "command_id": command_id,
                "error": str(exc)[:2000],
            })
        print(f"privileged backup create failed: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
