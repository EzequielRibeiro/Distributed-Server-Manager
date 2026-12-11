"""Customer projection of administrator-approved, authenticated probe destinations."""
import json
import os
import time
from functools import lru_cache

from agents.common.client_latency_contract import PROBE_PATH, public_https_origin

METADATA_KEY = "client_latency_probe_v1"
MAX_HEARTBEAT_AGE = 120


@lru_cache(maxsize=1)
def _parse_allowlist(raw):
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(values, dict) or len(values) > 128:
        return {}
    urls = {key: url for key, url in values.items() if public_https_origin(url, path=PROBE_PATH)}
    # One public destination per host assignment. Ambiguous assignments fail closed.
    if len(set(urls.values())) != len(urls):
        return {}
    return urls


def configured_probes():
    return _parse_allowlist(os.environ.get("CAPIVARA_CLIENT_LATENCY_PROBES", "{}"))


def record_probe(agent_id, metadata, url):
    if isinstance(url, str) and url == configured_probes().get(agent_id):
        metadata[METADATA_KEY] = {"url": url, "seen_at": time.time()}
    else:
        metadata.pop(METADATA_KEY, None)


def approved_probe(agent_id, metadata, *, now=None):
    url = configured_probes().get(agent_id)
    advertised = metadata.get(METADATA_KEY) if isinstance(metadata, dict) else None
    if not url or not isinstance(advertised, dict) or advertised.get("url") != url:
        return None
    seen = advertised.get("seen_at")
    now = time.time() if now is None else now
    if type(seen) in (int, float) and now - MAX_HEARTBEAT_AGE <= seen <= now:
        return url
    return None


def discover_probe(backend, agent_id):
    """Call only after workspace authorization or canonical placement eligibility."""
    if agent_id not in configured_probes():
        return None
    from alert_repository import AlertSession, dialect_for_backend

    ph = dialect_for_backend(backend).placeholder
    with backend.connect() as connection:
        session = AlertSession(backend, connection)
        try:
            row = session.execute(
                f"SELECT metadata_json FROM agents WHERE id={ph} AND status='active'", (agent_id,)
            ).fetchone()
        finally:
            session.close()
    if row is None:
        return None
    metadata = row["metadata_json"]
    if not isinstance(metadata, dict):
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError, RecursionError, UnicodeError):
            return None
    return approved_probe(agent_id, metadata)
