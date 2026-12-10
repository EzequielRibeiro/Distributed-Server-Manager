#!/usr/bin/env python3
"""Root-only dry-run policy helper. Never accesses game paths or lifecycle."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys

BUNDLE = Path("/usr/local/libexec/capivara-dayz-log-policy")
MAX_REQUEST = 131072
MODULES = ("dayz_log_retention", "dayz_log_diagnostics", "dayz_log_policy_store",
           "game_uptime_privileged_flock", "game_uptime_maintenance_hold")


def identity(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}", value) or value in {".", ".."}:
        raise ValueError("invalid administrative identity")
    return value


def digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("invalid policy digest")
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def parse_request(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_REQUEST:
        raise ValueError("request exceeds size limit")
    def reject_constant(_):
        raise ValueError("invalid JSON constant")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                      parse_constant=reject_constant)


def execute(agent_id, instance_id, request, *, store, admission, observe):
    """Trusted caller pins identities; injected dependencies are for fixtures."""
    identity(agent_id)
    identity(instance_id)
    if not isinstance(request, dict) or type(request.get("schema_version")) is not int or request["schema_version"] != 1:
        raise ValueError("invalid helper schema")
    if request.get("agent_id") != agent_id or request.get("instance_id") != instance_id:
        raise PermissionError("helper identity mismatch")
    request_id = identity(request.get("request_id"))
    action = request.get("action")
    base = {"schema_version", "agent_id", "instance_id", "request_id", "action"}
    allowed = {"show": base, "audit-show": base,
               "save": base | {"proposal", "proposal_sha256", "expected", "confirm"}}
    if not isinstance(action, str) or action not in allowed or set(request) != allowed[action]:
        raise ValueError("unsupported helper action or fields")
    result = {"schema_version": 1, "agent_id": agent_id, "instance_id": instance_id,
              "request_id": request_id, "action": action, "mode": "dry_run",
              "execution_authorized": False}
    if action == "show":
        current = store.load_policy(agent_id, instance_id)
        return {**result, "policy": current,
                "proposal_sha256": current["proposal_sha256"] if current else "absent",
                "policy_persisted": current is not None}
    if action == "audit-show":
        current = store.load_policy(agent_id, instance_id)
        audit = store.load_audit(agent_id, instance_id)
        return {**result, "audit": audit, "policy_persisted": current is not None,
                "observed_proposal_sha256": current["proposal_sha256"] if current else "absent",
                "audit_matches_observed_policy": bool(current and audit and
                    audit["receipt"]["proposal_sha256"] == current["proposal_sha256"])}
    if request["confirm"] != instance_id:
        raise ValueError("exact instance confirmation required")
    expected = request["expected"]
    if expected != "absent":
        digest(expected)
    reviewed = digest(request["proposal_sha256"])
    proposal = store._validate_proposal(request["proposal"], instance_id)
    if store.proposal_hash(proposal) != reviewed:
        raise ValueError("reviewed proposal digest mismatch")
    with admission(provision=False):
        if observe().get("active") is not False:
            raise RuntimeError("retention policy blocked by maintenance hold")
        current = store.save_policy(agent_id, instance_id, proposal, expected, reviewed)
    return {**result, "policy": current, "proposal_sha256": reviewed, "policy_persisted": True}


def _trusted_file(path):
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PermissionError("untrusted helper directory")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or info.st_mode & 0o022:
        raise PermissionError("untrusted helper source")
    return path.read_bytes()


def _load_bundle():
    if os.geteuid() != 0 or not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        raise PermissionError("root and isolated python -I -S -B required")
    if Path(__file__).absolute() != BUNDLE / "dayz_log_policy_helper.py":
        raise PermissionError("helper must run from verified root-owned bundle")
    _trusted_file(BUNDLE / "dayz_log_policy_helper.py")
    # Load exact source files, without sys.path changes or cached bytecode.
    import types
    sources = [(name, _trusted_file(BUNDLE / (name + ".py"))) for name in MODULES]
    for name, source in sources:
        if name in sys.modules:
            raise RuntimeError("unexpected preloaded helper module")
        module = types.ModuleType(name)
        module.__file__ = str(BUNDLE / (name + ".py"))
        sys.modules[name] = module
        exec(compile(source, module.__file__, "exec"), module.__dict__)
    return (sys.modules["dayz_log_policy_store"],
            sys.modules["game_uptime_privileged_flock"].exclusive_update_admission,
            sys.modules["game_uptime_maintenance_hold"].observe)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-id", required=True)
    parser.add_argument("--instance-id", required=True)
    args = parser.parse_args()
    try:
        store, admission, observe = _load_bundle()
        request = parse_request(sys.stdin.buffer.read(MAX_REQUEST + 1))
        result = execute(args.agent_id, args.instance_id, request, store=store,
                         admission=admission, observe=observe)
        print(json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
        return 0
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)[:500],
                          "execution_authorized": False}, ensure_ascii=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
