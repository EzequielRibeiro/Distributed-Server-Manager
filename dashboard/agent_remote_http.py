#!/usr/bin/env python3
"""HTTP-safe service contract for remote Agent enrollment and heartbeat."""
from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from agent_admin_repository import AgentAdminRepository
from agent_game_data_repository import AgentGameDataRepository, attach_game_update_storage_limits
from agent_heartbeat_api import (
    AgentHostIdentityCollision,
    AgentHostIdentityRequired,
    record_agent_heartbeat,
)
from agent_installation_api import bind_installation_after_enrollment
from agent_instance_provisioning_repository import AgentInstanceProvisioningRepository
from agent_instance_runtime_repository import AgentInstanceRuntimeRepository
from agent_lifecycle_repository import AgentLifecycleRepository
from agent_identity_incident_repository import AgentIdentityIncidentRepository
from agent_link_incident_repository import AgentLinkIncidentRepository
from agent_pairing_api import enroll_remote_agent
from agent_pairing_repository import (
    AgentCredentialInvalid,
    AgentPairingRepository,
    PairingRegistrationConflict,
    PairingTokenConsumed,
    PairingTokenExpired,
    PairingTokenInvalid,
)
from agent_update_repository import AgentUpdateRepository
from agent_uninstall_repository import AgentUninstallRepository
from deleted_backup_vault_repository import DeletedBackupVaultRepository
from instance_backup_clone_repository import InstanceBackupCloneRepository
from instance_provisioning_projection import project_agent_provisioning
from minecraft_recovery_heartbeat_claims import validated_heartbeat_recovery_claims
from minecraft_recovery_event_persistence import persist_recovery_claims
from minecraft_serverpack_heartbeat_recovery_offer import serverpack_recovery_offer
from minecraft_serverpack_authenticated_report_delivery import dispatch_serverpack_report_delivery
from game_uptime_heartbeat_compat import assess_authenticated_probe
from game_uptime_remote_fence_evidence import (
    receipt_for_authenticated_agent, correlate_authenticated_fence_receipts,
    trusted_controller_release_pin_for_receipt,
)
from game_uptime_maintenance_hold import observe as observe_no_drain_hold
from game_uptime_credentialed_replay_admission import (
    commit_authenticated_negative_v2_receipt,
)
from game_uptime_controller_http_inflight import track_controller_agent_mutation

ENROLL_PATH = "/api/agent/enroll"
HEARTBEAT_PATH = "/api/agent/heartbeat"
NO_DRAIN_OBSERVE_PATH = "/api/agent/no-drain/observe"
UNINSTALL_RESULT_PATH = "/api/agent/uninstall/result"
ROOT = Path(__file__).resolve().parents[1]
_LAST_VAULT_CLEANUP = 0.0
_LINK_CRITICAL_CODES = {
    "identity_incomplete",
    "not_enrolled",
    "credential_invalid",
    "credential_revoked",
    "fingerprint_mismatch",
    "controller_mismatch",
}


def _mutating_agent_api_hold_response() -> tuple[int, dict[str, Any]] | None:
    """Block NEW Agent mutations before credential/heartbeat database writes.

    This only protects the three Agent REST dispatcher entrypoints. It cannot
    prove that in-flight requests, other Controller APIs, or background jobs
    have become quiescent. No release/update permission is derived from it.
    """
    try:
        held = observe_no_drain_hold()
        if isinstance(held, dict) and held.get("active") is False:
            return None
    except Exception:
        # Observation unavailable is not a reason to admit a mutation.
        pass
    return 423, {
        "status": "blocked",
        "reason": "controller_maintenance_hold_active",
        "remote_agent_quiescence_acked": False,
        "live_no_drain_authorized": False,
    }


