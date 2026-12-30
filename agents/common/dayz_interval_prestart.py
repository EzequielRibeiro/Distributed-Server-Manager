"""Local pre-start ticket contract for a boot-specific DayZ interval.

Call only in the trusted pre-start execution path before the game starts.
This module does not install a unit hook, authorize a start, or start a process.
The caller supplies the kernel boot ID and systemd INVOCATION_ID from that
execution context, not from a client request.
"""
from datetime import datetime, timezone
import re
from xml.etree import ElementTree as ET

from dayz_messages import MANAGED_TEXT, interval_policy_for_command, native_restart_plan, startup_configuration_sha256


def _valid_id(value):
    return isinstance(value,str) and bool(re.fullmatch(r"[0-9a-f]{32}",value)) and value!="0"*32


def prestart_ticket(record, history, *, boot_id, invocation_id, monotonic_us, created_at):
    """Return evidence only for the exact previously prepared configuration."""
    if (
        not isinstance(record,dict) or not isinstance(history,dict)
        or history.get("status")!="completed"
        or record.get("game_id")!="dayz"
        or record.get("instance_id")!=history.get("instance_id")
        or not record.get("agent_id") or not history.get("command_id")
        or not _valid_id(boot_id) or not _valid_id(invocation_id)
        or type(monotonic_us) is not int or monotonic_us<=0
        or not isinstance(created_at,datetime) or created_at.tzinfo is None
    ):
        raise ValueError("invalid DayZ pre-start execution context")
    receipt=history.get("result") or {}
    typed=interval_policy_for_command({"payload":receipt.get("interval_policy")})
    if (typed is None or "policy_revision" not in typed
        or receipt.get("kind")!="CapivaraDayZNativeRestartPrepared"
        or receipt.get("materialized") is not True
        or receipt.get("deadline_minutes")!=typed["interval_seconds"]//60):
        raise ValueError("DayZ interval preparation is incomplete")
    deadline=typed["interval_seconds"]//60
    plan=native_restart_plan(record,deadline)
    if plan.mission!=receipt.get("mission"):
        raise ValueError("DayZ mission changed")
    fingerprint=startup_configuration_sha256(record,deadline)
    if receipt.get("configuration_sha256")!=fingerprint:
        raise ValueError("DayZ configuration changed after preparation")
    root=ET.parse(plan.messages_path).getroot()
    managed=[item for item in root.findall("message")
             if str(item.findtext("text") or "").strip()==MANAGED_TEXT
             and str(item.findtext("shutdown") or "").strip()=="1"
             and str(item.findtext("deadline") or "").strip()==str(deadline)]
    if root.tag!="messages" or len(managed)!=1:
        raise ValueError("DayZ interval message no longer matches preparation")
    return {"kind":"CapivaraDayZIntervalPreStart","instance_id":record["instance_id"],
            "agent_id":record["agent_id"],"preparation_command_id":history["command_id"],
            "interval_policy":typed,"configuration_sha256":fingerprint,"mission":plan.mission,
            "boot_id":boot_id,"invocation_id":invocation_id,
            "pre_start_monotonic_us":monotonic_us,
            "created_at":created_at.astimezone(timezone.utc).isoformat().replace("+00:00","Z")}
