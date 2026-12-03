"""Validate Agent permission observations for the authenticated dashboard transport."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import re
import uuid

from alert_repository import AlertSession, dialect_for_backend
from universal_event_repository import UniversalEventRepository

SCOPES = {
    f"{profile}:{scope}"
    for profile in ("hybrid-linux", "standalone-linux")
    for scope in ("legacy-backup-create-locks", "protected-backup-lock")
}
PRIORITIES = {
    "unsafe_backup_lock_inode": "P0",
    "protected_backup_lock_unavailable": "P1",
    "backup_lock_directory_metadata": "P1",
    "backup_lock_identity_mismatch": "P1",
    "unexpected_lock_entry": "P2",
}
RESOURCE = re.compile(r"(?:backup-create-locks(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,190}\.lock)?|(?:standalone|hybrid)-backup\.lock)\Z")


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("invalid permission timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("permission timestamp has no timezone")
    return parsed.astimezone(timezone.utc)


def _metadata(value):
    if not isinstance(value, dict):
        return {}
    result = {key: value[key] for key in ("uid", "gid", "links", "size")
              if type(value.get(key)) is int and 0 <= value[key] <= 2**63 - 1}
    if re.fullmatch(r"[0-7]{4}", str(value.get("mode") or "")):
        result["mode"] = value["mode"]
    return result


def normalize_permission_report(raw, *, now=None):
    if not isinstance(raw, dict) or raw.get("policy_version") != 1:
        return None
    now = now or datetime.now(timezone.utc)
    try:
        observed = _timestamp(raw.get("observed_at"))
    except ValueError:
        return None
    if not now - timedelta(days=2) <= observed <= now + timedelta(minutes=2):
        return None
    scope, status = raw.get("scope"), raw.get("status")
    if not isinstance(scope, str) or scope not in SCOPES or status not in (
            "consistent", "divergent", "unknown"):
        return None
    items = raw.get("findings")
    if not isinstance(items, list) or len(items) > 1025:
        return None
    findings = {}
    for item in items:
        if not isinstance(item, dict):
            return None
        code, resource = item.get("code"), item.get("resource")
        if not isinstance(code, str) or code not in PRIORITIES or not isinstance(resource, str) or not RESOURCE.fullmatch(resource):
            return None
        findings[(code, resource)] = {
            "code": code, "resource": resource, "priority": PRIORITIES[code],
            "observed": _metadata(item.get("observed")), "expected": _metadata(item.get("expected")),
        }
    complete = raw.get("complete") is True
    if (status == "divergent") != bool(findings) or (status == "consistent" and not complete):
        return None
    repairs = raw.get("validated_repairs", [])
    if not isinstance(repairs, list) or len(repairs) > 16:
        return None
    outstanding = {item["resource"] for item in findings.values()}
    validated = sorted({resource for resource in repairs
                        if isinstance(resource, str) and RESOURCE.fullmatch(resource)
                        and resource.startswith("backup-create-locks/") and resource not in outstanding})
    if not complete or not scope.endswith(":legacy-backup-create-locks"):
        validated = []
    interval = raw.get("audit_interval_minutes")
    return {"policy_version": 1, "scope": scope, "status": status,
            "complete": complete, "observed_at": observed.isoformat(),
            "audit_interval_minutes": interval if type(interval) is int and 5 <= interval <= 1440 else 60,
            "findings": list(findings.values()), "validated_repairs": validated}


def observed_too_soon(previous, candidate):
    try:
        return _timestamp(candidate) - _timestamp(previous) < timedelta(minutes=5)
    except ValueError:
        return False


def record_permission_report(backend, agent_id, raw):
    report = normalize_permission_report(raw)
    if report is None:
        return False
    ph = dialect_for_backend(backend).placeholder
    with backend.transaction() as connection:
        session = AlertSession(backend, connection)
        try:
            # Take the row lock before merging into the Agent's shared metadata.
            session.execute(f"UPDATE agents SET metadata_json=metadata_json WHERE id={ph}", (agent_id,))
            row = session.execute(f"SELECT metadata_json FROM agents WHERE id={ph}", (agent_id,)).fetchone()
            if row is None:
                return False
            metadata = _object(row["metadata_json"])
            previous = _object(metadata.get("permission_integrity"))
            seen = previous.get("observed_at")
            if isinstance(seen, str) and observed_too_soon(seen, report["observed_at"]):
                return False
            history = {(f["code"], f["resource"]): f for f in previous.get("findings", [])
                       if isinstance(f, dict) and "code" in f and "resource" in f}
            for finding in report["findings"]:
                prior = history.get((finding["code"], finding["resource"]), {})
                finding["first_observed_at"] = prior.get("first_observed_at") or report["observed_at"]
                finding["occurrences"] = int(prior.get("occurrences") or 0) + 1
            metadata["permission_integrity"] = report
            metadata["permission_reporting_supported"] = True
            session.execute(f"UPDATE agents SET metadata_json={ph} WHERE id={ph}",
                            (json.dumps(metadata, separators=(",", ":")), agent_id))
        finally:
            session.close()
    # Only the Controller constructs actionable events. Direct Agent event
    # ingestion rewrites the source to agent.runtime.
    entries = [("DIVERGENCE", finding) for finding in report["findings"]]
    entries.extend(("RECOVERY", {"code": "backup_lock_identity_mismatch",
                                 "resource": resource, "priority": "P3"})
                   for resource in report["validated_repairs"])
    if entries:
        repo = UniversalEventRepository(backend)
        repo.initialize()
        for action, finding in entries:
            identity = json.dumps([agent_id, report["scope"], report["observed_at"],
                                   action, finding["code"], finding["resource"]])
            repo.publish({"event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "dsm:permissions:" + identity)),
                          "event_type": "PERMISSION_POLICY_" + action, "source": "controller.permissions",
                          "agent_id": agent_id,
                          "severity": {"P0": "critical", "P3": "info"}.get(finding["priority"], "warning"),
                          "occurred_at": report["observed_at"],
                          "data": {"policy_version": 1, "scope": report["scope"], **finding}})
    return True


def _object(raw):
    if isinstance(raw, dict):
        return dict(raw)
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def permission_overview(backend, user, *, now=None):
    if not user or str(user.get("role") or "").lower() not in {"admin", "controller"}:
        raise PermissionError("administrator access required")
    now = now or datetime.now(timezone.utc)
    with backend.connect() as connection:
        session = AlertSession(backend, connection)
        try:
            rows = session.execute(
                "SELECT a.id,a.name,a.status,a.metadata_json,i.health_status,i.last_seen "
                "FROM agents a LEFT JOIN agent_runtime_inventory i ON i.agent_id=a.id "
                "ORDER BY a.name,a.id"
            ).fetchall()
        finally:
            session.close()
    agents = []
    for row in rows:
        metadata = _object(row["metadata_json"])
        report = _object(metadata.get("permission_integrity"))
        status = "unknown"
        if (report and metadata.get("permission_reporting_supported") is True
                and row["status"] == "active" and row["health_status"] == "online"):
            try:
                seen = row["last_seen"]
                # Inventory uses UTC timestamps, including legacy driver values
                # without an explicit suffix.
                since = datetime.fromisoformat(seen) if isinstance(seen, str) else seen
                if since.tzinfo is None:
                    since = since.replace(tzinfo=timezone.utc)
                observed = _timestamp(report["observed_at"])
                horizon = timedelta(minutes=report["audit_interval_minutes"] * 2)
                status = (report["status"] if now - observed <= horizon and
                          now - since <= timedelta(minutes=5) else "stale")
            except (AttributeError, KeyError, TypeError, ValueError):
                status = "unknown"
        agents.append({"id": row["id"], "name": row["name"], "status": status, "report": report or None})
    counts = Counter(row["status"] for row in agents)
    return {"agents": agents, "totals": {"agents": len(agents), **counts},
            "critical": sum(f["priority"] == "P0" for row in agents if row["status"] == "divergent"
                            for f in row["report"]["findings"])}
