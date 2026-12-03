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
RESOURCE_CATEGORIES = {
    "backup-archives", "restore-operations", "staging-workspaces", "operational-results",
    "shared-game-data", "private-instances", "workshop-mods", "dlc", "rollback-trees",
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
    resources = {}
    raw_resources = raw.get("resources", [])
    if not isinstance(raw_resources, list) or len(raw_resources) > len(RESOURCE_CATEGORIES):
        return None
    for resource in raw_resources:
        if not isinstance(resource, dict):
            return None
        name, state = resource.get("resource"), resource.get("status")
        if not isinstance(name, str) or name not in RESOURCE_CATEGORIES or state not in (
                "unknown", "metadata_observed", "divergent"):
            return None
        coverage = resource.get("coverage")
        if coverage not in ("root_metadata", "unverified") or (coverage == "unverified" and state != "unknown"):
            return None
        resources[name] = {"resource": name, "status": state, "coverage": coverage,
                           "observed": _metadata(resource.get("observed")),
                           "expected": _metadata(resource.get("expected"))}
    interval = raw.get("audit_interval_minutes")
    return {"policy_version": 1, "scope": scope, "status": status,
            "complete": complete, "observed_at": observed.isoformat(),
            "audit_interval_minutes": interval if type(interval) is int and 5 <= interval <= 1440 else 60,
            "findings": list(findings.values()), "validated_repairs": validated, "resources": list(resources.values())}


def observed_too_soon(previous, candidate):
    try:
        return _timestamp(candidate) - _timestamp(previous) < timedelta(minutes=5)
    except ValueError:
        return False


def _command_live(command, now):
    try:
        return command.get("status") == "queued" and _timestamp(command["expires_at"]) > now
    except (KeyError, ValueError):
        return False


def request_permission_audit(backend, user, agent_id, request_id):
    if not user or str(user.get("role", "")).lower() != "admin":
        raise PermissionError("administrator access required")
    actor = str(user.get("id") or user.get("username") or "").strip()
    if not actor or not isinstance(agent_id, str) or not 0 < len(agent_id) <= 191:
        raise ValueError("actor and Agent identity required")
    if not isinstance(request_id, str) or str(uuid.UUID(request_id)) != request_id:
        raise ValueError("canonical audit request ID required")
    now = datetime.now(timezone.utc)
    ph = dialect_for_backend(backend).placeholder
    with backend.transaction() as connection:
        session = AlertSession(backend, connection)
        try:
            session.execute(f"UPDATE agents SET metadata_json=metadata_json WHERE id={ph}", (agent_id,))
            row = session.execute(f"SELECT metadata_json FROM agents WHERE id={ph}", (agent_id,)).fetchone()
            if row is None:
                raise LookupError("Agent not found")
            metadata = _object(row["metadata_json"])
            history = metadata.get("permission_audits", [])
            for command in history:
                if command["id"] == request_id or _command_live(command, now):
                    return command
            if metadata.get("permission_reporting_supported") is not True:
                raise ValueError("Agent has no compatible permission policy report")
            command = {"id": request_id, "actor": actor[:191], "status": "queued",
                       "requested_at": now.isoformat(),
                       "expires_at": (now + timedelta(minutes=15)).isoformat()}
            metadata["permission_audits"] = [command, *history[:19]]
            session.execute(f"UPDATE agents SET metadata_json={ph} WHERE id={ph}",
                            (json.dumps(metadata, separators=(",", ":")), agent_id))
            return command
        finally:
            session.close()


def pending_permission_audit(backend, agent_id):
    ph = dialect_for_backend(backend).placeholder
    with backend.connect() as connection:
        session = AlertSession(backend, connection)
        try:
            row = session.execute(f"SELECT metadata_json FROM agents WHERE id={ph}", (agent_id,)).fetchone()
        finally:
            session.close()
    if row is not None:
        now = datetime.now(timezone.utc)
        for command in _object(row["metadata_json"]).get("permission_audits", []):
            if _command_live(command, now):
                return {"action": "audit", "id": command["id"], "agent_id": agent_id}
    return None


def _permission_events(agent_id, report):
    # Only the Controller constructs actionable events. Direct Agent event
    # ingestion rewrites the source to agent.runtime.
    entries = [("DIVERGENCE", finding) for finding in report["findings"]]
    entries.extend(("RECOVERY", {"code": "backup_lock_identity_mismatch",
                                 "resource": resource, "priority": "P3"})
                   for resource in report["validated_repairs"])
    events = []
    for action, finding in entries:
        identity = json.dumps([agent_id, report["scope"], report["observed_at"],
                               action, finding["code"], finding["resource"]])
        events.append({"event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "dsm:permissions:" + identity)),
                      "event_type": "PERMISSION_POLICY_" + action, "source": "controller.permissions",
                      "agent_id": agent_id,
                      "severity": {"P0": "critical", "P3": "info"}.get(finding["priority"], "warning"),
                      "occurred_at": report["observed_at"],
                      "data": {"policy_version": 1, "scope": report["scope"], **finding}})
    return events


def record_permission_report(backend, agent_id, raw, *, command_id=None):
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
            now = datetime.now(timezone.utc)
            matched = next((entry for entry in metadata.get("permission_audits", [])
                            if entry["id"] == command_id and _command_live(entry, now)
                            and _timestamp(report["observed_at"]) >=
                            _timestamp(entry["requested_at"]) - timedelta(minutes=2)), None)
            if isinstance(seen, str) and (seen >= report["observed_at"] or (
                    matched is None and observed_too_soon(seen, report["observed_at"]))):
                return False
            if matched is not None:
                matched.update(status="completed", completed_at=now.isoformat(),
                               result=report["status"], observed_at=report["observed_at"])
            scheduled = not isinstance(seen, str) or not observed_too_soon(
                previous.get("alert_observed_at", seen), report["observed_at"])
            report["alert_observed_at"] = report["observed_at"] if scheduled else previous.get("alert_observed_at", seen)
            history = {(f["code"], f["resource"]): f for f in previous.get("findings", [])
                       if isinstance(f, dict) and "code" in f and "resource" in f}
            report["validated_repairs"] = [
                resource for resource in report["validated_repairs"]
                if previous.get("scope") == report["scope"]
                and ("backup_lock_identity_mismatch", resource) in history
            ]
            for finding in report["findings"]:
                prior = history.get((finding["code"], finding["resource"]), {})
                finding["first_observed_at"] = prior.get("first_observed_at") or report["observed_at"]
                finding["occurrences"] = max(1, int(prior.get("occurrences") or 0) + int(scheduled))
            metadata["permission_integrity"] = report
            metadata["permission_reporting_supported"] = True
            if scheduled or report["validated_repairs"]:
                UniversalEventRepository(backend).publish_batch(
                    _permission_events(agent_id, report), session=session
                )
            session.execute(f"UPDATE agents SET metadata_json={ph} WHERE id={ph}",
                            (json.dumps(metadata, separators=(",", ":")), agent_id))
        finally:
            session.close()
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
        history = [dict(item) for item in metadata.get("permission_audits", [])]
        for item in history:
            if item["status"] == "queued" and not _command_live(item, now):
                item["status"] = "expired"
        agents.append({"id": row["id"], "name": row["name"], "status": status, "report": report or None,
                       "audit_history": history})
    counts = Counter(row["status"] for row in agents)
    return {"agents": agents, "totals": {"agents": len(agents), **counts},
            "critical": sum(f["priority"] == "P0" for row in agents if row["status"] == "divergent"
                            for f in row["report"]["findings"])}