@track_controller_agent_mutation("enroll")
def dispatch_enroll(payload: dict[str, Any] | None, *, backend) -> tuple[int, dict[str, Any]]:
    gate = _mutating_agent_api_hold_response()
    if gate is not None:
        return gate
    try:
        result = enroll_remote_agent(backend, payload)
    except (PairingTokenInvalid, PairingTokenExpired, PairingTokenConsumed):
        return 401, {"error": "pairing_rejected", "message": "Pareamento inválido ou expirado."}
    except (PairingRegistrationConflict, ValueError):
        return 409, {"error": "pairing_conflict", "message": "Não foi possível registrar este Agent."}
    except Exception:
        return 500, {"error": "pairing_failed", "message": "Não foi possível concluir o pareamento."}
    tracking_bound = True
    try:
        bind_installation_after_enrollment(
            backend,
            pairing_token=str((payload or {}).get("pairing_token", "")),
            agent_id=str(result["agent_id"]),
        )
    except Exception:
        tracking_bound = False
    identity = dict(result.get("identity") or {})
    return 201, {
        "agent_id": result["agent_id"],
        "node_id": result["node_id"],
        "controller_id": result["controller_id"],
        "status": result["status"],
        "credential_id": identity["credential_id"],
        "credential_secret": identity["credential_secret"],
        "credential_type": identity["credential_type"],
        "fingerprint": identity["fingerprint"],
        "pairing_token_consumed": bool(result.get("pairing_token_consumed")),
        "installation_tracking_bound": tracking_bound,
    }


def _attach_uninstall_state(result, body, *, agent_id, backend):
    """Exchange typed remote-uninstall result and command over heartbeat."""
    uninstall = AgentUninstallRepository(backend)

    reported = (
        body.get("uninstall_result")
        if isinstance(body.get("uninstall_result"), dict)
        else None
    )

    reported_state = (
        uninstall.apply_result(agent_id, reported)
        if reported is not None
        else None
    )

    command = uninstall.command_for_agent(agent_id)
    if command is not None:
        result["uninstall_command"] = command

    state = reported_state or uninstall.state(agent_id)
    if state is not None:
        result["uninstall_state"] = state


def _attach_update_state(result, body, *, agent_id, backend):
    try:
        updates = AgentUpdateRepository(backend)
        updates.initialize()
        update_state = updates.reconcile_after_heartbeat(
            agent_id,
            body.get("capivara_version"),
            result.get("health_status", "online"),
        )
        update_result = body.get("update_result") if isinstance(body.get("update_result"), dict) else None
        failed_rollout_id = str((update_result or {}).get("rollout_id") or "").strip()
        active_rollout_id = str(update_state.get("rollout_id") or "").strip()
        if (
            update_result
            and str(update_result.get("status", "")).lower() == "failed"
            and failed_rollout_id
            and failed_rollout_id == active_rollout_id
        ):
            update_state = updates.mark_failed(agent_id, str(update_result.get("error", "update failed"))[:2000])
            command = None
        else:
            command = updates.command_for_agent(agent_id)
            if command and update_state.get("update_status") == "planned":
                update_state = updates.mark_updating(agent_id)
            if command:
                result["update"] = command
        result["update_state"] = update_state
    except Exception:
        result["update_state"] = {"update_status": "unavailable"}


def _attach_provisioning_state(result, body, *, agent_id, backend):
    try:
        jobs = AgentInstanceProvisioningRepository(backend)
        jobs.initialize()
        reported = body.get("provisioning_result") if isinstance(body.get("provisioning_result"), dict) else None
        reported_state = jobs.apply_result(agent_id, reported) if reported else None
        command = jobs.command_for_agent(agent_id)
        command_state = None
        if command:
            command_state = jobs.mark_delivered(str(command["provisioning_id"]))
            result["provisioning_command"] = command
        effective_state = reported_state or command_state
        if effective_state:
            try:
                project_agent_provisioning(backend, effective_state)
            except Exception:
                pass
        result["provisioning_state"] = effective_state or {"status": "idle"}
    except Exception:
        result["provisioning_state"] = {"status": "unavailable"}


