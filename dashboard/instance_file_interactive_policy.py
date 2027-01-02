"""Explicit pilot policy. Empty allowlist means no remote fast lane."""
from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_AGENT_ID = re.compile(r"[A-Za-z0-9._-]{1,191}")


def pilot_agent(agent_id, *, environment=None):
    env = os.environ if environment is None else environment
    entries = [part.strip() for part in env.get("DSM_FILE_INTERACTIVE_REMOTE_AGENTS", "").split(",") if part.strip()]
    return bool(entries) and all(_AGENT_ID.fullmatch(part) for part in entries) and agent_id in entries


def remote_pilot_agent(agent_id, *, root=ROOT, environment=None):
    """Never expose the local Hybrid executor through the remote fast lane."""
    if not pilot_agent(agent_id, environment=environment):
        return False
    path = Path(root) / "config" / "agent.conf"
    try:
        if not path.is_file():
            return not path.exists()
        values = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.fullmatch(r'\s*(DSM_NODE_ROLE|AGENT_ID)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^#\s]*))\s*', line)
            if match:
                key = match[1]
                if key in values:
                    return False
                values[key] = next(item for item in match.groups()[1:] if item is not None)
            elif re.match(r"\s*(DSM_NODE_ROLE|AGENT_ID)\s*=", line):
                return False
        role = values.get("DSM_NODE_ROLE", "").lower()
        if role == "hybrid":
            return bool(values.get("AGENT_ID")) and values["AGENT_ID"] != agent_id
        return role in {"controller", "standalone", "agent"}
    except (OSError, UnicodeError):
        return False
