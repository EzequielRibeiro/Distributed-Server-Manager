#!/usr/bin/env python3
"""Typed Controller-side queue for game-agnostic native restart preparation."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from typing import Any, Iterator
import uuid

from alert_repository import AlertSession, dialect_for_backend
from backend import DatabaseBackend
from core.agent_health import utc_timestamp

ACTIVE_STATES = {"queued", "delivered"}
FINAL_STATES = {"completed", "failed"}


def _utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("due_at must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _stamp(value: Any) -> str:
    return _utc(value).isoformat().replace("+00:00", "Z")


class NativeRestartCommandConflict(RuntimeError):
    pass


class NativeRestartRepository:
    def __init__(self, backend: DatabaseBackend):
        self.backend = backend
        self.dialect = dialect_for_backend(backend)

    def initialize(self):
        return self.backend.initialize()

    @contextmanager
    def session(self, *, transaction: bool = False) -> Iterator[AlertSession]:
        context = self.backend.transaction() if transaction else self.backend.connect()
        with context as connection:
            session = AlertSession(self.backend, connection)
            try:
                yield session
            finally:
                session.close()

    def enqueue(
        self,
        *,
        agent_id: str,
        instance_id: str,
        due_at: Any,
        strategy: str = "native",
        payload: dict[str, Any] | None = None,
        requested_by: str | None = None,
        required_game_id: str | None = None,
    ) -> dict[str, Any]:
        agent_id = str(agent_id or "").strip()
        instance_id = str(instance_id or "").strip()
        strategy = str(strategy or "").strip().lower()
        due = _stamp(due_at)
        if not agent_id or not instance_id:
            raise ValueError("agent_id and instance_id are required")
        if not strategy:
            raise ValueError("strategy is required")
        ph = self.dialect.placeholder
        existing_id = None
        with self.session(transaction=True) as session:
            agent = session.execute(
                f"SELECT status FROM agents WHERE id={ph}", (agent_id,)
            ).fetchone()
            if agent is None or str(agent["status"] or "").lower() != "active":
                raise ValueError("Agent must be active")
            instance = session.execute(
                f"SELECT agent_id,game_id,runtime_id FROM instances WHERE id={ph}",
                (instance_id,),
            ).fetchone()
            if instance is None:
                raise ValueError("Instance not found")
            if str(instance["agent_id"] or "") != agent_id:
                raise PermissionError("Instance belongs to another Agent")
            game_id = str(instance["game_id"] or "").strip().lower()
            if required_game_id and game_id != str(required_game_id).strip().lower():
                raise ValueError(
                    f"native restart command requires {required_game_id} instance"
                )
            runtime_id = str(instance["runtime_id"] or "").strip() or None
            existing = session.execute(
                "SELECT command_id,due_at,strategy,agent_id,payload_json,requested_by FROM native_restart_commands "
                f"WHERE instance_id={ph} AND status IN ('queued','delivered') "
                "ORDER BY created_at ASC LIMIT 1",
                (instance_id,),
            ).fetchone()
            if existing is not None:
                # Interval preparations cannot be reused across policy revisions,
                # interval values, or independent owners even when due_at collides.
                try:
                    existing_payload = json.loads(existing["payload_json"] or "null")
                except (TypeError, ValueError):
                    existing_payload = None
                typed_interval = any(
                    isinstance(item, dict) and item.get("schedule_mode") == "interval"
                    for item in (existing_payload, payload)
                )
                interval_conflict = typed_interval and (
                    existing_payload != payload
                    or str(existing["requested_by"] or "") != str(requested_by or "").strip()
                )
                if (
                    interval_conflict
                    or str(existing["agent_id"] or "") != agent_id
                    or _stamp(existing["due_at"]) != due
                    or str(existing["strategy"] or "").strip().lower() != strategy
                ):
                    raise NativeRestartCommandConflict(
                        f"Instance {instance_id} already has an active native restart command"
                    )
                existing_id = str(existing["command_id"])
            if existing_id is None:
                command_id = "native-maint-" + uuid.uuid4().hex
                now = utc_timestamp()
                payload_json = (
                    json.dumps(payload, separators=(",", ":"), sort_keys=True)
                    if isinstance(payload, dict) and payload
                    else None
                )
                session.execute(
                    "INSERT INTO native_restart_commands("
                    "command_id,agent_id,instance_id,game_id,runtime_id,strategy,due_at,"
                    "status,requested_by,payload_json,created_at,updated_at"
                    f") VALUES ({self.dialect.parameters(12)})",
                    (
                        command_id,
                        agent_id,
                        instance_id,
                        game_id,
                        runtime_id,
                        strategy,
                        due,
                        "queued",
                        str(requested_by or "").strip() or None,
                        payload_json,
                        now,
                        now,
                    ),
                )
            else:
                command_id = existing_id
        return self.snapshot(command_id)

    def snapshot(self, command_id: str) -> dict[str, Any]:
        ph = self.dialect.placeholder
        with self.session() as session:
            row = session.execute(
                f"SELECT * FROM native_restart_commands WHERE command_id={ph}",
                (command_id,),
            ).fetchone()
        if row is None:
            raise KeyError(command_id)
        result = dict(row)
        for source, target in (("payload_json", "payload"), ("result_json", "result")):
            raw = result.pop(source, None)
            try:
                result[target] = json.loads(raw) if raw else None
            except (TypeError, ValueError):
                result[target] = None
        return result

    def for_instance_due(
        self,
        instance_id: str,
        due_at: Any,
    ) -> dict[str, Any] | None:
        instance_id = str(instance_id or "").strip()
        if not instance_id:
            raise ValueError("instance_id is required")
        due = _stamp(due_at)
        ph = self.dialect.placeholder
        with self.session() as session:
            row = session.execute(
                "SELECT command_id FROM native_restart_commands "
                f"WHERE instance_id={ph} AND due_at={ph} "
                "ORDER BY created_at DESC LIMIT 1",
                (instance_id, due),
            ).fetchone()
        if row is None:
            return None
        return self.snapshot(str(row["command_id"]))

    def command_for_agent(self, agent_id: str) -> dict[str, Any] | None:
        ph = self.dialect.placeholder
        with self.session() as session:
            row = session.execute(
                "SELECT command_id FROM native_restart_commands "
                f"WHERE agent_id={ph} AND status IN ('queued','delivered') "
                "ORDER BY created_at ASC LIMIT 1",
                (str(agent_id),),
            ).fetchone()
        if row is None:
            return None
        state = self.snapshot(str(row["command_id"]))
        return {
            key: state.get(key)
            for key in (
                "command_id",
                "agent_id",
                "instance_id",
                "game_id",
                "runtime_id",
                "strategy",
                "due_at",
                "payload",
            )
        }

    def mark_delivered(self, command_id: str) -> dict[str, Any]:
        ph = self.dialect.placeholder
        now = utc_timestamp()
        with self.session(transaction=True) as session:
            session.execute(
                "UPDATE native_restart_commands SET "
                f"status=CASE WHEN status='queued' THEN 'delivered' ELSE status END,"
                f"delivered_at=CASE WHEN delivered_at IS NULL THEN {ph} ELSE delivered_at END,"
                f"updated_at={ph} WHERE command_id={ph} "
                "AND status IN ('queued','delivered')",
                (now, now, command_id),
            )
        return self.snapshot(command_id)

    def apply_result(
        self,
        agent_id: str,
        result: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if not isinstance(result, dict):
            return None
        command_id = str(result.get("command_id") or "").strip()
        if not command_id:
            return None
        current = self.snapshot(command_id)
        if str(current.get("agent_id") or "") != str(agent_id):
            raise PermissionError("native restart command belongs to another Agent")
        if str(result.get("instance_id") or "") != str(current.get("instance_id") or ""):
            raise ValueError("native restart result instance_id mismatch")
        status = str(result.get("status") or "").strip().lower()
        if status not in FINAL_STATES:
            raise ValueError("invalid native restart result status")
        now = utc_timestamp()
        result_json = json.dumps({k: v for k, v in result.items() if k != "controller_interval_binding"}, separators=(",", ":"), sort_keys=True)
        error = str(result.get("error") or "").strip()[:2000] or None
        ph = self.dialect.placeholder
        with self.session(transaction=True) as session:
            session.execute(
                "UPDATE native_restart_commands SET "
                f"status={ph},result_json={ph},last_error={ph},completed_at={ph},updated_at={ph} "
                f"WHERE command_id={ph} AND status NOT IN ('completed','failed')",
                (status, result_json, error, now, now, command_id),
            )
        return self.snapshot(command_id)


__all__ = [
    "ACTIVE_STATES",
    "FINAL_STATES",
    "NativeRestartCommandConflict",
    "NativeRestartRepository",
]
