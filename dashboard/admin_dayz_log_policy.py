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


REMOTE_PATH = "/api/admin/instance/log-retention/preview"
REMOTE_ACTION = "log_retention_preview"


def queue_remote_preview(*, user, repo, operations, instance_id, payload):
    context = _authorize(user, repo, instance_id)
    if not isinstance(payload, dict) or set(payload) != {"instance_id", "policy", "investigation_holds", "proposal_sha256"}:
        raise ValueError("reviewed proposal required")
    reviewed = prepare_proposal(user=user, repo=repo, instance_id=instance_id,
        payload={k: payload[k] for k in ("instance_id", "policy", "investigation_holds")})
    if payload["proposal_sha256"] != reviewed["proposal_sha256"]:
        raise ValueError("proposal changed; prepare again")
    queued = operations.enqueue(agent_id=str(context["agent_id"]), instance_id=instance_id,
        action=REMOTE_ACTION, requested_by=str(user.get("username") or "admin"),
        payload={"proposal": reviewed["proposal"], "proposal_sha256": reviewed["proposal_sha256"]})
    return {"operation_id": queued["operation_id"], "status": queued["status"],
            "proposal_sha256": reviewed["proposal_sha256"], "execution_authorized": False}


def remote_preview_status(*, user, repo, operations, instance_id, operation_id):
    context = _authorize(user, repo, instance_id)
    if operation_id is None or operation_id == "":
        row = operations.latest_admin_preview(str(context["agent_id"]), instance_id)
        if row is None:
            return {"status": "not_requested", "operation_id": None, "execution_authorized": False}
        operation_id = row["operation_id"]
    else:
        if not isinstance(operation_id, str) or not re.fullmatch(r"dayz-op-[0-9a-f]{32}", operation_id):
            raise ValueError("invalid operation ID")
        row = operations.snapshot(operation_id)
    if (row.get("instance_id") != instance_id or row.get("action") != REMOTE_ACTION
            or row.get("agent_id") != context["agent_id"]):
        raise PermissionError("preview operation identity mismatch")
    digest = (row.get("payload") or {}).get("proposal_sha256")
    result = {"operation_id": operation_id, "status": row["status"],
              "proposal_sha256": digest, "execution_authorized": False}
    if row["status"] == "completed":
        envelope = row.get("result") or {}
        body = envelope.get("result")
        if (not isinstance(body, dict) or envelope.get("action") != REMOTE_ACTION
                or envelope.get("operation_id") != operation_id or envelope.get("instance_id") != instance_id
                or body.get("mode") != "dry_run" or body.get("proposal_sha256") != digest
                or any(body.get(k) is not False for k in ("policy_persisted", "stored_policy_checked",
                                                         "closure_proven", "execution_authorized"))):
            raise ValueError("unverified Agent preview")
        receipt = body.get("retention")
        if (not isinstance(receipt, dict) or receipt.get("mode") != "dry_run"
                or receipt.get("execution_authorized") is not False
                or type(receipt.get("candidate_count")) is not int or receipt["candidate_count"] != 0
                or type(receipt.get("candidate_bytes")) is not int or receipt["candidate_bytes"] != 0):
            raise ValueError("unverified retention receipt")
        counters = ("observed_at_ns", "matched_entries", "ignored_entries")
        if any(type(receipt.get(k)) is not int or receipt[k] < 0 for k in counters):
            raise ValueError("invalid retention counters")
        reasons = receipt.get("protected_by_reason")
        allowed = {"investigation_hold", "administrative_log_protected", "future_timestamp", "closure_unproven"}
        if not isinstance(reasons, dict) or set(reasons) - allowed:
            raise ValueError("invalid protection reasons")
        for bucket in reasons.values():
            if not isinstance(bucket, dict) or set(bucket) != {"count", "bytes"} or any(type(n) is not int or n < 0 for n in bucket.values()):
                raise ValueError("invalid protection counters")
        if sum(b["count"] for b in reasons.values()) != receipt["matched_entries"]:
            raise ValueError("inconsistent protection counters")
        result["retention"] = {k: receipt[k] for k in counters}
        result["retention"].update({"candidate_count": 0, "candidate_bytes": 0, "protected_by_reason": reasons})
        result["stored_policy_checked"] = False
        result["closure_proven"] = False
    elif row["status"] == "failed":
        result["message"] = ("Prévia expirada; prepare uma nova proposta." if row.get("last_error") == "preview_expired"
                             else "Agent preview failed or is unsupported; inspect Agent version and access.")
    return result