def _attach_game_data_state(result, body, *, agent_id, backend):
    try:
        jobs = AgentGameDataRepository(backend)
        jobs.initialize()
        reported = body.get("game_data_result") if isinstance(body.get("game_data_result"), dict) else None
        reported_state = jobs.apply_result(agent_id, reported) if reported else None
        command = jobs.command_for_agent(agent_id)
        command_state = None
        if command:
            command = attach_game_update_storage_limits(command, backend=backend, root=ROOT, agent_id=agent_id)
            command_state = jobs.mark_delivered(str(command["job_id"]))
            result["game_data_command"] = command
        result["game_data_state"] = reported_state or command_state or {"status": "idle"}
    except Exception:
        result["game_data_state"] = {"status": "unavailable"}


def _attach_instance_state(result, body, *, agent_id, backend):
    try:
        commands = AgentInstanceRuntimeRepository(backend)
        commands.initialize()
        reported = body.get("instance_result") if isinstance(body.get("instance_result"), dict) else None
        reported_state = commands.apply_result(agent_id, reported) if reported else None
        command = None if body.get("result_flush") else commands.command_for_agent(agent_id)
        command_state = None
        if command:
            command_state = commands.mark_delivered(str(command["command_id"]))
            result["instance_command"] = command
        result["instance_state"] = reported_state or command_state or {"status": "idle"}
    except Exception:
        result["instance_state"] = {"status": "unavailable"}


def _attach_doctor_state(result, body, *, agent_id, backend):
    """Exchange one fixed Doctor command/result without exposing a shell channel."""
    try:
        admin = AgentAdminRepository(backend)
        reported = body.get("doctor_result") if isinstance(body.get("doctor_result"), dict) else None
        reported_state = admin.apply_doctor_result(agent_id, reported) if reported else None
        command = None if body.get("result_flush") else admin.doctor_command_for_agent(agent_id)
        if command:
            result["doctor_command"] = command
        result["doctor_state"] = reported_state or admin.latest_doctor(agent_id) or {"status": "idle"}
    except Exception:
        result["doctor_state"] = {"status": "unavailable"}


def _doctor_link_recovery_ready(state: dict[str, Any] | None) -> bool:
    if not isinstance(state, dict) or str(state.get("status") or "").lower() != "completed":
        return False
    report = state.get("result") if isinstance(state.get("result"), dict) else None
    if report is None:
        return False
    findings = report.get("findings") if isinstance(report.get("findings"), list) else []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        severity = str(finding.get("severity") or "").lower()
        code = str(finding.get("code") or "").lower()
        if severity == "critical" and code in _LINK_CRITICAL_CODES:
            return False
    return True


def _reconcile_link_incident(result, body, *, agent_id, backend):
    """Require a valid heartbeat plus Doctor confirmation before auto-resolve."""
    try:
        incidents = AgentLinkIncidentRepository(backend)
        active = incidents.active(agent_id)
        if active is None:
            return
        admin = AgentAdminRepository(backend)
        doctor = admin.latest_doctor(agent_id)
        if _doctor_link_recovery_ready(doctor):
            report = doctor.get("result") if isinstance(doctor, dict) else {}
            incidents.resolve(
                agent_id,
                recovery="authenticated_heartbeat_and_doctor",
                doctor_status=str((report or {}).get("status") or "healthy"),
            )
            result["link_incident"] = {"status": "resolved", "incident_id": active["id"]}
            return

        queued = admin.request_doctor(agent_id, requested_by="system:link-recovery")
        command = None if body.get("result_flush") else admin.doctor_command_for_agent(agent_id)
        if command:
            result["doctor_command"] = command
        result["doctor_state"] = admin.latest_doctor(agent_id) or queued
        result["link_incident"] = {
            "status": "recovering",
            "incident_id": active["id"],
            "action": "Executar Doctor",
        }
    except Exception:
        result["link_incident"] = {"status": "unavailable"}


