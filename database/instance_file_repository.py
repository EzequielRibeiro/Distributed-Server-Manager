#!/usr/bin/env python3
"""Controller-side queue for Agent-owned instance file operations."""
from __future__ import annotations

from contextlib import contextmanager
import json
from datetime import datetime
from typing import Any, Iterator
import uuid

from alert_repository import AlertSession, dialect_for_backend
from instance_file_wake import notify_file_queue

VALID_ACTIONS = {
    "list", "usage", "read_text", "write_text", "download", "upload",
    "mkdir", "delete", "rename", "move", "extract", "settings_surface",
}
FINAL_STATES = {"completed", "failed"}


# Only foreground reads may overtake fresh usage measurements. Never cross a
# queued mutation or another non-usage operation. The database clock ages the
# oldest request; malformed/mixed timestamp evidence falls back to FIFO.
_QUEUE_LOOKAHEAD = 8
_USAGE_MAX_DEFERRAL_SECONDS = 30
_INTERACTIVE_READS = {"list", "read_text"}


def _timestamp(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    raise ValueError("invalid queue timestamp")


def _select_file_command(rows):
    if not rows:
        return None
    oldest = rows[0]
    if oldest["action"] != "usage":
        return oldest
    try:
        age = (_timestamp(oldest["queue_now"]) - _timestamp(oldest["created_at"])).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return oldest
    if not 0 <= age < _USAGE_MAX_DEFERRAL_SECONDS:
        return oldest
    for candidate in rows[1:_QUEUE_LOOKAHEAD]:
        action = candidate["action"]
        if action in _INTERACTIVE_READS:
            return candidate
        if action != "usage":
            break
    return oldest


class InstanceFileRepository:
    def __init__(self, backend):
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

    @staticmethod
    def _json(value: Any) -> str | None:
        if value is None:
            return None
        return json.dumps(value, separators=(",", ":"), sort_keys=True)

    @staticmethod
    def _decode(value: Any, default=None):
        if value in {None, ""}:
            return default
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(str(value))
        except (TypeError, ValueError):
            return default

    def enqueue(
        self,
        *,
        agent_id: str,
        instance_id: str,
        action: str,
        requested_by: str,
        path: str | None = None,
        target_path: str | None = None,
        payload: dict[str, Any] | None = None,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        agent_id = str(agent_id or "").strip()
        instance_id = str(instance_id or "").strip()
        action = str(action or "").strip().lower()
        requested_by = str(requested_by or "").strip()
        if not agent_id or not instance_id or not requested_by:
            raise ValueError("agent_id, instance_id and requested_by are required")
        if action not in VALID_ACTIONS:
            raise ValueError("invalid instance file action")
        self.initialize(); ph = self.dialect.placeholder
        command_id = "instance-file-" + uuid.uuid4().hex
        with self.session(transaction=True) as session:
            instance = session.execute(
                f"SELECT agent_id FROM instances WHERE id={ph}", (instance_id,)
            ).fetchone()
            if instance is None:
                raise LookupError("instance not found")
            if str(instance["agent_id"] or "") != agent_id:
                raise PermissionError("instance belongs to another Agent")
            session.execute(
                "INSERT INTO instance_file_commands(command_id,agent_id,instance_id,action,path,target_path,payload_json,policy_json,status,requested_by) "
                f"VALUES ({self.dialect.parameters(10)})",
                (
                    command_id, agent_id, instance_id, action,
                    str(path or "").strip() or None,
                    str(target_path or "").strip() or None,
                    self._json(payload), self._json(policy), "queued", requested_by,
                ),
            )
        notify_file_queue(agent_id)
        return self.snapshot(command_id)

    def snapshot(self, command_id: str) -> dict[str, Any]:
        ph = self.dialect.placeholder
        with self.session() as session:
            row = session.execute(
                f"SELECT * FROM instance_file_commands WHERE command_id={ph}",
                (str(command_id),),
            ).fetchone()
        if row is None:
            raise KeyError(command_id)
        result = dict(row)
        result["payload"] = self._decode(result.pop("payload_json", None), {})
        result["policy"] = self._decode(result.pop("policy_json", None), {})
        result["result"] = self._decode(result.pop("result_json", None), None)
        return result

    def command_for_agent(self, agent_id: str) -> dict[str, Any] | None:
        ph = self.dialect.placeholder
        with self.session(transaction=True) as session:
            rows = session.execute(
                f"SELECT command_id,action,created_at,{self.dialect.current_timestamp} AS queue_now "
                "FROM instance_file_commands "
                f"WHERE agent_id={ph} AND status='queued' "
                f"ORDER BY created_at ASC,command_id ASC LIMIT {_QUEUE_LOOKAHEAD}",
                (agent_id,),
            ).fetchall()
            row = _select_file_command(rows)
            if row is None:
                return None
            command_id = str(row["command_id"])
            claimed = session.execute(
                f"UPDATE instance_file_commands SET status='delivered',delivered_at={self.dialect.current_timestamp},updated_at={self.dialect.current_timestamp} "
                f"WHERE command_id={ph} AND agent_id={ph} AND status='queued'",
                (command_id, agent_id),
            )
            # The same queued command may have been claimed by another request.
            if claimed.rowcount != 1:
                return None
        state = self.snapshot(command_id)
        return {
            "command_id": state["command_id"],
            "instance_id": state["instance_id"],
            "action": state["action"],
            "path": state.get("path"),
            "target_path": state.get("target_path"),
            "payload": state.get("payload") or {},
            "policy": state.get("policy") or {},
        }

    def interactive_work_ready(self, agent_id: str) -> bool:
        """Non-claiming readiness hint; the serialized claim rechecks it."""
        ph = self.dialect.placeholder
        with self.session() as session:
            pending = session.execute(
                "SELECT action FROM instance_file_commands "
                f"WHERE agent_id={ph} AND status='delivered' LIMIT 2", (agent_id,),
            ).fetchall()
            if pending:
                return len(pending) == 1 and pending[0]["action"] in _INTERACTIVE_READS
            rows = session.execute(
                f"SELECT command_id,action,created_at,{self.dialect.current_timestamp} AS queue_now "
                "FROM instance_file_commands "
                f"WHERE agent_id={ph} AND status='queued' "
                f"ORDER BY created_at ASC,command_id ASC LIMIT {_QUEUE_LOOKAHEAD}",
                (agent_id,),
            ).fetchall()
        candidate = _select_file_command(rows)
        return candidate is not None and candidate["action"] in _INTERACTIVE_READS

    def command_for_interactive_agent(
        self, agent_id: str, *, reads_only: bool = True,
    ) -> dict[str, Any] | None:
        """Opt-in serialized file exchange for the future interactive transport.

        Both interactive polls AND ordinary file exchanges of a negotiated
        Agent must use this method, from one Agent executor. Never enable it
        on one of two competing delivery paths. On response loss, the same
        delivered read ID is replayable; the Agent's existing durable result
        history handles the retry. Non-read deliveries are never replayed here.
        """
        ph = self.dialect.placeholder
        with self.session(transaction=True) as session:
            # SQLiteBackend.transaction uses BEGIN IMMEDIATE. On row-locking
            # backends acquire the same Agent row before selecting any command.
            lock_suffix = "" if self.backend.name == "sqlite" else " FOR UPDATE"
            owner = session.execute(
                f"SELECT id FROM agents WHERE id={ph}{lock_suffix}", (agent_id,),
            ).fetchone()
            if owner is None:
                return None
            pending = session.execute(
                "SELECT command_id,action FROM instance_file_commands "
                f"WHERE agent_id={ph} AND status='delivered' "
                "ORDER BY delivered_at,command_id LIMIT 2",
                (agent_id,),
            ).fetchall()
            if pending:
                # Ambiguous historical state or an in-flight write is a
                # barrier, not permission to execute another command.
                if len(pending) != 1 or pending[0]["action"] not in _INTERACTIVE_READS:
                    return None
                command_id = str(pending[0]["command_id"])
            else:
                rows = session.execute(
                    f"SELECT command_id,action,created_at,{self.dialect.current_timestamp} AS queue_now "
                    "FROM instance_file_commands "
                    f"WHERE agent_id={ph} AND status='queued' "
                    f"ORDER BY created_at ASC,command_id ASC LIMIT {_QUEUE_LOOKAHEAD}",
                    (agent_id,),
                ).fetchall()
                row = _select_file_command(rows)
                if row is None or (reads_only and row["action"] not in _INTERACTIVE_READS):
                    return None
                command_id = str(row["command_id"])
                claimed = session.execute(
                    f"UPDATE instance_file_commands SET status='delivered',delivered_at={self.dialect.current_timestamp},updated_at={self.dialect.current_timestamp} "
                    f"WHERE command_id={ph} AND agent_id={ph} AND status='queued'",
                    (command_id, agent_id),
                )
                if claimed.rowcount != 1:
                    return None
        state = self.snapshot(command_id)
        if state["status"] != "delivered" or str(state["agent_id"]) != str(agent_id):
            return None
        return {
            "command_id": state["command_id"],
            "instance_id": state["instance_id"],
            "action": state["action"],
            "path": state.get("path"),
            "target_path": state.get("target_path"),
            "payload": state.get("payload") or {},
            "policy": state.get("policy") or {},
        }

    def apply_interactive_result(
        self, agent_id: str, report: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Apply only results for previously delivered interactive reads.

        The regular applying method validates Agent, instance, action and
        final status. A repeat result may ACK an already committed read.
        """
        if (not isinstance(report, dict) or not isinstance(report.get("action"), str)
                or report["action"] not in _INTERACTIVE_READS):
            raise ValueError("interactive result must be list or read_text")
        command_id = str(report.get("command_id") or "").strip()
        if not command_id:
            raise ValueError("interactive result command_id is required")
        state = self.snapshot(command_id)
        if (
            str(state.get("agent_id")) != str(agent_id)
            or str(state.get("instance_id")) != str(report.get("instance_id"))
            or state.get("action") != report.get("action")
        ):
            raise PermissionError("interactive result ownership mismatch")
        if state.get("status") not in {"delivered", *FINAL_STATES}:
            raise ValueError("interactive result was not delivered")
        return self.apply_result(agent_id, report)

    def apply_result(self, agent_id: str, report: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(report, dict):
            return None
        command_id = str(report.get("command_id") or "").strip()
        if not command_id:
            return None
        current = self.snapshot(command_id)
        if str(current.get("agent_id") or "") != str(agent_id or ""):
            raise PermissionError("file command belongs to another Agent")
        if str(report.get("instance_id") or "") != str(current.get("instance_id") or ""):
            raise ValueError("file command result instance mismatch")
        if str(report.get("action") or "") != str(current.get("action") or ""):
            raise ValueError("file command result action mismatch")
        status = str(report.get("status") or "").strip().lower()
        if status not in FINAL_STATES:
            raise ValueError("invalid file command result status")
        result_json = self._json(report.get("result"))
        error = str(report.get("error") or "").strip()[:4000] or None
        ph = self.dialect.placeholder
        with self.session(transaction=True) as session:
            session.execute(
                f"UPDATE instance_file_commands SET status={ph},result_json={ph},last_error={ph},completed_at={self.dialect.current_timestamp},updated_at={self.dialect.current_timestamp} "
                f"WHERE command_id={ph} AND status IN ('queued','delivered')",
                (status, result_json, error, command_id),
            )
        notify_file_queue(agent_id)
        return self.snapshot(command_id)


__all__ = ["FINAL_STATES", "InstanceFileRepository", "VALID_ACTIONS"]
