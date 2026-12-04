"""Game-specific protected content projection policy for generic runtime consumers.

The materializer and lifecycle orchestrator consume the same policy and mount
contract; the provider-specific implementation stays outside both.
"""
from __future__ import annotations

from typing import Any
from dayz_mod_projection import (
    ProjectionUnavailable,
    is_dayz,
    mount_entries,
    workshop_aliases,
)


def requires_privileged_runtime_projection(spec: dict[str, Any]) -> bool:
    return is_dayz(spec)


def runtime_projection_requires_inactive(spec: dict[str, Any]) -> bool:
    return bool(workshop_aliases(spec))


__all__ = [
    "ProjectionUnavailable",
    "mount_entries",
    "requires_privileged_runtime_projection",
    "runtime_projection_requires_inactive",
]