def _attach_backup_clone_state(result, *, agent_id, backend):
    global _LAST_VAULT_CLEANUP
    try:
        now = time.monotonic()
        if now - _LAST_VAULT_CLEANUP >= 300:
            DeletedBackupVaultRepository(backend, ROOT).cleanup_expired()
            _LAST_VAULT_CLEANUP = now
        clones = InstanceBackupCloneRepository(backend, ROOT)
        clones.initialize()
        result["backup_clone_states"] = clones.reconcile_for_agent(agent_id)
    except Exception:
        result["backup_clone_states"] = []



@track_controller_agent_mutation("uninstall_result")
def dispatch_uninstall_result(
    payload: dict[str, Any] | None,
    *,
    headers,
    backend,
) -> tuple[int, dict[str, Any]]:
    """Accept the terminal uninstall result without recording a heartbeat.

    Permanent Agent credentials remain authoritative for identity. The Agent
    does not choose which Controller-side Agent record receives the result.
    """
    gate = _mutating_agent_api_hold_response()
    if gate is not None:
        return gate
    credential_id = str(
        headers.get("X-Capivara-Agent-Credential", "")
    ).strip()
    credential_secret = str(
        headers.get("X-Capivara-Agent-Secret", "")
    ).strip()
    fingerprint = (
        str(
            headers.get(
                "X-Capivara-Agent-Fingerprint",
                "",
            )
        ).strip()
        or None
    )

    body = payload if isinstance(payload, dict) else {}

    try:
        identity = AgentPairingRepository(backend).authenticate(
            credential_id=credential_id,
            credential_secret=credential_secret,
            fingerprint=fingerprint,
        )
    except AgentCredentialInvalid:
        return 401, {
            "error": "agent_authentication_failed",
            "message": "Identidade do Agent inválida.",
        }

    agent_id = str(identity["agent_id"])

    claimed_agent_id = str(
        body.get("agent_id") or ""
    ).strip()

    if claimed_agent_id and claimed_agent_id != agent_id:
        return 409, {
            "error": "agent_identity_mismatch",
            "message": (
                "O resultado não corresponde à identidade "
                "autenticada do Agent."
            ),
        }

    result = {
        "request_id": str(
            body.get("request_id") or ""
        ).strip(),
        "status": str(
            body.get("status") or ""
        ).strip().lower(),
    }

    if body.get("completed_at") is not None:
        result["completed_at"] = body.get("completed_at")

    if body.get("error") is not None:
        result["error"] = body.get("error")

    if isinstance(body.get("host_cleanup"), dict):
        result["host_cleanup"] = body["host_cleanup"]

    if (
        not result["request_id"]
        or result["status"] not in {"completed", "failed"}
    ):
        return 400, {
            "error": "invalid_uninstall_result",
            "message": (
                "Resultado terminal de desinstalação inválido."
            ),
        }

    state = AgentUninstallRepository(
        backend
    ).apply_result(
        agent_id,
        result,
    )

    if state is None:
        return 409, {
            "error": "uninstall_result_rejected",
            "message": (
                "O resultado não corresponde à solicitação "
                "ou transição atual."
            ),
        }

    return 200, {
        "agent_id": agent_id,
        "uninstall_state": state,
    }

