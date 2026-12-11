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


POLICY_PATH = "/api/admin/instance/log-retention/policy"
POLICY_ACTIONS = {"show":"log_policy_show","save":"log_policy_save","audit-show":"log_policy_audit_show"}


def queue_policy(*, user, repo, operations, instance_id, payload):
    context=_authorize(user,repo,instance_id)
    if isinstance(payload,dict) and payload.get("action")=="reconcile":
        return reconcile_policy_save(user=user,repo=repo,operations=operations,instance_id=instance_id,payload=payload)
    if not isinstance(payload,dict) or not isinstance(payload.get("action"),str) or payload["action"] not in POLICY_ACTIONS:
        raise ValueError("invalid administrative policy action")
    action=payload["action"]
    fields={"action","instance_id"}
    body={}
    if action=="save":
        fields|={"policy","investigation_holds","proposal_sha256","expected","confirm"}
    if set(payload)!=fields or payload["instance_id"]!=instance_id:
        raise ValueError("invalid policy request fields")
    if action=="save":
        reviewed=prepare_proposal(user=user,repo=repo,instance_id=instance_id,
             payload={k:payload[k] for k in ("instance_id","policy","investigation_holds")})
        expected=payload["expected"]
        if (payload["confirm"]!=instance_id or payload["proposal_sha256"]!=reviewed["proposal_sha256"]
                or (expected!="absent" and (not isinstance(expected,str) or not re.fullmatch(r"[0-9a-f]{64}",expected)))):
            raise ValueError("reviewed digest, revision and instance confirmation required")
        body={"proposal":reviewed["proposal"],"proposal_sha256":reviewed["proposal_sha256"],
              "expected":expected,"confirm":instance_id}
    queued=operations.enqueue(agent_id=str(context["agent_id"]),instance_id=instance_id,
             action=POLICY_ACTIONS[action],requested_by=str(user.get("username") or "admin"),payload=body)
    return {"operation_id":queued["operation_id"],"status":queued["status"],"action":action,
            "execution_authorized":False}


def reconcile_policy_save(*,user,repo,operations,instance_id,payload):
    context=_authorize(user,repo,instance_id)
    if (not isinstance(payload,dict) or set(payload)!={"action","instance_id","save_operation_id","show_operation_id","confirm"}
            or payload["action"]!="reconcile" or payload["instance_id"]!=instance_id or payload["confirm"]!=instance_id
            or any(not isinstance(payload[k],str) or not re.fullmatch(r"dayz-op-[0-9a-f]{32}",payload[k])
                   for k in ("save_operation_id","show_operation_id"))):
        raise ValueError("exact reconciliation identities and instance confirmation required")
    observed=policy_status(user=user,repo=repo,operations=operations,instance_id=instance_id,
                           action="show",operation_id=payload["show_operation_id"])
    if observed["status"]!="completed" or observed.get("policy_persisted") is not True:
        raise ValueError("verified stored policy required")
    return operations.reconcile_policy_save(agent_id=str(context["agent_id"]),instance_id=instance_id,
        save_operation_id=payload["save_operation_id"],show_operation_id=payload["show_operation_id"],
        requested_by=str(user.get("username") or "admin"))


def _checked_policy(value, user, repo, instance_id, agent_id):
    if not isinstance(value,dict) or set(value)!={"schema_version","agent_id","mode","proposal","proposal_sha256","execution_authorized"}:
        raise ValueError("invalid stored policy receipt")
    if (type(value["schema_version"]) is not int or value["schema_version"]!=1 or value["agent_id"]!=agent_id
            or value["mode"]!="dry_run" or value["execution_authorized"] is not False):
        raise ValueError("invalid stored policy identity")
    proposal=value["proposal"]
    if not isinstance(proposal,dict) or set(proposal)!={"instance_id","policy","investigation_holds","administrative_logs_protected"}:
        raise ValueError("invalid stored proposal")
    reviewed=prepare_proposal(user=user,repo=repo,instance_id=instance_id,
         payload={k:proposal[k] for k in ("instance_id","policy","investigation_holds")})
    if reviewed["proposal"]!=proposal or reviewed["proposal_sha256"]!=value["proposal_sha256"] or proposal["administrative_logs_protected"] is not True:
        raise ValueError("stored proposal digest mismatch")
    return value


