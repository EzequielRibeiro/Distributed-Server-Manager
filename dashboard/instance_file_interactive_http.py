"""Authenticated pull/wake routes for the explicitly allowlisted file pilot."""
from __future__ import annotations

import json

from agent_pairing_repository import AgentCredentialInvalid, AgentPairingRepository
from alert_repository import AlertSession, dialect_for_backend
from game_uptime_controller_http_inflight import track_controller_agent_mutation
from game_uptime_maintenance_hold import observe as observe_hold
from instance_file_interactive_exchange import exchange
from instance_file_interactive_policy import remote_pilot_agent
from instance_file_repository import InstanceFileRepository
from instance_file_wake import FileWakeBusy, file_waiter

WAKE_PATH = "/api/agent/files/v1/wake"
EXCHANGE_PATH = "/api/agent/files/v1/exchange"
WAKE_SECONDS = 8.0


def _admitted():
    try:
        state = observe_hold()
        return isinstance(state, dict) and state.get("active") is False
    except Exception:
        return False


def _blocked():
    return 423, {"error": "controller_maintenance_hold_active"}


def _authenticate(backend, headers, payload, *, readonly):
    if not isinstance(payload, dict):
        raise ValueError("invalid request")
    fingerprint = str(headers.get("X-Capivara-Agent-Fingerprint", "")).strip()
    if not fingerprint:
        raise AgentCredentialInvalid("missing fingerprint")
    repository = AgentPairingRepository(backend)
    verify = repository.authenticate_readonly if readonly else repository.authenticate
    identity = verify(
        credential_id=str(headers.get("X-Capivara-Agent-Credential", "")).strip(),
        credential_secret=str(headers.get("X-Capivara-Agent-Secret", "")).strip(),
        fingerprint=fingerprint,
    )
    agent_id = str(identity["agent_id"])
    if str(identity.get("status", "")).lower() != "active" or not remote_pilot_agent(agent_id):
        raise LookupError("interactive exchange not enabled")
    # Match the host bound by normal heartbeat without changing it. The
    # unbound Windows legacy case still requires its permanent fingerprint.
    ph = dialect_for_backend(backend).placeholder
    with backend.connect() as connection:
        session = AlertSession(backend, connection)
        try:
            row = session.execute(
                "SELECT a.metadata_json,ari.os_name FROM agents a "
                "LEFT JOIN agent_runtime_inventory ari ON a.id=ari.agent_id "
                f"WHERE a.id={ph}", (agent_id,),
            ).fetchone()
        finally:
            session.close()
    if row is None:
        raise AgentCredentialInvalid("Agent not found")
    raw = row["metadata_json"]
    metadata = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    if not isinstance(metadata, dict):
        raise AgentCredentialInvalid("invalid host identity state")
    expected = metadata.get("capivara_host_identity_v1")
    presented = payload.get("host_identity")
    if expected:
        if not isinstance(presented, str) or presented != expected:
            raise AgentCredentialInvalid("host identity mismatch")
    elif presented is not None or str(row["os_name"]).lower() != "windows":
        raise AgentCredentialInvalid("normal heartbeat must bind host identity first")
    return agent_id


def _error(exc):
    if isinstance(exc, AgentCredentialInvalid):
        return 401, {"error": "agent_authentication_failed"}
    if isinstance(exc, FileWakeBusy):
        return 409, {"error": "file_wake_busy"}
    if isinstance(exc, LookupError):
        return 404, {"error": "interactive_file_unavailable"}
    if isinstance(exc, PermissionError):
        return 403, {"error": "interactive_file_forbidden"}
    if isinstance(exc, (TypeError, ValueError)):
        return 400, {"error": "interactive_file_invalid_request"}
    return 503, {"error": "interactive_file_unavailable"}


def dispatch_file_wake(payload, *, headers, backend):
    # Pure wake hint: no delivery, no credential writes, no positive fence ACK.
    if not _admitted():
        return _blocked()
    try:
        if (not isinstance(payload, dict) or type(payload.get("version")) is not int
                or payload["version"] != 1 or set(payload) - {"version", "host_identity"}):
            raise ValueError("invalid wake")
        agent_id = _authenticate(backend, headers, payload, readonly=True)
        repository = InstanceFileRepository(backend)
        # Register before checking the queue, eliminating lost in-process hints
        # between the initial read and waiting. Timeout recovers cross-process
        # notification loss; no SQL transaction stays open during the wait.
        with file_waiter(agent_id) as event:
            ready = repository.interactive_work_ready(agent_id)
            if not ready:
                event.wait(WAKE_SECONDS)
                ready = repository.interactive_work_ready(agent_id)
        if not _admitted():
            return _blocked()
        return 200, {"version": 1, "ready": ready}
    except Exception as exc:
        return _error(exc)


@track_controller_agent_mutation("file_interactive")
def dispatch_file_exchange(payload, *, headers, backend):
    if not _admitted():
        return _blocked()
    try:
        agent_id = _authenticate(backend, headers, payload, readonly=False)
        body = {key: value for key, value in payload.items() if key != "host_identity"}
        return 200, exchange(backend, authenticated_agent_id=agent_id, payload=body)
    except Exception as exc:
        return _error(exc)