def dispatch_fence_observation(
    payload: dict[str, Any] | None, *, headers, backend
) -> tuple[int, dict[str, Any]]:
    """Credentialed #928 observation with durable NEGATIVE v2 replay record.

    Separated from mutating heartbeat/command routing during a root hold.
    V2 requires a privileged on-disk nonce journal before returning receipt
    success; no database, game or updater mutations and no quiescence ACK.
    """
    body = payload if isinstance(payload, dict) else {}
    if set(body) != {"no_drain_fence_evidence"}:
        return 400, {"status": "blocked", "reason": "unexpected_payload",
                     "remote_agent_quiescence_acked": False,
                     "live_no_drain_authorized": False}
    credential_id = str(headers.get("X-Capivara-Agent-Credential", "")).strip()
    credential_secret = str(headers.get("X-Capivara-Agent-Secret", "")).strip()
    fingerprint = str(headers.get("X-Capivara-Agent-Fingerprint", "")).strip() or None
    try:
        identity = AgentPairingRepository(backend).authenticate_readonly(
            credential_id=credential_id,
            credential_secret=credential_secret,
            fingerprint=fingerprint,
        )
    except AgentCredentialInvalid:
        return 401, {"error": "agent_authentication_failed",
                     "remote_agent_quiescence_acked": False,
                     "live_no_drain_authorized": False}
    except Exception:
        return 503, {"error": "observation_unavailable",
                     "remote_agent_quiescence_acked": False,
                     "live_no_drain_authorized": False}
    try:
        receipt = receipt_for_authenticated_agent(
            body["no_drain_fence_evidence"],
            authenticated_agent_id=str(identity["agent_id"]),
        )
    except (TypeError, ValueError, OSError, RuntimeError):
        receipt = {"status": "blocked",
                   "remote_agent_quiescence_acked": False,
                   "live_no_drain_authorized": False}
    # Correlate the credentialed receipt with the exact authenticated host
    # in this read-only request. Multi-host callers must explicitly collect
    # every expected Agent: this does NOT certify remote quiescence.
    expected_release_pin = None
    if (receipt.get("status") == "authenticated_evidence_received_unfenced"
            and receipt.get("contract", {}).get("schema") == "2"):
        try:
            expected_release_pin = trusted_controller_release_pin_for_receipt(
                receipt)
        except Exception:
            receipt = {**receipt, "status": "blocked"}
    correlation = correlate_authenticated_fence_receipts(
        [str(identity["agent_id"])],
        [{"authenticated_agent_id": str(identity["agent_id"]),
          "receipt": receipt}],
        transaction_id=str(receipt.get("transaction_id") or ""),
        expected_release_sha256=expected_release_pin,
    )
    # Correlation is necessary but not sufficient. A v2 negative receipt
    # must also be DURABLY consumed by the privileged nonce journal before
    # the HTTP dispatcher reports that it was received. An unprivileged
    # dashboard, absent privileged writer, or replay FAILS CLOSED; it may
    # never silently downgrade to a legacy v1 acknowledgement.
    if (receipt.get("status") == "authenticated_evidence_received_unfenced"
            and not correlation["receipt_set_correlated"]):
        receipt = {**receipt, "status": "blocked"}
    elif (receipt.get("status") == "authenticated_evidence_received_unfenced"
          and receipt.get("contract", {}).get("schema") == "2"):
        try:
            committed = commit_authenticated_negative_v2_receipt(
                authenticated_agent_id=str(identity["agent_id"]),
                receipt=receipt)
            if (committed.get("status") !=
                    "negative_v2_receipt_durably_recorded"
                    or committed.get("transaction_id") != receipt["transaction_id"]
                    or committed.get("request_id") != receipt["request_id"]
                    or committed.get("release_sha256") != receipt["release_sha256"]
                    or committed.get("remote_agent_quiescence_acked") is not False
                    or committed.get("live_no_drain_authorized") is not False):
                raise ValueError("untrusted_privileged_wire_journal_response")
        except Exception:
            receipt = {**receipt, "status": "blocked"}
    return 200, {"no_drain_fence_receipt": receipt,
                 "remote_agent_quiescence_acked": False,
                 "live_no_drain_authorized": False}


