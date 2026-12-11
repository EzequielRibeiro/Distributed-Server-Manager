"""Bridge authenticated DayZ operations to the optional enrolled local socket."""
from datetime import datetime, timezone
import re
from dayz_log_policy_transport import request_policy
from dayz_log_policy_store import _validate_proposal, proposal_hash

POLICY_CONTRACT = 1

ACTIONS = {"log_policy_show":"show", "log_policy_save":"save", "log_policy_audit_show":"audit-show"}


def handle_policy(config, record, instance_id, command, *, send=None, now=None):
    agent = str(config.get("agent_id") or "")
    if (not agent or record.get("agent_id") != agent or command.get("agent_id") != agent
            or record.get("instance_id") != instance_id or command.get("instance_id") != instance_id
            or str(record.get("game_id") or "").lower() != "dayz"):
        raise PermissionError("policy command identity mismatch")
    action = ACTIONS.get(command.get("action"))
    oid = command.get("operation_id")
    if not action or not isinstance(oid,str) or not re.fullmatch(r"dayz-op-[0-9a-f]{32}",oid):
        raise ValueError("invalid policy command")
    payload = command.get("payload")
    if not isinstance(payload,dict):
        raise ValueError("invalid policy payload")
    if action == "save":
        if set(payload) != {"proposal","proposal_sha256","expected","confirm"}:
            raise ValueError("invalid policy save fields")
        if payload["confirm"] != instance_id:
            raise ValueError("instance confirmation mismatch")
        proposal = _validate_proposal(payload["proposal"],instance_id)
        if proposal_hash(proposal) != payload["proposal_sha256"]:
            raise ValueError("reviewed proposal digest mismatch")
        expected=payload["expected"]
        if expected != "absent" and (not isinstance(expected,str) or not re.fullmatch(r"[0-9a-f]{64}",expected)):
            raise ValueError("invalid expected revision")
        due=datetime.fromisoformat(str(command.get("scheduled_at")).replace("Z","+00:00"))
        current=now if now is not None else datetime.now(timezone.utc)
        if due.tzinfo is None or not 0 <= (current-due).total_seconds() <= 300:
            raise ValueError("policy save delivery expired; consult stored revision")
    elif payload:
        raise ValueError("read operation does not accept fields")
    request={"schema_version":1,"agent_id":agent,"instance_id":instance_id,
             "request_id":oid,"action":action,**payload}
    return (send or request_policy)(request)
