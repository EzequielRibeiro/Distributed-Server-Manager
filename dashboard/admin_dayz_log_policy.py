"""Administrative proposal preparation only; no Agent calls or filesystem writes."""
from __future__ import annotations

import hashlib
import json
import re
import shlex

DEFAULTS = {"log": (7, 100), "rpt": (7, 50), "adm": (30, None), "mdmp": (3, 5)}
PATH = "/api/admin/instance/log-retention/proposal"


def _identity(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}", value) or value in {".", ".."}:
        raise ValueError("invalid instance identity")
    return value


def _authorize(user, repo, instance_id):
    # Intentionally restricted to global administrators, not Customer or scoped Controller.
    if not isinstance(user, dict) or user.get("role") != "admin":
        raise PermissionError("administrator session required")
    instance_id = _identity(instance_id)
    record = repo.instance_context(instance_id)
    if str(record.get("game_id") or "").lower() != "dayz":
        raise ValueError("log policy proposal currently supports DayZ")
    if not record.get("agent_id"):
        raise ValueError("instance has no assigned Agent")
    return record


def prepare_proposal(*, user, repo, instance_id, payload=None):
    _authorize(user, repo, instance_id)
    if payload is None:
        policy = {k: {"days": d, "count": c} for k, (d, c) in DEFAULTS.items()}
        holds = []
    else:
        if not isinstance(payload, dict) or set(payload) != {"instance_id", "policy", "investigation_holds"} or payload["instance_id"] != instance_id:
            raise ValueError("invalid proposal payload")
        policy = payload["policy"]
        holds = payload["investigation_holds"]
    if not isinstance(policy, dict) or set(policy) != set(DEFAULTS):
        raise ValueError("complete retention policy required")
    for kind, value in policy.items():
        if not isinstance(value, dict) or set(value) != {"days", "count"}:
            raise ValueError("invalid policy fields")
        days, count = value["days"], value["count"]
        if type(days) is not int or not 1 <= days <= 3650:
            raise ValueError("invalid retention days")
        if kind == "adm":
            if count is not None:
                raise ValueError("ADM count ceiling is prohibited")
        elif type(count) is not int or not 1 <= count <= 50000:
            raise ValueError("invalid retention count")
    if not isinstance(holds, list) or len(holds) > 256 or any(
        not isinstance(name, str) or not name or name in {".", ".."} or "/" in name or "\\" in name
        or len(name.encode("utf-8")) > 255 or any(ord(c) < 32 or ord(c) == 127 for c in name)
        for name in holds
    ):
        raise ValueError("invalid investigation holds")
    holds = sorted(set(holds))
    proposal = {"instance_id": instance_id, "policy": policy,
                "investigation_holds": holds, "administrative_logs_protected": True}
    digest = hashlib.sha256(json.dumps(proposal, ensure_ascii=True, sort_keys=True,
                                       separators=(",", ":")).encode("ascii")).hexdigest()
    args = ["sudo", "cap", "agent", "instance", "log-retention-preview", instance_id]
    for kind in sorted(policy):
        args.extend(["--" + kind + "-days", str(policy[kind]["days"])])
        if kind != "adm":
            args.extend(["--" + kind + "-count", str(policy[kind]["count"])])
    for name in holds:
        # Equals form allows a filename beginning with '-' without option injection.
        args.append("--hold=" + name)
    args.append("--json")
    return {"proposal": proposal, "proposal_sha256": digest, "mode": "proposal_only",
            "local_preview_command": shlex.join(args), "inventory_available": False,
            "policy_persisted": False, "remote_execution_available": False,
            "execution_authorized": False, "closure_proven": False}