@track_controller_agent_mutation("heartbeat")
def dispatch_heartbeat(payload: dict[str, Any] | None, *, headers, backend) -> tuple[int, dict[str, Any]]:
    gate = _mutating_agent_api_hold_response()
    if gate is not None:
        return gate
    credential_id = str(headers.get("X-Capivara-Agent-Credential", "")).strip()
    credential_secret = str(headers.get("X-Capivara-Agent-Secret", "")).strip()
    fingerprint = str(headers.get("X-Capivara-Agent-Fingerprint", "")).strip() or None
    body = payload if isinstance(payload, dict) else {}
    try:
        identity = AgentPairingRepository(backend).authenticate(
            credential_id=credential_id,
            credential_secret=credential_secret,
            fingerprint=fingerprint,
        )
        agent_id = identity["agent_id"]
        result = record_agent_heartbeat(agent_id, body, backend=backend, root=ROOT)
        status = str(identity.get("status", "")).strip().lower()
        if status == "pairing":
            status = AgentLifecycleRepository(backend).transition(agent_id, "active").target
        result["status"] = status
        _attach_uninstall_state(result, body, agent_id=agent_id, backend=backend)
        _attach_update_state(result, body, agent_id=agent_id, backend=backend)
        _attach_provisioning_state(result, body, agent_id=agent_id, backend=backend)
        provisioning_state = result.get("provisioning_state") if isinstance(result.get("provisioning_state"), dict) else {}
        if str(provisioning_state.get("status") or "").lower() in {"queued", "delivered", "running"}:
            result["game_data_state"] = {"status": "deferred", "reason": "instance_provisioning_active"}
        else:
            _attach_game_data_state(result, body, agent_id=agent_id, backend=backend)
        _attach_instance_state(result, body, agent_id=agent_id, backend=backend)
        if status == "active" and not body.get("result_flush") and "dayz_interval_boot_observations" in body:
            from datetime import datetime, timezone
            from dayz_interval_boot_recovery import apply_heartbeat_boot_observations
            from maintenance_repository import MaintenanceRepository
            import logging
            try:
                result["dayz_interval_boot_recovery_count"] = apply_heartbeat_boot_observations(
                    MaintenanceRepository(backend), agent_id=agent_id, body=body, now=datetime.now(timezone.utc))
            except Exception:
                # A transaction or database outage must not be reported as a
                # successful recovery, nor prevent unrelated heartbeat telemetry.
                logging.getLogger(__name__).exception("DayZ interval boot recovery failed")
                result["dayz_interval_boot_recovery_status"] = "unavailable"
        # Optional #928 diagnostic: only after credential authentication.
        # The result is informational, never an update command or release gate.
        if "no_drain_compatibility_probe" in body:
            try:
                result["no_drain_compatibility_offer"] = assess_authenticated_probe(
                    body["no_drain_compatibility_probe"],
                    authenticated_agent_id=agent_id,
                )
            except (ValueError, TypeError):
                result["no_drain_compatibility_offer"] = {
                    "status": "blocked", "reason": "diagnostic_unavailable",
                    "live_no_drain_authorized": False,
                }
        # Phase-2 #928 negative evidence receipt, AFTER credential auth.
        # Does not make remote Agents quiescent or issue a no-drain command.
        if "no_drain_fence_evidence" in body:
            try:
                result["no_drain_fence_receipt"] = receipt_for_authenticated_agent(
                    body["no_drain_fence_evidence"],
                    authenticated_agent_id=agent_id,
                )
                # The regular heartbeat also performs mutable work, and
                # cannot consume root-owned v2 anti-replay evidence. Never
                # accept a v2 negative receipt on this bypass path.
                if (result["no_drain_fence_receipt"].get("contract", {})
                        .get("schema") == "2"):
                    result["no_drain_fence_receipt"]["status"] = "blocked"
            except (ValueError, TypeError, OSError, RuntimeError):
                result["no_drain_fence_receipt"] = {
                    "status": "blocked",
                    "remote_agent_quiescence_acked": False,
                    "live_no_drain_authorized": False,
                }
        # Authenticated, read-only proof for the Agent's post-commit recovery.
        # Deliberately does not apply reports or change content state.
        if "serverpack_recovery_probe" in body:
            try:
                result["serverpack_recovery_offer"] = serverpack_recovery_offer(
                    backend, body, authenticated_agent_id=agent_id,
                )
            except Exception:
                # Optional read-only recovery must never make a healthy Agent
                # heartbeat fail because the publication query is unavailable.
                result["serverpack_recovery_offer"] = {
                    "status": "unavailable",
                    "reason": "receipt_query_unavailable",
                }
        if "serverpack_report_delivery" in body:
            try:
                result["serverpack_report_delivery"] = dispatch_serverpack_report_delivery(
                    backend, body["serverpack_report_delivery"],
                    authenticated_agent_id=agent_id,
                )
            except Exception:
                # Publishing is opt-in and cannot take down ordinary telemetry.
                result["serverpack_report_delivery"] = {
                    "status":"unavailable","reason":"publication_unavailable",
                }
        # Validate bounded recovery claims only after Agent credential authentication.
        # No provisioning mutation or UI suppression until durable proof is implemented.
        try:
            claims = validated_heartbeat_recovery_claims(
                backend, body, authenticated_agent_id=agent_id,
            )
            if claims:
                result["minecraft_recovery_claims_validated"] = len(claims)
                result["minecraft_recovery_audit"] = persist_recovery_claims(backend, claims)
        except Exception:
            # Recovery evidence is optional; an unavailable ownership query
            # must never turn an ordinary heartbeat into an outage.
            pass
        try:
            from minecraft_current_neoforge_heartbeat_claims import current_attestations_from_heartbeat
            from minecraft_current_neoforge_event_persistence import persist_current_neoforge_attestations
            from minecraft_recovery_heartbeat_claims import owned_instance_ids_for_agent
            owned = owned_instance_ids_for_agent(backend, agent_id=agent_id)
            verified = current_attestations_from_heartbeat(
                body, authenticated_agent_id=agent_id, owned_instance_ids=owned)
            if verified:
                result["minecraft_current_neoforge_audit"] = persist_current_neoforge_attestations(backend, verified)
        except Exception:
            # Optional attestation must not break agent heartbeat.
            pass
        _attach_doctor_state(result, body, agent_id=agent_id, backend=backend)
        _reconcile_link_incident(result, body, agent_id=agent_id, backend=backend)
        _attach_backup_clone_state(result, agent_id=agent_id, backend=backend)
    except AgentHostIdentityCollision as exc:
        try:
            AgentIdentityIncidentRepository(backend).open_collision(
                exc.agent_id,
                expected_identity=exc.expected,
                presented_identity=exc.presented,
            )
        except Exception:
            pass
        return 409, {
            "error": "agent_identity_collision",
            "message": (
                "A identidade deste Agent já está vinculada a outro host."
            ),
        }
    except AgentHostIdentityRequired as exc:
        try:
            AgentIdentityIncidentRepository(backend).open_collision(
                exc.agent_id,
            )
        except Exception:
            pass
        return 409, {
            "error": "agent_host_identity_required",
            "message": (
                "Este Agent precisa informar sua identidade física."
            ),
        }
    except AgentCredentialInvalid:
        try:
            incidents = AgentLinkIncidentRepository(backend)
            failed_agent_id = incidents.identify_agent_from_credential_reference(
                credential_id,
                fingerprint=fingerprint,
            )
            if failed_agent_id:
                incidents.open(
                    failed_agent_id,
                    cause="credential_invalid",
                    recommended_action="Revincular Agent",
                    message="A credencial apresentada pelo Agent foi rejeitada. Revincule o Agent para restaurar a confiança.",
                )
        except Exception:
            pass
        return 401, {"error": "agent_authentication_failed", "message": "Identidade do Agent inválida."}
    except Exception:
        return 500, {"error": "heartbeat_failed", "message": "Não foi possível registrar o heartbeat."}
    return 200, result
