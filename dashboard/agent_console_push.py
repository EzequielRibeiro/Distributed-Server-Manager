#!/usr/bin/env python3
"""Low-latency Agent -> Controller console push transport.

Remote Agents keep an outbound, chunked HTTP request open and send bounded
NDJSON micro-batches. The Controller keeps only a short in-memory ring; the
canonical journal/heartbeat paths remain fallbacks and restart recovery.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import socket
import sys
import threading
import time
import uuid
from typing import Any

_AGENT_RUNTIME = Path(__file__).resolve().parents[1] / "agents/linux/runtime"
if str(_AGENT_RUNTIME) not in sys.path:
    sys.path.append(str(_AGENT_RUNTIME))

from agent_pairing_repository import AgentCredentialInvalid, AgentPairingRepository
from instance_workspace_repository import InstanceWorkspaceRepository
from game_uptime_maintenance_hold import observe as observe_no_drain_hold
from game_uptime_controller_agent_http_flock import (
    ControllerHttpLockUnavailable, shared_controller_agent_http_lock,
    controller_http_admission_open,
)

CONSOLE_PUSH_PATH = "/api/agent/console/stream"
_CONSOLE_EPOCH = uuid.uuid4().hex
INSTANCE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,191}$")
MAX_FRAME_BYTES = 256 * 1024
MAX_CONNECTION_BYTES = 8 * 1024 * 1024
MAX_EVENTS_PER_FRAME = 128
RING_LINES = 2000
SEEN_CURSORS = 8192
FRESH_SECONDS = 20.0
OWNERSHIP_ALLOW_TTL_SECONDS = 2.0
OWNERSHIP_DENY_TTL_SECONDS = 1.0
OWNERSHIP_CACHE_MAX = 4096
_LOCK = threading.RLock()
_CONDITION = threading.Condition(_LOCK)
_BUFFERS: dict[str, dict[str, Any]] = {}
_AGENT_SEEN: dict[str, float] = {}
_OWNERSHIP_CACHE: dict[tuple[str, str], tuple[bool, float]] = {}

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _buffer(instance_id: str, agent_id: str) -> dict[str, Any]:
    current = _BUFFERS.get(instance_id)
    if current is None or current.get("agent_id") != agent_id:
        current = {
            "agent_id": agent_id,
            "lines": deque(maxlen=RING_LINES),
            "seen_order": deque(maxlen=SEEN_CURSORS),
            "seen": set(),
            "updated_at": None,
            "generation": 0,
        }
        _BUFFERS[instance_id] = current
    return current


def _remember_cursor(state: dict[str, Any], cursor: str) -> bool:
    seen: set[str] = state["seen"]
    if cursor in seen:
        return False
    order: deque[str] = state["seen_order"]
    if len(order) == order.maxlen and order:
        seen.discard(order[0])
    order.append(cursor)
    seen.add(cursor)
    return True


def touch_agent(agent_id: str) -> None:
    with _LOCK:
        _AGENT_SEEN[str(agent_id)] = time.monotonic()


def _ownership_cache_get(agent_id: str, instance_id: str, now: float) -> bool | None:
    key = (agent_id, instance_id)
    with _LOCK:
        cached = _OWNERSHIP_CACHE.get(key)
        if cached is None:
            return None
        allowed, expires_at = cached
        if expires_at <= now:
            _OWNERSHIP_CACHE.pop(key, None)
            return None
        return allowed


def _ownership_cache_put(agent_id: str, instance_id: str, allowed: bool, now: float) -> None:
    ttl = OWNERSHIP_ALLOW_TTL_SECONDS if allowed else OWNERSHIP_DENY_TTL_SECONDS
    key = (agent_id, instance_id)
    with _LOCK:
        if len(_OWNERSHIP_CACHE) >= OWNERSHIP_CACHE_MAX and key not in _OWNERSHIP_CACHE:
            expired = [candidate for candidate, (_, expiry) in _OWNERSHIP_CACHE.items() if expiry <= now]
            for candidate in expired:
                _OWNERSHIP_CACHE.pop(candidate, None)
            if len(_OWNERSHIP_CACHE) >= OWNERSHIP_CACHE_MAX:
                oldest = min(_OWNERSHIP_CACHE, key=lambda candidate: _OWNERSHIP_CACHE[candidate][1])
                _OWNERSHIP_CACHE.pop(oldest, None)
        _OWNERSHIP_CACHE[key] = (allowed, now + ttl)


def _owned_instances(agent_id: str, instance_ids: set[str], backend) -> set[str]:
    if not instance_ids:
        return set()
    now = time.monotonic()
    allowed: set[str] = set()
    misses: list[str] = []
    for instance_id in instance_ids:
        cached = _ownership_cache_get(agent_id, instance_id, now)
        if cached is True:
            allowed.add(instance_id)
        elif cached is None:
            misses.append(instance_id)
    if not misses:
        return allowed
    repo = InstanceWorkspaceRepository(backend)
    repo.initialize()
    for instance_id in misses:
        owns = False
        try:
            context = repo.instance_context(instance_id)
            owns = str(context.get("agent_id") or "") == agent_id
        except (KeyError, ValueError, LookupError):
            owns = False
        _ownership_cache_put(agent_id, instance_id, owns, now)
        if owns:
            allowed.add(instance_id)
    return allowed

def ingest_console_events(agent_id: str, events: list[dict[str, Any]], *, backend) -> dict[str, int]:
    agent_id = str(agent_id or "").strip()
    candidates: list[dict[str, Any]] = []
    instance_ids: set[str] = set()
    rejected = 0
    for raw in (events or [])[:MAX_EVENTS_PER_FRAME]:
        if not isinstance(raw, dict):
            rejected += 1
            continue
        instance_id = str(raw.get("instance_id") or "").strip()
        cursor = str(raw.get("cursor") or "").strip()
        if not INSTANCE_ID_RE.fullmatch(instance_id) or not cursor or len(cursor) > 1024:
            rejected += 1
            continue
        line = str(raw.get("line") or "").replace("\x00", "")[:8192]
        if not line:
            continue
        candidates.append(
            {
                "instance_id": instance_id,
                "cursor": cursor,
                "line": line,
                "priority": str(raw.get("priority") or "")[:16] or None,
                "timestamp": str(raw.get("timestamp") or "")[:64] or None,
            }
        )
        instance_ids.add(instance_id)
    allowed = _owned_instances(agent_id, instance_ids, backend) if instance_ids else set()
    accepted = duplicates = 0
    now = _now_iso()
    changed = False
    with _CONDITION:
        _AGENT_SEEN[agent_id] = time.monotonic()
        for event in candidates:
            if event["instance_id"] not in allowed:
                rejected += 1
                continue
            state = _buffer(event["instance_id"], agent_id)
            if not _remember_cursor(state, event["cursor"]):
                duplicates += 1
                continue
            state["lines"].append(
                {
                    "line": event["line"],
                    "source": "agent-push",
                    "cursor": event["cursor"],
                    "priority": event["priority"],
                    "timestamp": event["timestamp"],
                }
            )
            state["updated_at"] = now
            state["generation"] = int(state.get("generation") or 0) + 1
            accepted += 1
            changed = True
        if changed:
            _CONDITION.notify_all()
    return {"accepted": accepted, "duplicates": duplicates, "rejected": rejected}


def console_push_snapshot(instance_id: str, *, limit: int = 400) -> dict[str, Any] | None:
    cap = max(1, min(int(limit), RING_LINES))
    with _LOCK:
        state = _BUFFERS.get(str(instance_id or "").strip())
        if not state:
            return None
        agent_id = str(state.get("agent_id") or "")
        seen = _AGENT_SEEN.get(agent_id, 0.0)
        if time.monotonic() - seen > FRESH_SECONDS:
            return None
        lines = list(state["lines"])
        # Linux journal cursors carry a microsecond timestamp. A history replay
        # after Controller recovery may arrive after newer live events. Keep
        # their display order chronological without reordering legacy sources.
        if all(str(item.get("timestamp") or "").isascii() and str(item.get("timestamp") or "").isdecimal() for item in lines):
            lines.sort(key=lambda item: int(item["timestamp"]))
        lines = lines[-cap:]
        if not lines:
            return None
        return {
            "lines": lines,
            "source": "agent-push",
            "transport": "persistent-http-chunked",
            "agent_id": agent_id,
            "last_seen": state.get("updated_at"),
            "generation": int(state.get("generation") or 0),
        }


def wait_for_console_push(instance_id: str, generation: int, *, timeout: float = 10.0, limit: int = 400) -> dict[str, Any] | None:
    instance_id = str(instance_id or "").strip()
    expected = int(generation or 0)
    deadline = time.monotonic() + max(0.05, min(float(timeout), 30.0))
    with _CONDITION:
        while True:
            state = _BUFFERS.get(instance_id)
            if state is not None and int(state.get("generation") or 0) != expected:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            _CONDITION.wait(timeout=remaining)
    return console_push_snapshot(instance_id, limit=limit)

def _authenticate(headers, backend) -> dict[str, Any]:
    return AgentPairingRepository(backend).authenticate(
        credential_id=str(headers.get("X-Capivara-Agent-Credential") or "").strip(),
        credential_secret=str(headers.get("X-Capivara-Agent-Secret") or "").strip(),
        fingerprint=str(headers.get("X-Capivara-Agent-Fingerprint") or "").strip() or None,
    )


def _read_chunk(stream) -> bytes | None:
    size_line = stream.readline(64)
    if not size_line:
        return None
    raw_size = size_line.strip().split(b";", 1)[0]
    try:
        size = int(raw_size, 16)
    except ValueError as exc:
        raise ValueError("invalid chunk size") from exc
    if size < 0 or size > MAX_FRAME_BYTES:
        raise ValueError("console stream frame too large")
    if size == 0:
        while True:
            trailer = stream.readline(4096)
            if trailer in {b"", b"\r\n", b"\n"}:
                break
        return b""
    payload = stream.read(size)
    if len(payload) != size:
        raise ValueError("short console stream frame")
    ending = stream.read(2)
    if ending != b"\r\n":
        raise ValueError("invalid chunk terminator")
    return payload


def _decode_frame(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid console stream JSON frame") from exc
    if not isinstance(value, dict):
        raise ValueError("console stream frame must be an object")
    return value

def _serve_agent_console_stream_under_fence(handler, *, headers, backend) -> None:
    """Process chunked frames while caller owns its optional shared flock."""
    try:
        identity = _authenticate(headers, backend)
    except AgentCredentialInvalid:
        handler.send_json(401, {"error": "agent_authentication_failed", "message": "Identidade do Agent inválida."})
        return
    transfer = str(headers.get("Transfer-Encoding") or "").strip().lower()
    content_type = str(headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if transfer != "chunked" or content_type != "application/x-ndjson":
        handler.send_json(400, {"error": "invalid_console_stream", "message": "Console stream requires chunked NDJSON."})
        return
    agent_id = str(identity["agent_id"])
    try:
        handler.connection.settimeout(15)
    except OSError:
        pass
    touch_agent(agent_id)
    total_bytes = accepted = duplicates = rejected = frames = 0
    try:
        while True:
            if not controller_http_admission_open():
                _send_console_maintenance_blocked(handler, fence=True)
                return
            raw = _read_chunk(handler.rfile)
            if raw is None:
                return
            # A long-lived chunked stream may have been admitted BEFORE
            # maintenance began. Re-check after every read and before any
            # keepalive touch, ownership query or in-memory event mutation.
            if not controller_http_admission_open():
                _send_console_maintenance_blocked(handler, fence=True)
                return
            if _console_maintenance_hold_blocked():
                _send_console_maintenance_blocked(handler)
                return
            if raw == b"":
                break
            total_bytes += len(raw)
            frames += 1
            if total_bytes > MAX_CONNECTION_BYTES:
                raise ValueError("console stream connection byte limit exceeded")
            frame = _decode_frame(raw)
            kind = str(frame.get("kind") or "").strip().lower()
            if kind == "keepalive":
                touch_agent(agent_id)
                continue
            if kind != "console-batch":
                rejected += 1
                continue
            events = frame.get("events")
            if not isinstance(events, list):
                rejected += 1
                continue
            result = ingest_console_events(agent_id, events, backend=backend)
            accepted += result["accepted"]
            duplicates += result["duplicates"]
            rejected += result["rejected"]
    except (socket.timeout, TimeoutError, BrokenPipeError, ConnectionResetError):
        return
    except ValueError as exc:
        handler.send_json(400, {"error": "invalid_console_stream", "message": str(exc)})
        return
    handler.send_json(
        200,
        {
            "agent_id": agent_id,
            "status": "completed",
            "console_epoch": _CONSOLE_EPOCH,
            "frames": frames,
            "accepted": accepted,
            "duplicates": duplicates,
            "rejected": rejected,
        },
    )

def _console_maintenance_hold_blocked() -> bool:
    """Fail closed on active/expired/invalid hold or unreadable evidence."""
    try:
        observed = observe_no_drain_hold()
        return not (isinstance(observed, dict)
                    and observed.get("active") is False)
    except Exception:
        return True


def _send_console_maintenance_blocked(handler, *, fence: bool = False) -> None:
    # Unread chunked request bytes must never be parsed as another request.
    handler.close_connection = True
    handler.send_json(423, {
        "status": "blocked",
        "reason": ("controller_http_interprocess_fence_unavailable" if fence
                   else "controller_maintenance_hold_active"),
        "remote_agent_quiescence_acked": False,
        "live_no_drain_authorized": False,
    })


def serve_agent_console_stream(handler, *, headers, backend) -> None:
    """Fence the whole chunked connection before credential/stream writes.

    Flock remains opt-in, using the SAME inode as the three Agent dispatchers.
    Local maintenance hold applies regardless of the optional flock flag.
    This is not distributed quiescence, nor permission for a no-drain update.
    """
    try:
        with shared_controller_agent_http_lock():
            if _console_maintenance_hold_blocked():
                _send_console_maintenance_blocked(handler)
                return
            _serve_agent_console_stream_under_fence(
                handler, headers=headers, backend=backend)
    except ControllerHttpLockUnavailable:
        _send_console_maintenance_blocked(handler, fence=True)


__all__ = [
    "CONSOLE_PUSH_PATH",
    "console_push_snapshot",
    "ingest_console_events",
    "serve_agent_console_stream",
    "touch_agent",
    "wait_for_console_push",
]
