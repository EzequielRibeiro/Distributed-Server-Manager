#!/usr/bin/env python3
"""Root-only dry-run policy helper. Never accesses game paths or lifecycle."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys

BUNDLE = Path("/usr/local/libexec/capivara-dayz-log-policy")
MAX_REQUEST = 131072
MODULES = ("dayz_log_retention", "dayz_log_diagnostics", "dayz_log_policy_store",
           "game_uptime_privileged_flock", "game_uptime_maintenance_hold")


def identity(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}", value) or value in {".", ".."}:
        raise ValueError("invalid administrative identity")
    return value


def digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("invalid policy digest")
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def parse_request(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_REQUEST:
        raise ValueError("request exceeds size limit")
    def reject_constant(_):
        raise ValueError("invalid JSON constant")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                      parse_constant=reject_constant)


def execute(agent_id, instance_id, request, *, store, admission, observe):
    """Trusted caller pins identities; injected dependencies are for fixtures."""
    identity(agent_id)
    identity(instance_id)
    if not isinstance(request, dict) or type(request.get("schema_version")) is not int or request["schema_version"] != 1:
        raise ValueError("invalid helper schema")
    if request.get("agent_id") != agent_id or request.get("instance_id") != instance_id:
        raise PermissionError("helper identity mismatch")
    request_id = identity(request.get("request_id"))
    action = request.get("action")
    base = {"schema_version", "agent_id", "instance_id", "request_id", "action"}
    allowed = {"show": base, "audit-show": base,
               "save": base | {"proposal", "proposal_sha256", "expected", "confirm"}}
    if not isinstance(action, str) or action not in allowed or set(request) != allowed[action]:
        raise ValueError("unsupported helper action or fields")
    result = {"schema_version": 1, "agent_id": agent_id, "instance_id": instance_id,
              "request_id": request_id, "action": action, "mode": "dry_run",
              "execution_authorized": False}
    if action == "show":
        current = store.load_policy(agent_id, instance_id)
        return {**result, "policy": current,
                "proposal_sha256": current["proposal_sha256"] if current else "absent",
                "policy_persisted": current is not None}
    if action == "audit-show":
        current = store.load_policy(agent_id, instance_id)
        audit = store.load_audit(agent_id, instance_id)
        return {**result, "audit": audit, "policy_persisted": current is not None,
                "observed_proposal_sha256": current["proposal_sha256"] if current else "absent",
                "audit_matches_observed_policy": bool(current and audit and
                    audit["receipt"]["proposal_sha256"] == current["proposal_sha256"])}
    if request["confirm"] != instance_id:
        raise ValueError("exact instance confirmation required")
    expected = request["expected"]
    if expected != "absent":
        digest(expected)
    reviewed = digest(request["proposal_sha256"])
    proposal = store._validate_proposal(request["proposal"], instance_id)
    if store.proposal_hash(proposal) != reviewed:
        raise ValueError("reviewed proposal digest mismatch")
    with admission(provision=False):
        if observe().get("active") is not False:
            raise RuntimeError("retention policy blocked by maintenance hold")
        current = store.save_policy(agent_id, instance_id, proposal, expected, reviewed)
    return {**result, "policy": current, "proposal_sha256": reviewed, "policy_persisted": True}


def _trusted_file(path):
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("untrusted helper directory")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o022:
        raise PermissionError("untrusted helper source")
    return path.read_bytes()


def _load_bundle():
    if os.geteuid() != 0 or not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        raise PermissionError("root and isolated python -I -S -B required")
    if Path(__file__).absolute() != BUNDLE / "dayz_log_policy_helper.py":
        raise PermissionError("helper must run from verified root-owned bundle")
    _trusted_file(BUNDLE / "dayz_log_policy_helper.py")
    # Load exact source files, without sys.path changes or cached bytecode.
    import types
    sources = [(name, _trusted_file(BUNDLE / (name + ".py"))) for name in MODULES]
    for name, source in sources:
        if name in sys.modules:
            raise RuntimeError("unexpected preloaded helper module")
        module = types.ModuleType(name)
        module.__file__ = str(BUNDLE / (name + ".py"))
        sys.modules[name] = module
        exec(compile(source, module.__file__, "exec"), module.__dict__)
    return (sys.modules["dayz_log_policy_store"],
            sys.modules["game_uptime_privileged_flock"].exclusive_update_admission,
            sys.modules["game_uptime_maintenance_hold"].observe)



ENROLLMENT = Path("/etc/capivara-dsm/dayz-log-policy-transport.json")


def _peer_enrollment(data, uid, request):
    """Authorize a local service identity, not an end-user session."""
    if (not isinstance(data, dict) or set(data) != {"schema_version", "peers"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 1
            or not isinstance(data["peers"], dict) or len(data["peers"]) > 64):
        raise ValueError("invalid transport enrollment")
    if type(uid) is not int or uid <= 0:
        raise PermissionError("unprivileged enrolled peer required")
    peer = data["peers"].get(str(uid))
    if (not isinstance(peer, dict) or set(peer) != {"agent_id", "instances"}
            or not isinstance(peer["instances"], dict) or len(peer["instances"]) > 4096):
        raise PermissionError("peer not enrolled")
    agent = identity(peer["agent_id"])
    if not isinstance(request, dict) or request.get("agent_id") != agent:
        raise PermissionError("peer Agent mismatch")
    instance = identity(request.get("instance_id"))
    actions = peer["instances"].get(instance)
    if (not isinstance(actions, list) or not actions or
            any(type(a) is not str or a not in {"show", "save", "audit-show"} for a in actions)
            or request.get("action") not in actions):
        raise PermissionError("instance or action not enrolled")
    return agent, instance


def _read_enrollment():
    for parent in reversed(ENROLLMENT.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("unsafe enrollment directory")
    fd = os.open(ENROLLMENT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_size > MAX_REQUEST):
            raise PermissionError("unsafe enrollment file")
        raw = stream.read(MAX_REQUEST + 1)
        after = os.fstat(stream.fileno())
        if (before.st_size, before.st_ctime_ns, before.st_mtime_ns) != (after.st_size, after.st_ctime_ns, after.st_mtime_ns):
            raise PermissionError("enrollment changed during read")
    return parse_request(raw)


def serve_peer(conn, *, enrollment, store, admission, observe, peer_uid=None):
    """One bounded request per connected Unix socket, authenticated by kernel UID."""
    import socket
    import struct
    import time
    if peer_uid is None:
        _, peer_uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    # The total input deadline is bounded even for a trickling client.
    expires = time.monotonic() + 5
    raw = bytearray()
    while True:
        remaining = expires - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request deadline exceeded")
        conn.settimeout(remaining)
        chunk = conn.recv(min(16384, MAX_REQUEST + 1 - len(raw)))
        if not chunk:
            break
        raw.extend(chunk)
        if len(raw) > MAX_REQUEST:
            raise ValueError("request exceeds size limit")
    request = parse_request(bytes(raw))
    agent, instance = _peer_enrollment(enrollment, peer_uid, request)
    result = execute(agent, instance, request, store=store, admission=admission, observe=observe)
    response = json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(response) > MAX_REQUEST * 2:
        raise ValueError("helper response exceeds size limit")
    conn.settimeout(5)
    conn.sendall(response)


def socket_main():
    import socket
    store, admission, observe = _load_bundle()
    # systemd Accept=yes passes the connected socket via StandardInput=socket.
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        try:
            serve_peer(conn, enrollment=_read_enrollment(), store=store, admission=admission, observe=observe)
            return 0
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            # Do not leak host details to rejected peers. EOF is a failed request.
            return 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-id")
    parser.add_argument("--instance-id")
    parser.add_argument("--socket", action="store_true")
    args = parser.parse_args()
    if args.socket:
        if args.agent_id is not None or args.instance_id is not None:
            parser.error("socket mode obtains identity from enrollment")
        return socket_main()
    if args.agent_id is None or args.instance_id is None:
        parser.error("agent and instance IDs required")
    try:
        store, admission, observe = _load_bundle()
        request = parse_request(sys.stdin.buffer.read(MAX_REQUEST + 1))
        result = execute(args.agent_id, args.instance_id, request, store=store,
                         admission=admission, observe=observe)
        print(json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
        return 0
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)[:500],
                          "execution_authorized": False}, ensure_ascii=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
