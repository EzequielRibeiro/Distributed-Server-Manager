#!/usr/bin/env python3
"""DayZ compatibility adapter over the generic native restart queue."""
from __future__ import annotations

from typing import Any

from native_restart_repository import (
    ACTIVE_STATES,
    FINAL_STATES,
    NativeRestartCommandConflict,
    NativeRestartRepository,
)

DayZNativeRestartCommandConflict = NativeRestartCommandConflict


class DayZNativeRestartRepository(NativeRestartRepository):
    """Preserve the DayZ-facing API while storing commands generically."""

    def enqueue(
        self,
        *,
        agent_id: str,
        instance_id: str,
        due_at: Any,
        requested_by: str | None = None,
        interval_seconds: int | None = None,
        policy_revision: int | None = None,
    ) -> dict[str, Any]:
        payload = {"schema_version": 1, "kind": "CapivaraDayZNativeRestart"}
        if interval_seconds is not None:
            if type(interval_seconds) is not int or not 3600 <= interval_seconds <= 604800 or interval_seconds % 60:
                raise ValueError("DayZ interval must be whole minutes between 1 hour and 7 days")
            payload.update(schedule_mode="interval", interval_seconds=interval_seconds)
        if policy_revision is not None:
            if interval_seconds is None or type(policy_revision) is not int or policy_revision < 1:
                raise ValueError("DayZ policy revision requires a valid interval")
            payload["policy_revision"] = policy_revision
        return super().enqueue(
            agent_id=agent_id,
            instance_id=instance_id,
            due_at=due_at,
            strategy="dayz-shutdown-messages",
            payload=payload,
            requested_by=requested_by,
            required_game_id="dayz",
        )


__all__ = [
    "ACTIVE_STATES",
    "DayZNativeRestartCommandConflict",
    "DayZNativeRestartRepository",
    "FINAL_STATES",
]
