"""Administrative, dry-run-only policy storage; never edits instance files."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import stat
import uuid

from dayz_log_retention import DEFAULT_RETENTION, _policy
from dayz_log_diagnostics import preview_retention

_DIR = "capivara-dayz-log-policy"
_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_MAX = 131072


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def proposal_hash(proposal):
    return hashlib.sha256(_canonical(proposal)).hexdigest()


def _validate_proposal(proposal, instance_id):
    if not isinstance(proposal, dict) or set(proposal) != {
        "instance_id", "policy", "investigation_holds", "administrative_logs_protected"
    } or proposal["instance_id"] != instance_id or proposal["administrative_logs_protected"] is not True:
        raise ValueError("invalid dry-run policy proposal")
    policies = proposal["policy"]
    if not isinstance(policies, dict) or set(policies) != set(DEFAULT_RETENTION):
        raise ValueError("invalid retention policy families")
    overrides = {}
    for kind, values in policies.items():
        if not isinstance(values, dict) or set(values) != {"days", "count"}:
            raise ValueError("invalid retention policy fields")
        overrides[kind] = (values["days"], values["count"])
    _policy(overrides)
    if overrides["adm"][1] is not None:
        raise ValueError("ADM count ceiling is prohibited")
    holds = proposal["investigation_holds"]
    if not isinstance(holds, list) or len(holds) > 256 or any(
        not isinstance(name, str) or not name or name in {".", ".."} or "/" in name or "\\" in name
        or len(name.encode("utf-8")) > 255 or any(ord(c) < 32 or ord(c) == 127 for c in name)
        for name in holds
    ) or holds != sorted(set(holds)):
        raise ValueError("invalid investigation holds")
    return proposal


def _check_directory(fd, owner, private):
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or (
        stat.S_IMODE(info.st_mode) != 0o700 if private else bool(info.st_mode & 0o022)
    ):
        raise PermissionError("unsafe retention policy directory")


@contextmanager
def _store_dir(create):
    # Fixed root-owned namespace, outside Agent- and customer-writable trees.
    if os.geteuid() != 0:
        raise PermissionError("retention policy storage requires root")
    parent = os.open("/etc", _FLAGS)
    try:
        _check_directory(parent, 0, False)
        if create:
            try:
                os.mkdir(_DIR, 0o700, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError:
                pass
        try:
            fd = os.open(_DIR, _FLAGS, dir_fd=parent)
        except FileNotFoundError:
            yield None
            return
        try:
            _check_directory(fd, 0, True)
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _filename(agent_id, instance_id):
    if any(not isinstance(x, str) or not x or len(x) > 191 for x in (agent_id, instance_id)):
        raise ValueError("invalid policy identity")
    return proposal_hash([agent_id, instance_id]) + ".json"


def _read_at(fd, agent_id, instance_id, owner):
    if fd is None:
        return None
    try:
        file_fd = os.open(_filename(agent_id, instance_id),
                          os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(file_fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > _MAX:
            raise PermissionError("unsafe retention policy file")
        data = stream.read(_MAX + 1)
        after = os.fstat(stream.fileno())
        if len(data) > _MAX or (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("retention policy changed during read")
    record = json.loads(data)
    if not isinstance(record, dict) or set(record) != {"schema_version", "agent_id", "mode", "proposal", "proposal_sha256", "execution_authorized"} or type(record["schema_version"]) is not int or record["schema_version"] != 1 or record["agent_id"] != agent_id or record["mode"] != "dry_run" or record["execution_authorized"] is not False:
        raise ValueError("invalid stored retention policy")
    _validate_proposal(record["proposal"], instance_id)
    if record["proposal_sha256"] != proposal_hash(record["proposal"]):
        raise ValueError("retention policy digest mismatch")
    return record


def _save_at(fd, agent_id, instance_id, proposal, expected, confirmed_hash, owner):
    _check_directory(fd, owner, True)
    _validate_proposal(proposal, instance_id)
    digest = proposal_hash(proposal)
    if confirmed_hash != digest:
        raise ValueError("confirmation must match preview proposal SHA-256")
    name = _filename(agent_id, instance_id)
    # Cooperating writers serialize on the private directory inode.
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        current = _read_at(fd, agent_id, instance_id, owner)
        revision = current["proposal_sha256"] if current else "absent"
        if expected != revision:
            raise ValueError("retention policy revision changed")
        if current and not set(current["proposal"]["investigation_holds"]).issubset(proposal["investigation_holds"]):
            raise ValueError("existing investigation holds cannot be removed")
        record = {"schema_version": 1, "agent_id": agent_id, "mode": "dry_run",
                  "proposal": proposal, "proposal_sha256": digest, "execution_authorized": False}
        if current == record:
            return record
        data = _canonical(record)
        if len(data) > _MAX:
            raise ValueError("retention policy exceeds size limit")
        temporary = ".policy-" + uuid.uuid4().hex
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        temp_fd = os.open(temporary, flags, 0o600, dir_fd=fd)
        try:
            with os.fdopen(temp_fd, "wb") as stream:
                info = os.fstat(stream.fileno())
                if info.st_uid != owner or stat.S_IMODE(info.st_mode) != 0o600:
                    raise PermissionError("unsafe new policy mode or owner")
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass
        return record
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


def load_policy(agent_id, instance_id):
    _filename(agent_id, instance_id)
    with _store_dir(False) as fd:
        return _read_at(fd, agent_id, instance_id, 0)


def save_policy(agent_id, instance_id, proposal, expected, confirmed_hash):
    _filename(agent_id, instance_id)
    _validate_proposal(proposal, instance_id)
    if confirmed_hash != proposal_hash(proposal):
        raise ValueError("confirmation must match preview proposal SHA-256")
    with _store_dir(True) as fd:
        return _save_at(fd, agent_id, instance_id, proposal, expected, confirmed_hash, 0)


def _read_audit_at(fd, agent_id, instance_id, owner):
    if fd is None:
        return None
    _check_directory(fd, owner, True)
    name = _filename(agent_id, instance_id).removesuffix(".json") + ".audit.json"
    previous = None
    try:
        audit_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    except FileNotFoundError:
        pass
    else:
        with os.fdopen(audit_fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
                    or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_size > _MAX):
                raise PermissionError("unsafe retention audit file")
            data = stream.read(_MAX + 1)
            after = os.fstat(stream.fileno())
            if len(data) > _MAX or (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise ValueError("retention audit changed during read")
        previous = json.loads(data)
        if (not isinstance(previous, dict) or set(previous) != {"receipt", "receipt_sha256"}
                or previous["receipt_sha256"] != proposal_hash(previous["receipt"])):
            raise ValueError("invalid retention audit digest")
        receipt = previous["receipt"]
        if (not isinstance(receipt, dict) or receipt.get("agent_id") != agent_id
                or receipt.get("instance_id") != instance_id
                or receipt.get("mode") != "dry_run" or receipt.get("execution_authorized") is not False
                or receipt.get("closure_proven") is not False
                or not isinstance(receipt.get("day_utc"), str)):
            raise ValueError("invalid retention audit identity")
    return previous


def load_audit(agent_id, instance_id):
    _filename(agent_id, instance_id)
    with _store_dir(False) as fd:
        return _read_audit_at(fd, agent_id, instance_id, 0)


def _audit_at(fd, agent_id, instance_id, instance_root, now_ns, owner):
    """Publish the latest daily dry-run for a stored revision; no game mutations."""
    from datetime import datetime, timezone

    _check_directory(fd, owner, True)
    if type(now_ns) is not int or now_ns <= 0:
        raise ValueError("invalid audit timestamp")
    day = datetime.fromtimestamp(now_ns // 1000000000, timezone.utc).date().isoformat()
    name = _filename(agent_id, instance_id).removesuffix(".json") + ".audit.json"
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        stored = _read_at(fd, agent_id, instance_id, owner)
        if stored is None:
            return {"status": "not_configured", "instance_id": instance_id,
                    "execution_authorized": False, "policy_persisted": False}
        revision = stored["proposal_sha256"]
        previous = _read_audit_at(fd, agent_id, instance_id, owner)
        if previous is not None:
            receipt = previous["receipt"]
            if receipt["day_utc"] > day:
                raise ValueError("audit clock moved backwards")
            if receipt["day_utc"] == day and receipt.get("proposal_sha256") == revision:
                return {**previous, "status": "already_recorded"}
        proposal = stored["proposal"]
        overrides = {kind: (values["days"], values["count"])
                     for kind, values in proposal["policy"].items()}
        preview = preview_retention(instance_root, now_ns=now_ns, overrides=overrides,
                                    investigation_holds=proposal["investigation_holds"])
        if (preview["execution_authorized"] is not False
                or preview["candidate_count"] != 0 or preview["candidate_bytes"] != 0):
            raise ValueError("dry-run cannot authorize candidates without closure evidence")
        receipt = {"schema_version": 1, "agent_id": agent_id, "instance_id": instance_id,
                   "day_utc": day, "proposal_sha256": revision, "mode": "dry_run",
                   "closure_proven": False, "execution_authorized": False,
                   "retention": preview}
        record = {"receipt": receipt, "receipt_sha256": proposal_hash(receipt)}
        data = _canonical(record)
        if len(data) > _MAX:
            raise ValueError("retention audit exceeds size limit")
        temporary = ".audit-" + uuid.uuid4().hex
        temp_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=fd)
        try:
            with os.fdopen(temp_fd, "wb") as stream:
                info = os.fstat(stream.fileno())
                if info.st_uid != owner or stat.S_IMODE(info.st_mode) != 0o600:
                    raise PermissionError("unsafe new audit mode or owner")
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass
        return {**record, "status": "recorded"}
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


def audit_policy(agent_id, instance_id, instance_root, now_ns):
    _filename(agent_id, instance_id)
    with _store_dir(False) as fd:
        if fd is None:
            return {"status": "not_configured", "instance_id": instance_id,
                    "execution_authorized": False, "policy_persisted": False}
        return _audit_at(fd, agent_id, instance_id, instance_root, now_ns, 0)
