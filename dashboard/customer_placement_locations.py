#!/usr/bin/env python3
"""Customer-safe geographic placement discovery and recommendation."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from core.catalog_resource_profile_policy import resolve_catalog_resource_profile
from core.effective_resource_policy import normalize_resource_policy
from core.placement_requirements import requirements_for_instance
from customer_latency_probe import configured_probes, discover_probe
from customer_server_choice import public_server_ref
from customer_reference import resolve_customer_reference
from location_repository import LocationRepository
from placement_errors import PlacementUnavailable
from placement_service import choose_agent_for_instance


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _distance_latency_ms(lat1: float | None, lon1: float | None, lat2: float | None, lon2: float | None) -> int | None:
    """Conservative RTT estimate from geographic distance, explicitly not a probe."""
    if None in (lat1, lon1, lat2, lon2):
        return None
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    km = 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return max(10, int(round((km * 1.35) / 100.0)))


def _decode_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    try:
        decoded = json.loads(str(value or "{}"))
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _customer_context(user: dict[str, Any] | None, repository: LocationRepository) -> tuple[int, str]:
    if not user or str(user.get("role") or "").strip().lower() != "customer" or not user.get("scope_id"):
        raise PermissionError("customer authentication required")
    reference = user["scope_id"]
    customer_id = resolve_customer_reference(reference, public_only=isinstance(reference, str))
    ph = repository.dialect.placeholder
    with repository.session() as session:
        row = session.execute(
            "SELECT id,controller_id,status FROM customers WHERE id=" + ph,
            (customer_id,),
        ).fetchone()
    if row is None or str(row["status"] or "").strip().lower() != "active":
        raise PermissionError("customer is not active")
    return int(row["id"]), str(row["controller_id"] or "").strip()


def _contract_resources(repository: LocationRepository, customer_id: int, contract_id: str | None) -> dict[str, Any] | None:
    contract_id = str(contract_id or "").strip()
    if not contract_id:
        return None
    ph = repository.dialect.placeholder
    with repository.session() as session:
        row = session.execute(
            "SELECT id,customer_id,game_id,status,metadata_json FROM service_contracts WHERE id=" + ph + " AND customer_id=" + ph,
            (contract_id, customer_id),
        ).fetchone()
    if row is None:
        raise PermissionError("contract does not belong to customer")
    if str(row["status"] or "").strip().lower() != "active":
        raise ValueError("contract is not active")
    metadata = _decode_object(row["metadata_json"])
    resources = metadata.get("resources")
    if isinstance(resources, dict) and resources:
        return normalize_resource_policy(resources).placement_resources()

    profile_id = str(metadata.get("resource_profile_id") or metadata.get("profile_id") or "").strip()
    if not profile_id:
        return None
    _, profile, _ = resolve_catalog_resource_profile(
        root=Path(__file__).resolve().parents[1],
        game_id=str(row["game_id"] or "").strip().lower(),
        requested_profile_id=profile_id,
        require_catalog=True,
    )
    return normalize_resource_policy(profile).placement_resources()


def customer_placement_locations(
    user: dict[str, Any] | None,
    backend,
    *,
    game_id: str | None = None,
    runtime_id: str | None = None,
    contract_id: str | None = None,
    client_latitude: float | None = None,
    client_longitude: float | None = None,
    catalog_root=None,
    contract_for_runtime=None,
) -> dict[str, Any]:
    repository = LocationRepository(backend)
    repository.initialize()
    customer_id, controller_id = _customer_context(user, repository)
    resources = _contract_resources(repository, customer_id, contract_id)
    requirements = requirements_for_instance(
        game_id=game_id,
        runtime_id=runtime_id,
        resources=resources,
        catalog_root=catalog_root,
    )

    can_probe = False
    if configured_probes() and contract_for_runtime and game_id and contract_id and runtime_id:
        try:
            contract_for_runtime(user, game_id, runtime_id, contract_id)
            can_probe = True
        except (PermissionError, ValueError):
            pass

    regions = {str(item["id"]): dict(item) for item in repository.regions()}
    all_candidates = repository.candidates(controller_id)
    visible_region_ids = sorted({str(row["region_id"]) for row in all_candidates})
    locations: list[dict[str, Any]] = []

    for region_id in visible_region_ids:
        region = regions.get(region_id, {})
        latitude = _number(region.get("latitude"))
        longitude = _number(region.get("longitude"))
        latency = _distance_latency_ms(client_latitude, client_longitude, latitude, longitude)
        try:
            decision = choose_agent_for_instance(
                backend,
                controller_id=controller_id,
                preferred_region_id=region_id,
                allow_cross_region=False,
                client_latitude=client_latitude,
                client_longitude=client_longitude,
                requirements=requirements,
            )
            available = True
            score = float(decision.get("score") or 0.0)
            selected_candidate = next(
                (row for row in all_candidates if str(row.get("agent_id") or "") == str(decision.get("agent_id") or "")),
                {},
            )
        except PlacementUnavailable:
            available = False
            score = -1.0
            selected_candidate = {}

        # Optional host choice remains customer-safe: only active, eligible
        # candidates of this Controller/region are exposed, with opaque refs.
        # Re-evaluate at creation time rather than trusting this discovery.
        servers = []
        if available and contract_id and runtime_id:
            for candidate in all_candidates:
                if str(candidate.get("region_id") or "") != region_id:
                    continue
                candidate_id = str(candidate.get("agent_id") or "")
                if not candidate_id:
                    continue
                if candidate_id != str(decision.get("agent_id") or ""):
                    try:
                        choose_agent_for_instance(
                            backend,
                            controller_id=controller_id,
                            preferred_region_id=region_id,
                            allow_cross_region=False,
                            requirements=requirements,
                            required_agent_id=candidate_id,
                        )
                    except PlacementUnavailable:
                        continue
                agent_latitude = _number(candidate.get("latitude"))
                agent_longitude = _number(candidate.get("longitude"))
                servers.append({
                    "ref": public_server_ref(controller_id, candidate_id),
                    "client_latency_probe_url": discover_probe(backend, candidate_id) if can_probe else None,
                    "label": str(candidate.get("agent_name") or f"Servidor {len(servers) + 1}").strip()[:128],
                    "country_code": str(candidate.get("country_code") or region.get("country_code") or "").upper() or None,
                    "country_name": str(candidate.get("country_name") or "").strip() or None,
                    "state_code": str(candidate.get("state_code") or "").strip().upper() or None,
                    "state_name": str(candidate.get("state_name") or "").strip() or None,
                    "city": str(candidate.get("city") or "").strip() or None,
                    "latency": {
                        "kind": "estimated",
                        "value_ms": _distance_latency_ms(
                            client_latitude, client_longitude,
                            agent_latitude if agent_latitude is not None else latitude,
                            agent_longitude if agent_longitude is not None else longitude,
                        ),
                    },
                    "recommended": candidate_id == str(decision.get("agent_id") or ""),
                })
            servers.sort(key=lambda item: (not item["recommended"], item["label"].casefold()))

        locations.append({
            "servers": servers,
            "location_id": "region:" + region_id,
            "region_id": region_id,
            "name": str(region.get("name") or region_id),
            "country_code": str(selected_candidate.get("country_code") or region.get("country_code") or "").upper() or None,
            "country_name": str(selected_candidate.get("country_name") or "").strip() or None,
            "state_code": str(selected_candidate.get("state_code") or "").strip().upper() or None,
            "state_name": str(selected_candidate.get("state_name") or "").strip() or None,
            "city": str(selected_candidate.get("city") or "").strip() or None,
            "availability": "available" if available else "unavailable",
            "capacity": "available" if available else "unavailable",
            "latency": {"kind": "estimated", "value_ms": latency},
            "score": score,
            "recommended": False,
        })

    available = [item for item in locations if item["availability"] == "available"]
    available.sort(key=lambda item: ((item["latency"]["value_ms"] is None), item["latency"]["value_ms"] or 0, -item["score"]))
    if available:
        best = available[0]
        best["recommended"] = True
        best["recommendation"] = "server_recommended"
    for item in locations:
        if "recommendation" not in item:
            if item["availability"] != "available":
                item["recommendation"] = "unavailable"
            elif item["latency"]["value_ms"] is not None and item["latency"]["value_ms"] >= 120:
                item["recommendation"] = "higher_latency"
            else:
                item["recommendation"] = "good_option"

    locations.sort(key=lambda item: (not item["recommended"], item["availability"] != "available", item["latency"]["value_ms"] is None, item["latency"]["value_ms"] or 0, item["name"]))
    return {
        "locations": locations,
        "latency_kind": "estimated",
        "selection_scope": "region",
        "server_selection": "optional",
    }


__all__ = ["customer_placement_locations"]
