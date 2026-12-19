#!/usr/bin/env python3
"""Backend-neutral persistence and Agent ingestion for Universal Events."""

from __future__ import annotations

from contextlib import contextmanager
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "core"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from event_platform import EventValidationError, normalize_event, runtime_event_to_universal, utc_now
from alert_repository import AlertSession

ROUTINE_RECONCILE_EVENT_TYPES = (
    "INSTANCE_RECONCILE_STARTED",
    "INSTANCE_RUNTIME_IN_SYNC",
    "INSTANCE_RECONCILE_COMPLETED",
)


class UniversalEventRepository:
    def __init__(self, backend):
        self.backend = backend

    def initialize(self) -> None:
        self.backend.initialize()

    @property
    def _ph(self) -> str:
        return "?" if self.backend.name == "sqlite" else "%s"

    def _row_to_event(self, row: Mapping[str, Any]) -> dict[str, Any]:
        value = dict(row)
        try:
            data = json.loads(str(value.pop("data_json", "{}") or "{}"))
        except json.JSONDecodeError:
            data = {}
        value["data"] = data if isinstance(data, dict) else {}
        value["kind"] = "CapivaraUniversalEvent"
        return value

    def get(self, event_id: str) -> dict[str, Any] | None:
        ph = self._ph
        with self.backend.connect() as connection:
            session = AlertSession(self.backend, connection)
            try:
                row = session.execute(
                    f"SELECT * FROM universal_events WHERE event_id={ph}",
                    (str(event_id),),
                ).fetchone()
                return self._row_to_event(row) if row is not None else None
            finally:
                session.close()

    def publish(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        event = normalize_event(raw)
        existing = self.get(event["event_id"])
        if existing is not None:
            return {"event": existing, "created": False}

        ph = self._ph
        columns = (
            "event_id", "schema_version", "event_type", "occurred_at", "received_at",
            "source", "source_id", "severity", "agent_id", "instance_id",
            "correlation_id", "causation_id", "actor_type", "actor_id", "data_json",
        )
        values = (
            event["event_id"], event["schema_version"], event["event_type"], event["occurred_at"], utc_now(),
            event["source"], event["source_id"], event["severity"], event["agent_id"], event["instance_id"],
            event["correlation_id"], event["causation_id"], event["actor_type"], event["actor_id"],
            json.dumps(event["data"], sort_keys=True, separators=(",", ":")),
        )
        placeholders = ",".join([ph] * len(columns))
        try:
            with self.backend.transaction() as connection:
                session = AlertSession(self.backend, connection)
                try:
                    session.execute(
                        f"INSERT INTO universal_events ({','.join(columns)}) VALUES ({placeholders})",
                        values,
                    )
                finally:
                    session.close()
        except Exception:
            existing = self.get(event["event_id"])
            if existing is not None:
                return {"event": existing, "created": False}
            raise
        stored = self.get(event["event_id"])
        return {"event": stored or event, "created": True}

    def _instance_owned_by(self, agent_id: str, instance_id: str) -> bool:
        ph = self._ph
        with self.backend.connect() as connection:
            session = AlertSession(self.backend, connection)
            try:
                row = session.execute(
                    f"SELECT id FROM instances WHERE id={ph} AND agent_id={ph}",
                    (instance_id, agent_id),
                ).fetchone()
                return row is not None
            finally:
                session.close()

    @contextmanager
    def _event_write_session(self, session):
        if session is not None:
            yield session
            return
        with self.backend.transaction() as connection:
            current = AlertSession(self.backend, connection)
            try:
                yield current
            finally:
                current.close()

    def publish_batch(self, raw_events: Iterable[Mapping[str, Any]], *, session=None) -> int:
        """Persist Controller events, optionally in the caller's transaction."""
        return self._insert_events_idempotent(
            (normalize_event(raw) for raw in raw_events), session=session
        )

    def _insert_events_idempotent(self, events: Iterable[Mapping[str, Any]], *, session=None) -> int:
        values = list(events)
        if not values:
            return 0

        ph = self._ph
        columns = (
            "event_id", "schema_version", "event_type", "occurred_at", "received_at",
            "source", "source_id", "severity", "agent_id", "instance_id",
            "correlation_id", "causation_id", "actor_type", "actor_id", "data_json",
        )
        placeholders = ",".join([ph] * len(columns))
        if self.backend.name == "sqlite":
            insert_prefix = "INSERT OR IGNORE"
            insert_suffix = ""
        elif self.backend.name == "postgresql":
            insert_prefix = "INSERT"
            insert_suffix = " ON CONFLICT(event_id) DO NOTHING"
        elif self.backend.name == "mysql":
            insert_prefix = "INSERT IGNORE"
            insert_suffix = ""
        else:
            raise RuntimeError(f"unsupported database backend: {self.backend.name}")

        sql = (
            f"{insert_prefix} INTO universal_events ({','.join(columns)}) "
            f"VALUES ({placeholders}){insert_suffix}"
        )
        received_at = utc_now()
        created = 0
        with self._event_write_session(session) as writer:
            for event in values:
                cursor = writer.execute(sql, (
                    event["event_id"], event["schema_version"], event["event_type"],
                    event["occurred_at"], received_at, event["source"], event["source_id"],
                    event["severity"], event["agent_id"], event["instance_id"],
                    event["correlation_id"], event["causation_id"], event["actor_type"],
                    event["actor_id"],
                    json.dumps(event["data"], sort_keys=True, separators=(",", ":")),
                ))
                rowcount = getattr(cursor, "rowcount", None)
                if rowcount is None or int(rowcount) < 0:
                    created += 1
                else:
                    created += int(rowcount)
        return created

    def ingest_agent_events(
        self,
        authenticated_agent_id: str,
        raw_events: Iterable[Mapping[str, Any]],
        *,
        max_events: int = 500,
    ) -> dict[str, Any]:
        agent_id = str(authenticated_agent_id or "").strip()
        if not agent_id:
            raise PermissionError("authenticated Agent identity required")

        accepted_ids: list[str] = []
        rejected = 0
        ownership_cache: dict[str, bool] = {}
        accepted_events: list[dict[str, Any]] = []
        for index, raw in enumerate(raw_events):
            if index >= max(1, min(int(max_events), 1000)):
                break
            try:
                event = runtime_event_to_universal(raw, authenticated_agent_id=agent_id)
                instance_id = event.get("instance_id")
                if instance_id:
                    instance_key = str(instance_id)
                    owned = ownership_cache.get(instance_key)
                    if owned is None:
                        owned = self._instance_owned_by(agent_id, instance_key)
                        ownership_cache[instance_key] = owned
                    if not owned:
                        raise EventValidationError("runtime event instance ownership mismatch")
                accepted_events.append(event)
                accepted_ids.append(str(event["event_id"]))
            except (EventValidationError, TypeError, ValueError):
                rejected += 1

        created = self._insert_events_idempotent(accepted_events)
        return {
            "accepted_event_ids": accepted_ids,
            "accepted": len(accepted_ids),
            "created": created,
            "rejected": rejected,
        }

    def count_event_types_before(
        self,
        event_types: Iterable[str],
        *,
        before: str,
    ) -> int:
        normalized = tuple(
            dict.fromkeys(
                str(value or "").strip().upper()
                for value in event_types
                if str(value or "").strip()
            )
        )
        cutoff = str(before or "").strip()
        if not normalized:
            return 0
        if not cutoff:
            raise ValueError("before is required")
        ph = self._ph
        placeholders = ",".join([ph] * len(normalized))
        params = (*normalized, cutoff)
        with self.backend.connect() as connection:
            session = AlertSession(self.backend, connection)
            try:
                row = session.execute(
                    f"SELECT COUNT(*) AS total FROM universal_events "
                    f"WHERE event_type IN ({placeholders}) AND occurred_at < {ph}",
                    params,
                ).fetchone()
                if row is None:
                    return 0
                value = dict(row)
                return int(value.get("total") or 0)
            finally:
                session.close()

    def prune_event_types_before(
        self,
        event_types: Iterable[str],
        *,
        before: str,
        apply: bool = False,
    ) -> dict[str, Any]:
        normalized = tuple(
            dict.fromkeys(
                str(value or "").strip().upper()
                for value in event_types
                if str(value or "").strip()
            )
        )
        cutoff = str(before or "").strip()
        matched = self.count_event_types_before(normalized, before=cutoff)
        deleted = 0
        if apply and matched:
            ph = self._ph
            placeholders = ",".join([ph] * len(normalized))
            params = (*normalized, cutoff)
            with self.backend.transaction() as connection:
                session = AlertSession(self.backend, connection)
                try:
                    session.execute(
                        f"DELETE FROM universal_events "
                        f"WHERE event_type IN ({placeholders}) AND occurred_at < {ph}",
                        params,
                    )
                    deleted = matched
                finally:
                    session.close()
        return {
            "event_types": list(normalized),
            "before": cutoff,
            "matched": matched,
            "deleted": deleted,
            "applied": bool(apply),
        }

    def list_yarax_scans(
        self,
        *,
        limit: int = 100,
        agent_id: str | None = None,
        instance_id: str | None = None,
    ) -> list[dict[str, Any]]:
        ph = self._ph
        clauses = [f"event_type IN ({ph},{ph},{ph})"]
        params: list[Any] = ["YARAX_SCAN_STARTED", "YARAX_SCAN_COMPLETED", "YARAX_SCAN_FAILED"]
        if agent_id:
            clauses.append(f"agent_id={ph}")
            params.append(agent_id)
        if instance_id:
            clauses.append(f"instance_id={ph}")
            params.append(instance_id)
        bounded = max(1, min(int(limit), 1000))
        params.append(bounded)
        with self.backend.connect() as connection:
            session = AlertSession(self.backend, connection)
            try:
                rows = session.execute(
                    f"SELECT * FROM universal_events WHERE {' AND '.join(clauses)} "
                    f"ORDER BY occurred_at DESC,event_id DESC LIMIT {ph}",
                    tuple(params),
                ).fetchall()
                return [self._row_to_event(row) for row in rows]
            finally:
                session.close()

    def list_events(
        self,
        *,
        limit: int = 100,
        event_type: str | None = None,
        agent_id: str | None = None,
        instance_id: str | None = None,
        severity: str | None = None,
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        ph = self._ph
        clauses: list[str] = []
        params: list[Any] = []
        filters = {
            "event_type": event_type.upper() if event_type else None,
            "agent_id": agent_id,
            "instance_id": instance_id,
            "severity": severity.lower() if severity else None,
            "correlation_id": correlation_id,
        }
        for column, value in filters.items():
            if value is None:
                continue
            clauses.append(f"{column}={ph}")
            params.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        bounded = max(1, min(int(limit), 1000))
        params.append(bounded)
        with self.backend.connect() as connection:
            session = AlertSession(self.backend, connection)
            try:
                rows = session.execute(
                    f"SELECT * FROM universal_events{where} ORDER BY occurred_at DESC,event_id DESC LIMIT {ph}",
                    tuple(params),
                ).fetchall()
                return [self._row_to_event(row) for row in rows]
            finally:
                session.close()
