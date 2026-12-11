"""Unprivileged remote retention observation, not a policy store or executor."""
from pathlib import Path
import time

from dayz_log_policy_store import _validate_proposal, proposal_hash
from dayz_log_diagnostics import preview_retention

ACTION = "log_retention_preview"


def remote_preview(config, record, instance_id, command):
    agent = str(config.get("agent_id") or "")
    if (not agent or command.get("agent_id") != agent or record.get("agent_id") != agent
            or record.get("instance_id") != instance_id or command.get("instance_id") != instance_id):
        raise PermissionError("preview identity mismatch")
    if str(record.get("game_id") or "").lower() != "dayz" or command.get("action") != ACTION:
        raise ValueError("unsupported preview")
    payload = command.get("payload")
    if not isinstance(payload, dict) or set(payload) != {"proposal", "proposal_sha256"}:
        raise ValueError("invalid preview payload")
    proposal = _validate_proposal(payload["proposal"], instance_id)
    digest = proposal_hash(proposal)
    if payload["proposal_sha256"] != digest:
        raise ValueError("proposal digest mismatch")
    root = Path(str(record.get("instance_state_root") or ""))
    if not root.is_absolute() or root != Path(str(record.get("files_root") or "")) or root.resolve() != root:
        raise ValueError("inconsistent private DayZ root")
    overrides = {kind: (values["days"], values["count"]) for kind, values in proposal["policy"].items()}
    try:
        receipt = preview_retention(root, now_ns=time.time_ns(), overrides=overrides,
                                    investigation_holds=proposal["investigation_holds"])
    except OSError as exc:
        raise RuntimeError("profiles unavailable to the unprivileged Agent") from exc
    if receipt["execution_authorized"] is not False or receipt["candidate_count"] != 0 or receipt["candidate_bytes"] != 0:
        raise ValueError("unsafe dry-run receipt")
    return {"mode": "dry_run", "proposal_sha256": digest, "policy_persisted": False,
            "stored_policy_checked": False, "closure_proven": False,
            "execution_authorized": False, "retention": receipt}