def policy_status(*, user, repo, operations, instance_id, action, operation_id=None):
    context=_authorize(user,repo,instance_id)
    if action not in POLICY_ACTIONS:
        raise ValueError("invalid policy action")
    agent=str(context["agent_id"])
    if action in {"show","audit-show"}:
        operations.refresh_admin_policy_reads(instance_id)
    if operation_id:
        if not isinstance(operation_id,str) or not re.fullmatch(r"dayz-op-[0-9a-f]{32}",operation_id):
            raise ValueError("invalid operation ID")
        row=operations.snapshot(operation_id)
    else:
        row=operations.latest_admin_policy(agent,instance_id,POLICY_ACTIONS[action])
        if row is None:
            return {"status":"not_requested","action":action,"operation_id":None,"execution_authorized":False}
        operation_id=row["operation_id"]
    if row.get("agent_id")!=agent or row.get("instance_id")!=instance_id or row.get("action")!=POLICY_ACTIONS[action]:
        raise PermissionError("policy operation identity mismatch")
    result={"status":row["status"],"action":action,"operation_id":operation_id,"execution_authorized":False}
    if row["status"]=="reconciled" and action=="save":
        evidence=row.get("result") or {}
        if (evidence.get("operation_id")!=operation_id or evidence.get("instance_id")!=instance_id
                or evidence.get("agent_id")!=agent or evidence.get("original_save_confirmed") is not False
                or evidence.get("execution_authorized") is not False):
            raise ValueError("invalid reconciliation evidence")
        result.update(observed_proposal_sha256=evidence["observed_proposal_sha256"],
                      show_operation_id=evidence["show_operation_id"],original_save_confirmed=False,
                      reconciled_at=evidence["reconciled_at"],
                      message="Revisão desejada observada; recibo original não confirmado.")
        return result
    if row["status"]!="completed":
        if action=="save" and operations.save_needs_reconciliation(row):
            result.update(reconciliation_required=True,proposal_sha256=(row.get("payload") or {}).get("proposal_sha256"),
                          message="Gravação incerta. Após a janela de entrega, solicite uma nova leitura e reconcilie somente a revisão desejada.")
        elif row["status"]=="failed":
            result["message"]=("Consulta expirada ou instância reatribuída; solicite uma nova consulta." if row.get("last_error") in {"policy_read_expired","policy_read_reassigned"} else
                               "Operação não confirmada. Consulte a política armazenada antes de repetir uma gravação.")
        return result
    envelope=row.get("result") or {}
    receipt=envelope.get("result")
    if (not isinstance(receipt,dict) or envelope.get("operation_id")!=operation_id
            or envelope.get("instance_id")!=instance_id or envelope.get("action")!=POLICY_ACTIONS[action]
            or receipt.get("agent_id")!=agent or receipt.get("instance_id")!=instance_id
            or receipt.get("request_id")!=operation_id or receipt.get("action")!=action
            or receipt.get("mode")!="dry_run" or receipt.get("execution_authorized") is not False
            or type(receipt.get("schema_version")) is not int or receipt["schema_version"]!=1):
        raise ValueError("uncorrelated policy receipt")
    if type(receipt.get("policy_persisted")) is not bool:
        raise ValueError("invalid persistence flag")
    if action in {"show","save"}:
        policy=receipt.get("policy")
        revision=receipt.get("proposal_sha256")
        if receipt["policy_persisted"]:
            checked=_checked_policy(policy,user,repo,instance_id,agent)
            if checked["proposal_sha256"]!=revision:
                raise ValueError("policy revision mismatch")
        elif policy is not None or revision!="absent":
            raise ValueError("invalid absent policy receipt")
        if action=="save" and (not receipt["policy_persisted"] or revision!=(row.get("payload") or {}).get("proposal_sha256")):
            raise ValueError("save not confirmed")
        result.update(policy=policy,proposal_sha256=revision,policy_persisted=receipt["policy_persisted"])
    else:
        audit=receipt.get("audit")
        revision=receipt.get("observed_proposal_sha256")
        if (receipt["policy_persisted"] and (not isinstance(revision,str) or not re.fullmatch(r"[0-9a-f]{64}",revision))) or (not receipt["policy_persisted"] and revision!="absent"):
            raise ValueError("invalid audit policy revision")
        matches=receipt.get("audit_matches_observed_policy")
        if type(matches) is not bool:
            raise ValueError("invalid audit match flag")
        if audit is not None:
            if not isinstance(audit,dict) or set(audit)!={"receipt","receipt_sha256"}:
                raise ValueError("invalid audit receipt")
            body=audit["receipt"]
            if (not isinstance(body,dict) or body.get("agent_id")!=agent or body.get("instance_id")!=instance_id
                    or body.get("mode")!="dry_run" or body.get("execution_authorized") is not False
                    or body.get("closure_proven") is not False):
                raise ValueError("invalid audit identity")
            digest=hashlib.sha256(json.dumps(body,ensure_ascii=True,sort_keys=True,separators=(",",":")).encode("ascii")).hexdigest()
            retention=body.get("retention")
            if (audit["receipt_sha256"]!=digest or not isinstance(retention,dict)
                    or retention.get("execution_authorized") is not False
                    or type(retention.get("candidate_count")) is not int or retention["candidate_count"]!=0
                    or type(retention.get("candidate_bytes")) is not int or retention["candidate_bytes"]!=0):
                raise ValueError("invalid audit evidence")
        if matches!=bool(receipt["policy_persisted"] and audit and audit["receipt"].get("proposal_sha256")==revision):
            raise ValueError("audit revision mismatch")
        result.update(audit=audit,observed_proposal_sha256=revision,audit_matches_observed_policy=matches)
    return result
