"""Unprivileged client for the optional root-enrolled local policy socket."""
import json
import os
from pathlib import Path
import socket
import stat
import struct
import time

SOCKET = Path("/run/capivara-dayz-log-policy.sock")
MAX_REQUEST = 131072


def _exchange(conn, request):
    raw = json.dumps(request, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(raw) > MAX_REQUEST:
        raise ValueError("request exceeds size limit")
    conn.settimeout(5)
    conn.sendall(raw)
    conn.shutdown(socket.SHUT_WR)
    expires = time.monotonic() + 12
    result = bytearray()
    while True:
        remaining = expires - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("policy helper response deadline exceeded")
        conn.settimeout(remaining)
        chunk = conn.recv(min(16384, MAX_REQUEST * 2 + 1 - len(result)))
        if not chunk:
            break
        result.extend(chunk)
        if len(result) > MAX_REQUEST * 2:
            raise ValueError("oversized helper response")
    if not result:
        raise RuntimeError("policy helper refused request or is unavailable")
    response = json.loads(result)
    if (not isinstance(response, dict) or type(response.get("schema_version")) is not int
            or response["schema_version"] != 1 or response.get("mode") != "dry_run"
            or response.get("execution_authorized") is not False
            or any(response.get(key) != request.get(key) for key in ("agent_id", "instance_id", "request_id", "action"))):
        raise ValueError("uncorrelated policy helper response")
    if request["action"] == "save" and (response.get("policy_persisted") is not True
            or response.get("proposal_sha256") != request.get("proposal_sha256")):
        raise ValueError("unverified save receipt")
    return response


def request_policy(request):
    # The root-owned socket path and peer credentials are both required.
    for parent in SOCKET.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("unsafe helper socket ancestor")
    info = SOCKET.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o007:
        raise PermissionError("unsafe helper socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5)
        conn.connect(str(SOCKET))
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        if uid != 0:
            raise PermissionError("helper peer is not root")
        return _exchange(conn, request)
