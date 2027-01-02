#!/usr/bin/env python3
"""Installed #928 execution owner. Never drains games or migrates databases.

Both bounded file modes share the host-local transaction and recovery owner.
Restart candidates require separate ownership and rollback evidence.
Managed mutator coverage is mandatory before any installed mutation.
"""
from __future__ import annotations
from contextlib import contextmanager
import hashlib
import base64
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid

SNAPSHOT = Path("/usr/local/libexec/capivara-dsm-928-updater")
STATE = Path("/var/lib/capivara-dsm-928")
TARGET = STATE / "reviewed-release/payload"
INSTALLED = Path("/opt/dsm")
TRUST = Path("/etc/capivara-dsm")


class InstalledTransactionBlocked(RuntimeError):
    pass


def _trusted(path, directory=False):
    info = path.lstat()
    if (info.st_uid != 0 or info.st_mode & 0o022
            or (not stat.S_ISDIR(info.st_mode) if directory else
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
        raise InstalledTransactionBlocked("untrusted_installed_transaction_input")


def _load(name):
    path = SNAPSHOT / "update-manager" / name
    _trusted(path)
    loader = SourceFileLoader("dsm928_installed_" + name.replace("-", "_"), str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _version_key(root):
    # Build metadata does not change precedence. Reject malformed or
    # excessively large input rather than delegating to candidate scripts.
    path = root / "version"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 256:
        raise InstalledTransactionBlocked("invalid_release_version_file")
    raw = path.read_text(encoding="ascii").strip()
    match = re.fullmatch(
        r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
        r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
        r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?", raw)
    if match is None:
        raise InstalledTransactionBlocked("invalid_release_semver")
    prerelease = match.group(4)
    ids = prerelease.split(".") if prerelease is not None else []
    if any(x.isdigit() and len(x) > 1 and x.startswith("0") for x in ids):
        raise InstalledTransactionBlocked("invalid_numeric_prerelease")
    return (tuple(int(x) for x in match.groups()[:3]), prerelease is None,
            tuple((0, int(x)) if x.isdigit() else (1, x) for x in ids))


def _require_forward_version(installed, target):
    if _version_key(target) <= _version_key(installed):
        raise InstalledTransactionBlocked("same_version_or_downgrade_not_allowed")


def _validate_static_plan(report):
    review = report.get("operational_release_review") or {}
    plan = (report.get("release_impact") or {}).get("fixed_file_transaction_plan") or {}
    if (review.get("artifact_origin_verified") is not True
            or review.get("target_tree_bound_to_signed_tar") is not True):
        raise InstalledTransactionBlocked("signed_exact_target_not_verified")
    paths = plan.get("changed_paths")
    if (plan.get("status") != "compatible_file_plan_only"
            or plan.get("bootstrap_installation_required") is not False
            or plan.get("blockers") != []
            or type(paths) is not list or not paths
            or any(type(p) is not str or not (p in ("version", "release-manifest.json")
                or (p.startswith("dashboard/web/") and Path(p).suffix.lower() in
                    (".css", ".js", ".html", ".htm", ".svg", ".png", ".ico", ".woff", ".woff2", ".map")))
                or Path(p).as_posix() != p or ".." in Path(p).parts
                for p in paths)
            or len(set(paths)) != len(paths)
            or plan.get("file_count") != len(paths)):
        raise InstalledTransactionBlocked("restart_free_exact_file_plan_required")
    digest = review.get("verified_archive_sha256")
    if type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise InstalledTransactionBlocked("verified_archive_digest_required")
    return digest, paths


def _validate_restart_candidate(report):
    """Validate the exact diagnostic candidate without granting admission."""
    review = report.get("operational_release_review") or {}
    plan = (report.get("release_impact") or {}).get("control_plane_restart_plan") or {}
    digest = review.get("verified_archive_sha256")
    paths = plan.get("changed_paths")
    if (review.get("artifact_origin_verified") is not True
            or review.get("target_tree_bound_to_signed_tar") is not True
            or type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or plan.get("status") != "restart_candidate_review_only"
            or plan.get("live_no_drain_authorized") is not False
            or plan.get("blocking_path_count") != 0
            or plan.get("blocking_paths") != []
            or type(paths) is not list or not paths):
        raise InstalledTransactionBlocked("exact_signed_restart_candidate_required")
    python_count = 0
    for p in paths:
        if (type(p) is not str or Path(p).is_absolute()
                or Path(p).as_posix() != p or ".." in Path(p).parts
                or "game_uptime" in p or "maintenance_hold" in p
                or "__pycache__" in Path(p).parts):
            raise InstalledTransactionBlocked("unsafe_restart_candidate_path")
        if p.startswith("dashboard/") and p.endswith(".py"):
            python_count += 1
        elif not (p in ("version", "release-manifest.json")
                  or (p.startswith("dashboard/web/") and Path(p).suffix.lower() in
                      (".css", ".js", ".html", ".htm", ".svg", ".png", ".ico", ".woff", ".woff2", ".map"))):
            raise InstalledTransactionBlocked("unsupported_restart_candidate_path")
    fixed = (report.get("release_impact") or {}).get("fixed_file_transaction_plan") or {}
    fixed_paths = fixed.get("changed_paths")
    if (len(set(paths)) != len(paths) or not python_count
            or python_count != plan.get("candidate_python_file_count")
            or fixed.get("status") != "compatible_file_plan_only"
            or fixed.get("bootstrap_installation_required") is not False
            or fixed.get("blockers") != []
            or type(fixed_paths) is not list
            or any(type(p) is not str for p in fixed_paths)
            or len(fixed_paths) != len(paths)
            or set(fixed_paths) != set(paths)
            or fixed.get("file_count") != len(paths)):
        raise InstalledTransactionBlocked("restart_candidate_inventory_mismatch")
    return digest, paths


def _select_candidate(report):
    impact = report.get("release_impact") or {}
    if (impact.get("control_plane_restart_plan") or {}).get("status") == "restart_candidate_review_only":
        digest, paths = _validate_restart_candidate(report)
        return digest, paths, True
    digest, paths = _validate_static_plan(report)
    return digest, paths, False


def _validate_plan(report):
    """Read-only eligibility for preparation, never a retained mutation permit.

    ACKs produced by a retained transaction cannot be prerequisites for
    creating that transaction. Missing enforcement implementations, unknown
    compatibility or incomplete inventories still block before any hold.
    """
    digest, paths, restart_required = _select_candidate(report)
    review = report.get("operational_release_review") or {}
    boundary = report.get("operational_execution_boundary") or {}
    blockers = []
    for evidence in (boundary.get("static_blockers"),
                     review.get("operational_preparation_blockers")):
        if type(evidence) is not list or any(type(item) is not str for item in evidence):
            blockers.append("preparation_evidence_unavailable")
        else:
            blockers.extend(evidence)
    if (review.get("maintenance_hold") or {}).get("active") is not False:
        blockers.append("existing_hold_or_recovery_unverified")
    for key in ("no_drain_handoff_witness_verified",
                "no_drain_operational_coverage_verified",
                "no_drain_compatibility_verified"):
        if report.get(key) is not True:
            blockers.append(key + "_missing")
    if blockers:
        raise InstalledTransactionBlocked(";".join(sorted(set(blockers))))
    return digest, paths, restart_required


def _require_retained_admission(scope, options):
    """The only installed mutation gate: exact retained transaction evidence.

    This cannot be satisfied by a read-only report or an empty job queue.
    It is rechecked before mutation and terminal release.
    """
    if type(scope) is not dict:
        raise InstalledTransactionBlocked("retained_scope_unavailable")
    expected = {
        "kind": "DSM928InstalledHostScope",
        "transaction_id": options["transaction_id"],
        "release_sha256": options["release_sha256"],
        "issued_at": options["issued_at"],
        "expires_at": options["expires_at"],
        "agent_ids": sorted(options["expected_agent_ids"]),
        "local_hybrid_agent_id": options["local_hybrid_agent_id"],
    }
    if any(scope.get(key) != value for key, value in expected.items()):
        raise InstalledTransactionBlocked("retained_scope_binding_mismatch")
    if not all(scope.get(key) is True for key in (
            "controller_registry_inventory_matched", "known_database_job_queues_terminal",
            "all_mutators_fenced", "remote_agents_acked", "external_jobs_acked",
            "durable_transaction_acknowledgements_verified")):
        raise InstalledTransactionBlocked("retained_operational_guarantees_missing")
    if not callable(scope.get("checkpoint")) or not callable(scope.get("finalize_terminal")):
        raise InstalledTransactionBlocked("retained_scope_owner_unavailable")
    scope["checkpoint"]()
    observe_mutators = scope.get("managed_mutator_blockers")
    if not callable(observe_mutators) or observe_mutators() != ():
        raise InstalledTransactionBlocked("managed_local_mutator_coverage_unverified")


def _restart_count(scope):
    count = scope["restart_receipt_count"]()
    if type(count) is not int or count not in (0, 1, 2):
        raise InstalledTransactionBlocked("invalid_retained_restart_count")
    return count


def _restart_verified(scope):
    before = _restart_count(scope)
    restart = scope.get("restart_control_plane")
    if before >= 2 or not callable(restart):
        raise InstalledTransactionBlocked("retained_restart_owner_missing_or_exhausted")
    result = restart()
    if (type(result) is not dict
            or result.get("status") != "restart_transition_recorded"
            or result.get("live_no_drain_authorized") is not False
            or result.get("sequence") != before + 1
            or _restart_count(scope) != before + 1):
        raise InstalledTransactionBlocked("restart_transition_not_verified")


def _verify_terminal_restart(scope, restart_required, outcome):
    count = _restart_count(scope)
    allowed = (0,) if not restart_required else (
        (1,) if outcome == "verified" else (1, 2))
    if count not in allowed:
        raise InstalledTransactionBlocked("terminal_restart_receipts_mismatch")


def _verify_live_cache_policy():
    """Verify the actual Controller and all Worker processes, not just unit files.

    /dev/null must be the host's character device, not a writable directory.
    The independent root updater snapshot itself contains no bytecode.
    """
    probe = _load("game-uptime-live-daemon-identity.py")
    null = Path("/dev/null").lstat()
    if not stat.S_ISCHR(null.st_mode) or (os.major(null.st_rdev), os.minor(null.st_rdev)) != (1, 3):
        raise InstalledTransactionBlocked("python_cache_sink_unverified")
    controller = probe._controller_identity()
    workers = probe._workers_identity()
    if (controller.get("identity_verified") is not True
            or workers.get("all_nine_workers_verified") is not True):
        raise InstalledTransactionBlocked("python_cache_policy_daemon_identity_unverified")
    identities = [controller, workers["supervisor_identity"],
                  *workers["worker_identities"].values()]
    for item in identities:
        proc = Path("/proc") / str(item["pid"])
        try:
            def ticks():
                return int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
            if ticks() != item["start_ticks"]:
                raise ValueError("process identity changed")
            with (proc / "environ").open("rb") as stream:
                raw = stream.read(262145)
            if not 0 < len(raw) <= 262144 or not raw.endswith(b"\x00"):
                raise ValueError("incomplete process environment")
            env = raw[:-1].split(b"\x00")
            for key, expected in ((b"PYTHONPYCACHEPREFIX=", b"/dev/null"),
                                  (b"PYTHONDONTWRITEBYTECODE=", b"1")):
                if [value[len(key):] for value in env if value.startswith(key)] != [expected]:
                    raise ValueError("cache isolation missing")
            if ticks() != item["start_ticks"]:
                raise ValueError("process identity changed")
        except (OSError, ValueError, IndexError) as exc:
            raise InstalledTransactionBlocked("python_cache_policy_unverified") from exc
    if probe._controller_identity() != controller or probe._workers_identity() != workers:
        raise InstalledTransactionBlocked("python_cache_policy_daemon_identity_changed")


def _execute_file_transaction(engine, scope, *, restart_required=False, cache_policy=None):
    """Shared application/rollback orchestration under retained admission."""
    if (scope.get("all_mutators_fenced") is not True
            or scope.get("external_jobs_acked") is not True):
        raise InstalledTransactionBlocked("retained_operational_guarantees_missing")
    if _restart_count(scope) != 0:
        raise InstalledTransactionBlocked("fresh_transaction_has_restart_receipts")
    if restart_required and not callable(scope.get("restart_control_plane")):
        raise InstalledTransactionBlocked("retained_restart_owner_missing")
    scope["checkpoint"]()
    # Check the durable before-images while the installed bytes still match.
    # A terminal rollback result can only be verified after rollback runs.
    engine.verify_terminal("recovered_rollback")
    if restart_required and cache_policy is not None:
        cache_policy()
    phase = scope.get("mark_apply_started")
    if not callable(phase):
        raise InstalledTransactionBlocked("distributed_apply_phase_writer_missing")
    receipt = phase()
    if (type(receipt) is not dict
            or receipt.get("status") != "distributed_apply_phase_durable"
            or receipt.get("transaction_id") != scope.get("transaction_id")):
        raise InstalledTransactionBlocked("distributed_apply_phase_not_durable")
    try:
        engine.apply()
        if restart_required:
            _restart_verified(scope)
            if cache_policy is not None:
                cache_policy()
        engine.verify_terminal("verified")
        _verify_terminal_restart(scope, restart_required, "verified")
        scope["checkpoint"]()
        return "verified"
    except Exception:
        # An uncertain restart must not be treated as a verified rollback.
        # The retained checkpoint rejects an unrecorded daemon replacement.
        scope["checkpoint"]()
        engine.rollback()
        if restart_required:
            _restart_verified(scope)
            if cache_policy is not None:
                cache_policy()
        engine.verify_terminal("rolled_back")
        _verify_terminal_restart(scope, restart_required, "rolled_back")
        scope["checkpoint"]()
        return "rolled_back"


def _write_status(workspace, report, status):
    path = workspace / "game-uptime-transaction.json"
    temporary = workspace / (".journal-" + uuid.uuid4().hex)
    raw = (json.dumps({**report, "status": status}, sort_keys=True,
                      separators=(",", ":")) + "\n").encode()
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                 os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    folder = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)
    return hashlib.sha256(raw).hexdigest()


def _write_admission(workspace, admission):
    """Durably register the transaction and its fixed participants pre-PREPARE."""
    path = workspace / "admission.json"
    raw = (json.dumps(admission, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(fd)
    folder = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)
    return hashlib.sha256(raw).hexdigest()


def _engine(module, workspace, identity, scope, digest, tx):
    return module.FileTransaction(workspace, INSTALLED, TARGET,
        transaction_id=tx, release_sha256=digest, checkpoint=scope["checkpoint"],
        product_identity=identity, _installed_scope=scope)


def _require_trusted_snapshot_code():
    if os.geteuid() != 0 or Path(__file__) != SNAPSHOT / "update-manager/game-uptime-installed-transaction.py":
        raise InstalledTransactionBlocked("audited_root_updater_snapshot_required")
    # The entire independent snapshot, not the candidate or installed DSM,
    # is the import root for privileged review and transaction modules.
    for folder in (Path("/"), Path("/usr"), Path("/usr/local"), Path("/usr/local/libexec"), SNAPSHOT):
        _trusted(folder, directory=True)
    for directory, dirs, files in os.walk(SNAPSHOT, followlinks=False):
        _trusted(Path(directory), directory=True)
        for name in dirs:
            _trusted(Path(directory) / name, directory=True)
        for name in files:
            _trusted(Path(directory) / name)
    for folder in (Path("/var"), Path("/var/lib"), STATE):
        _trusted(folder, directory=True)


def _require_trusted_snapshot(target):
    _require_trusted_snapshot_code()
    if Path(target) != TARGET:
        raise InstalledTransactionBlocked("fixed_reviewed_payload_required")
    for folder in (TARGET.parent, TARGET):
        _trusted(folder, directory=True)


@contextmanager
def _installed_runtime_imports():
    # Resolve runtime dependencies from the same verified snapshot used
    # by retained admission, including imports made during preflight.
    module = _load("game-uptime-local-scope-lease.py")
    runtime = str(module._runtime_dir(True))
    sys.path.insert(0, runtime)
    old_prefix, old_write = sys.pycache_prefix, sys.dont_write_bytecode
    # -B alone does not prevent reading stale privileged snapshot bytecode.
    sys.pycache_prefix = "/dev/null"
    sys.dont_write_bytecode = True
    try:
        yield
    finally:
        sys.pycache_prefix, sys.dont_write_bytecode = old_prefix, old_write
        sys.path.remove(runtime)


def run(target):
    _require_trusted_snapshot(target)
    with _installed_runtime_imports():
        return _run_installed()


def provision_operational_inputs():
    """Capture real installed evidence for the fixed signed candidate."""
    _require_trusted_snapshot(TARGET)
    with _installed_runtime_imports():
        from game_uptime_maintenance_hold import observe
        from game_uptime_privileged_flock import exclusive_update_admission

        with exclusive_update_admission(provision=False):
            if observe().get("active") is not False:
                raise InstalledTransactionBlocked("existing_hold_or_recovery_unverified")
            review = _load("game-uptime-operational-release-review.py")
            preflight = _load("game-uptime-preflight.py")
            proof = review.verify_reviewed_artifact(TARGET)
            baseline = review.verify_installed_baseline()
            version = (INSTALLED / "version").read_text().strip()
            if version != (review.BASELINE_DIR / "payload/version").read_text().strip():
                raise InstalledTransactionBlocked("installed_version_baseline_mismatch")
            _require_forward_version(INSTALLED, TARGET)
            versions = STATE / "supervisor-versions"
            _trusted(versions, directory=True)
            supervisor_sha256 = review._active_supervisor_pin(versions)
            pinned = versions / ("console-supervisor-" + supervisor_sha256 + ".py")
            _trusted(pinned)
            if hashlib.sha256(pinned.read_bytes()).hexdigest() != supervisor_sha256:
                raise InstalledTransactionBlocked("versioned_supervisor_hash_mismatch")
            contracts = {
                role: review._wire_contract(review.BASELINE_DIR / "payload", relative)
                for role, relative in review._CONTRACTS
            }
            if any(review._wire_contract(root, relative) != contracts[role]
                   for role, relative in review._CONTRACTS for root in (INSTALLED, TARGET)):
                raise InstalledTransactionBlocked("signed_wire_contract_mismatch")
            daemon_witness = review.installed_daemon_witness()
            inventory = preflight.reporter.report()
            witness = preflight._handoff_witness(inventory)
            if witness["verified_for_disposable_rehearsal"] is not True:
                raise InstalledTransactionBlocked("active_game_inventory_unverified")
            units = [entry["unit"] for entry in witness["original_units"]]
            inputs = {
                "expected_active_units": units,
                "expected_game_witness": witness["original_units"],
                "supervisor_versions_dir": versions,
                "supervisor_expected_sha256": supervisor_sha256,
                **contracts,
            }
            result = preflight.preflight(INSTALLED, TARGET, **inputs)
            _select_candidate({**result, "operational_release_review": proof})
            if (any(result.get(key) is not True for key in (
                    "no_drain_handoff_witness_verified",
                    "no_drain_operational_coverage_verified", "no_drain_compatibility_verified"))
                    or (result.get("release_impact") or {}).get(
                        "installed_baseline_review", {}).get("verified_archive_sha256")
                        != baseline["verified_archive_sha256"]
                    or review.installed_daemon_witness() != daemon_witness
                    or review._active_supervisor_pin(versions) != supervisor_sha256
                    or review.verify_reviewed_artifact(TARGET) != proof
                    or observe().get("active") is not False):
                raise InstalledTransactionBlocked("operational_inputs_observation_unstable")

            evidence = {
                "schema_version": 2, "release_sha256": proof["verified_archive_sha256"],
                "baseline_sha256": baseline["verified_archive_sha256"],
                "installed_version": version, "active_game_witness": witness["original_units"],
                "daemon_witness": daemon_witness, "expected_active_units": units,
                **{key: inputs[key] for key in ("supervisor_expected_sha256",
                                                "controller_contract", "agent_contract")},
            }
            raw = (json.dumps(evidence, sort_keys=True, separators=(",", ":")) + "\n").encode()
            if len(raw) > 16384:
                raise InstalledTransactionBlocked("operational_inputs_too_large")
            fd, temporary = tempfile.mkstemp(prefix=".operational-inputs-", dir=TARGET.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, TARGET.parent / "operational-inputs.json")
                folder = os.open(TARGET.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
            finally:
                Path(temporary).unlink(missing_ok=True)
            return {"status": "provisioned", "release_sha256": evidence["release_sha256"],
                    "live_no_drain_authorized": False}


def _advance_verified_baseline(outcome, digest, tx, checkpoint):
    """Publish the signed reference only for an immutable verified outcome.

    Keep the existing hold until publication succeeds. An interrupted exchange
    is safe to retry: the current signed digest is the idempotency key.
    Never derive a signed reference or enroll overrides from mutable files.
    """
    if outcome != "verified":
        return
    _publish_verified_baseline(digest, tx, checkpoint)


def _publish_verified_baseline(digest, tx, checkpoint, *, conventional_reconciliation=False):
    """Reuse exact signed-tree verification and atomic history retention."""
    review = _load("game-uptime-operational-release-review.py")
    plan = _load("game-uptime-plan.py")
    bootstrap = _load("game-uptime-bootstrap.py")
    baseline = STATE / "installed-baseline"
    proof = review.verify_reviewed_artifact(TARGET)
    if (proof.get("artifact_origin_verified") is not True
            or proof.get("target_tree_bound_to_signed_tar") is not True
            or proof.get("verified_archive_sha256") != digest):
        raise InstalledTransactionBlocked("verified_baseline_target_mismatch")
    previous = review.verify_installed_baseline()
    overrides = plan._reviewed_local_overlays(baseline)
    signed = plan._inventory(TARGET)
    if conventional_reconciliation and overrides:
        previous_signed = plan._inventory(baseline / "payload")
        for name in overrides:
            if previous_signed.get(name) != signed.get(name):
                raise InstalledTransactionBlocked("reviewed_override_release_default_changed:" + name)
    installed = plan._inventory(INSTALLED, signed_paths=set(signed))
    plan._reconcile_signed_baseline(INSTALLED, installed, signed, signed, overrides)
    if previous == proof:
        bootstrap._sync_dir(STATE)
        return
    _require_forward_version(baseline / "payload", TARGET)
    # Both directory names are siblings on the same filesystem. After the
    # atomic exchange the history name retains the complete previous baseline.
    # A failed stage is private and cannot replace the active reference.
    history = Path(tempfile.mkdtemp(prefix="installed-baseline-history-" + tx + "-",
                                    dir=STATE))
    version = (TARGET / "version").read_text(encoding="ascii").strip()
    prefix = "capivara-dsm-" + version
    for name in ("reviewed-commit", prefix + ".tar.gz", prefix + ".manifest.json",
                 prefix + ".provenance.json", prefix + ".provenance.sig", "payload"):
        bootstrap._durable_copy(TARGET.parent / name, history / name)
    if os.path.lexists(baseline / "local-overrides.json"):
        bootstrap._durable_copy(baseline / "local-overrides.json",
                                history / "local-overrides.json")
    if (review._verify_fixed_artifact(history / "payload", history) != proof
            or plan._reviewed_local_overlays(history) != overrides
            or review.verify_installed_baseline() != previous
            or plan._reviewed_local_overlays(baseline) != overrides):
        raise InstalledTransactionBlocked("staged_baseline_reference_changed")
    checkpoint()
    bootstrap._exchange(baseline, history)


def reconcile_conventional_baseline(expected_digest):
    """Reconcile only the already installed, independently reviewed release.

    This is not an update or a no-drain transaction outcome. The conventional
    and retained update paths share the persistent admission mutex, so never
    run this during either path or while recovery evidence is outstanding.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise InstalledTransactionBlocked("verified_archive_digest_required")
    _require_trusted_snapshot(TARGET)
    with _installed_runtime_imports():
        from game_uptime_maintenance_hold import observe
        from game_uptime_privileged_flock import exclusive_update_admission

        with exclusive_update_admission(provision=False):
            def checkpoint():
                if (observe().get("active") is not False
                        or any(os.path.lexists(STATE / name) for name in (
                            "no-drain-release-binding.json", "no-drain-agent-inventory.json"))):
                    raise InstalledTransactionBlocked("existing_hold_or_recovery_unverified")
                # Validate both regular version files; require exact release
                # identity, not just equal semantic-version precedence.
                _version_key(INSTALLED)
                _version_key(TARGET)
                if ((INSTALLED / "version").read_text(encoding="ascii").strip()
                        != (TARGET / "version").read_text(encoding="ascii").strip()):
                    raise InstalledTransactionBlocked("reviewed_release_not_currently_installed")

            checkpoint()
            _publish_verified_baseline(expected_digest, uuid.uuid4().hex, checkpoint,
                                       conventional_reconciliation=True)
    return {"status": "baseline_reconciled", "release_sha256": expected_digest,
            "game_drain_performed": False, "live_no_drain_authorized": False}


def _run_installed():
    preflight = _load("game-uptime-preflight.py")
    review = preflight.collect_operational_review(INSTALLED, TARGET, include_remote_diagnostics=False)
    # Read-only eligibility must pass before durable preparation. Retained
    # admission below is separate and must pass before product mutations.
    digest, paths, restart_required = _validate_plan(review)
    baseline = (review.get("release_impact") or {}).get("installed_baseline_review")
    if (type(baseline) is not dict
            or not re.fullmatch(r"[0-9a-f]{64}", str(baseline.get("verified_archive_sha256")))):
        raise InstalledTransactionBlocked("signed_installed_baseline_required")
    _require_forward_version(INSTALLED, TARGET)
    if restart_required:
        _verify_live_cache_policy()
    lease = _load("game-uptime-local-scope-lease.py")
    module = _load("game-uptime-file-transaction.py")
    identity_probe = _load("game-uptime-live-daemon-identity.py")
    from pwd import getpwnam
    from grp import getgrnam
    controller = identity_probe._systemd_status(identity_probe.CONTROLLER_UNIT)
    worker = identity_probe._systemd_status("dsm-dashboard-worker.service")
    user = getpwnam(controller["User"])
    uid, gid = user.pw_uid, user.pw_gid
    if uid <= 0 or gid <= 0 or getpwnam(worker["User"]).pw_uid != uid:
        raise InstalledTransactionBlocked("installed_service_account_mismatch")
    # The retained owner independently checks the local identity and registry.
    _trusted(TRUST, directory=True)
    _trusted(TRUST / "agent-session-id")
    hybrid = (TRUST / "agent-session-id").read_text().strip()
    inventory = lease._read_installed_controller_agents(None, hybrid, expected_uid=uid)
    ids = [agent for agent, _ in inventory[0]]
    tx = uuid.uuid4().hex
    issued = int(time.time())
    options = dict(transaction_id=tx, release_sha256=digest,
                   issued_at=issued, expires_at=issued+900, expected_agent_ids=ids,
                   local_hybrid_agent_id=hybrid, expected_controller_uid=uid,
                   expected_worker_uid=uid, operator_reviewed=True)
    workspace = STATE / ("transaction-" + tx)
    workspace.mkdir(mode=0o700)
    parent = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    admission = {"kind": "DSM928InstalledAdmission", "schema_version": 2,
                 "baseline_sha256": baseline["verified_archive_sha256"],
                 "scope": {key: options[key] for key in ("transaction_id", "release_sha256",
                     "issued_at", "expires_at", "expected_agent_ids")},
                 "local_hybrid_agent_id": hybrid, "product_identity": [uid, gid],
                 "product_file_journal_sha256": None,
                 "planned_paths": paths, "restart_required": restart_required,
                 "live_no_drain_authorized": False}
    admission_digest = _write_admission(workspace, admission)
    with lease.retain_installed_host_scope(**options) as scope:
        _require_retained_admission(scope, options)
        if restart_required and not callable(scope.get("restart_control_plane")):
            raise InstalledTransactionBlocked("retained_restart_owner_missing")
        scope["checkpoint"]()
        operator_review = _load("game-uptime-operational-release-review.py")
        proof = operator_review.verify_reviewed_artifact(TARGET)
        if (proof.get("artifact_origin_verified") is not True
                or proof.get("target_tree_bound_to_signed_tar") is not True
                or proof.get("verified_archive_sha256") != digest):
            raise InstalledTransactionBlocked("signed_target_changed_under_retained_scope")
        # Re-read the reviewed expectations and the actual game witnesses
        # while the local scope is held. A new active set cannot be adopted.
        inputs, inputs_sha256 = operator_review.read_operational_inputs(INSTALLED, TARGET, proof)
        if inputs_sha256 != review.get("reviewed_operational_inputs_sha256"):
            raise InstalledTransactionBlocked("reviewed_operational_inputs_changed")
        retained_review = preflight.preflight(INSTALLED, TARGET, **inputs)
        if (retained_review.get("release_impact") or {}).get("installed_baseline_review") != baseline:
            raise InstalledTransactionBlocked("signed_installed_baseline_changed")
        for field in ("handoff_witness", "operational_coverage", "compatibility_gate",
                      "supervisor_pin_evidence"):
            if retained_review.get(field) != review.get(field):
                raise InstalledTransactionBlocked("reviewed_operational_evidence_changed:" + field)
        _require_forward_version(INSTALLED, TARGET)
        scope["checkpoint"]()
        engine = _engine(module, workspace, (uid, gid), scope, digest, tx)
        # Recheck both classifiers and signed binding immediately before snapshot.
        impact = preflight.plan.analyze(INSTALLED, TARGET)
        if impact.get("installed_baseline_review") != baseline:
            raise InstalledTransactionBlocked("signed_installed_baseline_changed")
        if _select_candidate({"release_impact": impact,
                              "operational_release_review": proof}) != (digest, paths, restart_required):
            raise InstalledTransactionBlocked("exact_file_plan_changed")
        if restart_required:
            engine.prepare_control_plane(impact["control_plane_restart_plan"])
        else:
            engine.prepare(paths)
        if engine.requires_control_plane_restart() is not restart_required:
            raise InstalledTransactionBlocked("product_journal_restart_mode_mismatch")
        report = {"kind": "DSM928InstalledUptimeTransaction", "schema_version": 2,
                  "scope": {key: options[key] for key in ("transaction_id", "release_sha256",
                      "issued_at", "expires_at", "expected_agent_ids")},
                  "local_hybrid_agent_id": hybrid,
                  "product_file_journal_sha256": engine.journal_digest(),
                  "product_identity": [uid, gid], "recovery_mode": "product_transaction",
                  "live_no_drain_authorized": False}
        if _read_inspection_json(workspace / "admission.json") != (admission, admission_digest):
            raise InstalledTransactionBlocked("durable_admission_record_changed")
        _write_status(workspace, report, "prepared")
        try:
            outcome = _execute_file_transaction(engine, scope, restart_required=restart_required,
                                                cache_policy=_verify_live_cache_policy)
        except Exception:
            _write_status(workspace, report, "manual_recovery_required")
            raise
        terminal = _write_status(workspace, report, outcome)
        # Finalize within the SAME admission and retained SSH sessions.
        # Never drop the HTTP/Worker/Agent barriers merely to change mode.
        _require_retained_admission(scope, options)
        if _read_inspection_json(workspace / "admission.json") != (admission, admission_digest):
            raise InstalledTransactionBlocked("durable_admission_record_changed")
        if engine.journal_digest() != report["product_file_journal_sha256"]:
            raise InstalledTransactionBlocked("product_file_journal_changed")
        if engine.requires_control_plane_restart() is not restart_required:
            raise InstalledTransactionBlocked("product_journal_restart_mode_mismatch")
        engine.verify_terminal(outcome)
        _verify_terminal_restart(scope, restart_required, outcome)
        if restart_required:
            _verify_live_cache_policy()
        _advance_verified_baseline(outcome, digest, tx, scope["checkpoint"])
        result = scope["finalize_terminal"](terminal)
        if result.get("status") != "installed_terminal_holds_released":
            raise InstalledTransactionBlocked("terminal_release_incomplete")
    return {"status": outcome, "transaction_id": tx, "game_drain_performed": False,
            "terminal_holds_released": True}


def _validate_recovery_report_evidence(report, tx):
    """Validate historical evidence without treating it as an active lease."""
    if (type(tx) is not str or not re.fullmatch(r"[0-9a-f]{32}", tx)
            or type(report) is not dict or set(report) not in ({
                "kind", "schema_version", "scope", "local_hybrid_agent_id",
                "product_file_journal_sha256", "product_identity",
                "live_no_drain_authorized", "status"}, {
                "kind", "schema_version", "scope", "local_hybrid_agent_id",
                "product_file_journal_sha256", "product_identity", "recovery_mode",
                "live_no_drain_authorized", "status"})
            or report["kind"] != "DSM928InstalledUptimeTransaction"
            or report["schema_version"] != 2
            or report["live_no_drain_authorized"] is not False
            or report["status"] not in ("prepared", "verified", "rolled_back", "recovered_rollback",
                                        "manual_recovery_required")):
        raise InstalledTransactionBlocked("installed_recovery_journal_invalid_or_manual_review_required")
    recovery_mode = report.get("recovery_mode", "product_transaction")
    if recovery_mode not in ("product_transaction", "admission_only"):
        raise InstalledTransactionBlocked("installed_recovery_mode_invalid")
    scope = report["scope"]
    identity = report["product_identity"]
    if (type(scope) is not dict or set(scope) != {
            "transaction_id", "release_sha256", "issued_at", "expires_at",
            "expected_agent_ids"}
            or scope["transaction_id"] != tx
            or any(type(x) is not str or not re.fullmatch(r"[0-9a-f]{64}", x)
                   for x in (scope["release_sha256"], report["product_file_journal_sha256"]))
            or type(scope["issued_at"]) is not int or type(scope["expires_at"]) is not int
            or not 0 < scope["issued_at"] < scope["expires_at"] <= scope["issued_at"] + 900
            or type(identity) is not list or len(identity) != 2
            or any(type(x) is not int or x <= 0 for x in identity)):
        raise InstalledTransactionBlocked("installed_recovery_binding_or_lease_invalid")
    ids = scope["expected_agent_ids"]
    if (type(ids) is not list or not 1 <= len(ids) <= 64
            or any(type(x) is not str or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}", x) for x in ids)
            or ids != sorted(set(ids))
            or report["local_hybrid_agent_id"] not in ids):
        raise InstalledTransactionBlocked("installed_recovery_inventory_invalid")
    return {**scope, "local_hybrid_agent_id": report["local_hybrid_agent_id"],
            "expected_controller_uid": identity[0], "expected_worker_uid": identity[0],
            "recovery_mode": recovery_mode}


def _validate_recovery_report(report, tx, now):
    """Recovery never adopts a new release, inventory or lease window."""
    options = _validate_recovery_report_evidence(report, tx)
    if report["status"] == "manual_recovery_required":
        raise InstalledTransactionBlocked("installed_recovery_journal_invalid_or_manual_review_required")
    if not options["issued_at"] <= now < options["expires_at"]:
        raise InstalledTransactionBlocked("installed_recovery_binding_or_lease_invalid")
    return {**options, "recover_existing": True, "operator_reviewed": True}


def _read_recovery_report(workspace):
    _trusted(workspace, directory=True)
    if stat.S_IMODE(workspace.lstat().st_mode) != 0o700:
        raise InstalledTransactionBlocked("installed_recovery_workspace_not_private")
    path = workspace / "game-uptime-transaction.json"
    _trusted(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        def fingerprint(item):
            return (item.st_dev, item.st_ino, item.st_uid, item.st_mode, item.st_nlink,
                    item.st_size, item.st_mtime_ns, item.st_ctime_ns)
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1
                or not 0 < before.st_size <= 65536
                or fingerprint(before) != fingerprint(path.lstat())):
            raise InstalledTransactionBlocked("installed_recovery_journal_untrusted")
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(65537)
        if (len(raw) != before.st_size or fingerprint(before) != fingerprint(os.fstat(fd))
                or fingerprint(before) != fingerprint(path.lstat())):
            raise InstalledTransactionBlocked("installed_recovery_journal_changed")
    finally:
        os.close(fd)
    report = json.loads(raw)
    if raw != (json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n").encode():
        raise InstalledTransactionBlocked("installed_recovery_journal_not_canonical")
    return report, hashlib.sha256(raw).hexdigest()


def _read_admission(workspace, tx):
    """Read the immutable pre-PREPARE manifest used to recover partial admission."""
    _trusted(workspace, directory=True)
    path = workspace / "admission.json"
    _trusted(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        fingerprint = lambda item: (item.st_dev, item.st_ino, item.st_uid, item.st_mode,
            item.st_nlink, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1
                or not 0 < before.st_size <= 65536
                or fingerprint(before) != fingerprint(path.lstat())):
            raise InstalledTransactionBlocked("distributed_admission_manifest_untrusted")
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(65537)
        if (len(raw) != before.st_size or fingerprint(before) != fingerprint(os.fstat(fd))
                or fingerprint(before) != fingerprint(path.lstat())):
            raise InstalledTransactionBlocked("distributed_admission_manifest_changed")
    finally:
        os.close(fd)
    manifest = json.loads(raw)
    if raw != (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode():
        raise InstalledTransactionBlocked("distributed_admission_manifest_not_canonical")
    _validate_admission_evidence(manifest, tx)
    if not manifest["scope"]["issued_at"] <= int(time.time()) < manifest["scope"]["expires_at"]:
        raise InstalledTransactionBlocked("distributed_admission_scope_invalid_or_expired")
    return manifest, hashlib.sha256(raw).hexdigest()


def _validate_admission_evidence(manifest, tx):
    """Immutable admission shape, independent of whether its window elapsed."""
    fields = {"kind", "schema_version", "scope", "local_hybrid_agent_id",
              "product_identity", "product_file_journal_sha256", "planned_paths",
              "restart_required", "live_no_drain_authorized"}
    if (type(manifest) is not dict or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] not in (1, 2)
            or set(manifest) != (fields | {"baseline_sha256"} if manifest["schema_version"] == 2 else fields)
            or manifest["kind"] != "DSM928InstalledAdmission"
            or (manifest["schema_version"] == 2 and
                (type(manifest["baseline_sha256"]) is not str
                 or not re.fullmatch(r"[0-9a-f]{64}", manifest["baseline_sha256"])))
            or manifest["live_no_drain_authorized"] is not False
            or manifest["product_file_journal_sha256"] is not None):
        raise InstalledTransactionBlocked("distributed_admission_manifest_invalid")
    scope = manifest["scope"]
    if (type(scope) is not dict or set(scope) != {
            "transaction_id", "release_sha256", "issued_at", "expires_at", "expected_agent_ids"}
            or scope["transaction_id"] != tx
            or type(scope["release_sha256"]) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", scope["release_sha256"])
            or type(scope["issued_at"]) is not int or type(scope["expires_at"]) is not int
            or not 0 < scope["issued_at"] < scope["expires_at"] <= scope["issued_at"] + 900
            or type(scope["expected_agent_ids"]) is not list
            or not 1 <= len(scope["expected_agent_ids"]) <= 64
            or any(type(item) is not str or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}", item)
                   for item in scope["expected_agent_ids"])
            or scope["expected_agent_ids"] != sorted(set(scope["expected_agent_ids"]))
            or manifest["local_hybrid_agent_id"] not in scope["expected_agent_ids"]
            or type(manifest["product_identity"]) is not list
            or len(manifest["product_identity"]) != 2
            or any(type(item) is not int or item <= 0 for item in manifest["product_identity"])
            or type(manifest["planned_paths"]) is not list
            or type(manifest["restart_required"]) is not bool):
        raise InstalledTransactionBlocked("distributed_admission_scope_invalid_or_expired")
    return manifest


def _recover_partial_admission(tx, workspace):
    """Reconcile PREPARE-only participants and close the exact transaction.

    The durable apply marker is written immediately before the first product
    mutation. Its absence proves this recovery path may abort admission without
    touching product files; any ambiguity or expiry remains blocked.
    """
    manifest, admission_sha = _read_admission(workspace, tx)
    report_path = workspace / "game-uptime-transaction.json"
    existing_report = existing_terminal = None
    if os.path.lexists(report_path):
        existing_report, existing_terminal = _read_recovery_report(workspace)
        if (existing_report.get("recovery_mode") != "admission_only"
                or existing_report.get("status") != "recovered_rollback"
                or existing_report.get("product_file_journal_sha256") != admission_sha
                or existing_report.get("scope") != manifest["scope"]
                or existing_report.get("local_hybrid_agent_id") != manifest["local_hybrid_agent_id"]
                or existing_report.get("product_identity") != manifest["product_identity"]):
            raise InstalledTransactionBlocked("partial_admission_terminal_journal_mismatch")
    apply_path = STATE / ("distributed-apply-started-" + tx + ".json")
    if os.path.lexists(apply_path):
        raise InstalledTransactionBlocked("product_mutation_without_transaction_journal")
    options = dict(manifest["scope"])
    options.update(local_hybrid_agent_id=manifest["local_hybrid_agent_id"],
                   expected_controller_uid=manifest["product_identity"][0],
                   expected_worker_uid=manifest["product_identity"][0],
                   recover_existing=True, operator_reviewed=True)
    review = _load("game-uptime-operational-release-review.py").verify_reviewed_artifact(TARGET)
    if (review.get("artifact_origin_verified") is not True
            or review.get("target_tree_bound_to_signed_tar") is not True
            or review.get("verified_archive_sha256") != options["release_sha256"]):
        raise InstalledTransactionBlocked("original_signed_recovery_payload_unverified")
    lease = _load("game-uptime-local-scope-lease.py")
    with lease.retain_installed_host_scope(**options) as scope:
        _require_retained_admission(scope, options)
        scope["checkpoint"]()
        if os.path.lexists(apply_path):
            raise InstalledTransactionBlocked("product_mutation_marker_appeared_during_recovery")
        report = existing_report or {"kind": "DSM928InstalledUptimeTransaction", "schema_version": 2,
                  "scope": {key: options[key] for key in ("transaction_id", "release_sha256",
                      "issued_at", "expires_at", "expected_agent_ids")},
                  "local_hybrid_agent_id": options["local_hybrid_agent_id"],
                  "product_file_journal_sha256": admission_sha,
                  "product_identity": manifest["product_identity"],
                  "recovery_mode": "admission_only",
                  "live_no_drain_authorized": False}
        terminal = existing_terminal or _write_status(workspace, report, "recovered_rollback")
        result = scope["finalize_terminal"](terminal)
        if result.get("status") != "installed_terminal_holds_released":
            raise InstalledTransactionBlocked("partial_admission_terminal_release_incomplete")
    return {"status": "recovered_rollback", "transaction_id": tx,
            "product_mutation_started": False, "game_drain_performed": False,
            "terminal_holds_released": True}


def recover(tx):
    """Reacquire only the original, still valid installed recovery scope.

    No fresh hold, lease extension, ordinary updater, or decision reversal.
    Missing/expired/partially released evidence stays for manual review.
    """
    _require_trusted_snapshot(TARGET)
    with _installed_runtime_imports():
        return _recover_installed(tx)


def _recover_installed(tx):
    if type(tx) is not str or not re.fullmatch(r"[0-9a-f]{32}", tx):
        raise InstalledTransactionBlocked("invalid_installed_recovery_transaction")
    workspace = STATE / ("transaction-" + tx)
    if not os.path.lexists(workspace / "game-uptime-transaction.json"):
        return _recover_partial_admission(tx, workspace)
    report, terminal = _read_recovery_report(workspace)
    options = _validate_recovery_report(report, tx, int(time.time()))
    if options.pop("recovery_mode") == "admission_only":
        return _recover_partial_admission(tx, workspace)
    digest = options["release_sha256"]
    review = _load("game-uptime-operational-release-review.py").verify_reviewed_artifact(TARGET)
    if (review.get("artifact_origin_verified") is not True
            or review.get("target_tree_bound_to_signed_tar") is not True
            or review.get("verified_archive_sha256") != digest):
        raise InstalledTransactionBlocked("original_signed_recovery_payload_unverified")
    lease = _load("game-uptime-local-scope-lease.py")
    module = _load("game-uptime-file-transaction.py")
    with lease.retain_installed_host_scope(**options) as scope:
        _require_retained_admission(scope, options)
        if _read_recovery_report(workspace) != (report, terminal):
            raise InstalledTransactionBlocked("installed_recovery_journal_changed")
        engine = _engine(module, workspace, tuple(report["product_identity"]), scope, digest, tx)
        if engine.journal_digest() != report["product_file_journal_sha256"]:
            raise InstalledTransactionBlocked("product_file_journal_changed")
        outcome = report["status"]
        restart_required = engine.requires_control_plane_restart()
        if restart_required:
            _verify_live_cache_policy()
        if outcome == "prepared":
            for prefix in ("terminal-", "terminal-confirmation-", "released-"):
                if os.path.lexists(STATE / (prefix + tx + ".json")):
                    raise InstalledTransactionBlocked("existing_terminal_decision_requires_review")
            # The before/after file journal handles an interrupted mixed
            # state. A failed rollback keeps the prepared journal and holds.
            count = _restart_count(scope)
            if not restart_required and count:
                raise InstalledTransactionBlocked("unexpected_static_restart_receipts")
            if restart_required and count == 2:
                # Both restart transitions are already durable. Never apply a
                # third restart or change files behind the recorded daemons.
                engine.verify_terminal("recovered_rollback")
            else:
                engine.rollback()
                if restart_required:
                    _restart_verified(scope)
            outcome = "recovered_rollback"
            engine.verify_terminal(outcome)
            _verify_terminal_restart(scope, restart_required, outcome)
            scope["checkpoint"]()
            terminal = _write_status(workspace, report, outcome)
        else:
            # An already durable decision is immutable; only finish it.
            engine.verify_terminal(outcome)
            _verify_terminal_restart(scope, restart_required, outcome)
        scope["checkpoint"]()
        if restart_required:
            _verify_live_cache_policy()
        _advance_verified_baseline(outcome, digest, tx, scope["checkpoint"])
        result = scope["finalize_terminal"](terminal)
        if result.get("status") != "installed_terminal_holds_released":
            raise InstalledTransactionBlocked("terminal_release_incomplete")
    return {"status": outcome, "transaction_id": tx, "game_drain_performed": False,
            "terminal_holds_released": True}


# #1162: observation only; deliberately not a recovery entrypoint.
_INSPECT_HOLD = Path("/run/capivara-dsm/no-drain-maintenance.json")


def _read_inspection_json(path, *, mode=0o600, owner=0, maximum=65536):
    """Bounded no-follow read with exact root-owned canonical evidence."""
    try:
        parent = path.parent.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != owner
            or parent.st_mode & 0o022):
        raise InstalledTransactionBlocked("inspection_evidence_parent_untrusted")
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        def fingerprint(info):
            return (info.st_dev, info.st_ino, info.st_uid, info.st_mode,
                    info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != owner
                or stat.S_IMODE(opened.st_mode) != mode or opened.st_nlink != 1
                or not 0 < opened.st_size <= maximum
                or fingerprint(before) != fingerprint(opened)):
            raise InstalledTransactionBlocked("inspection_evidence_untrusted")
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(maximum + 1)
        if (len(raw) != opened.st_size
                or fingerprint(os.fstat(fd)) != fingerprint(opened)
                or fingerprint(path.lstat()) != fingerprint(opened)):
            raise InstalledTransactionBlocked("inspection_evidence_changed")
    finally:
        os.close(fd)
    value = json.loads(raw)
    if (type(value) is not dict
            or raw != (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()):
        raise InstalledTransactionBlocked("inspection_evidence_not_canonical")
    return value, hashlib.sha256(raw).hexdigest()


def _historical_quiescence_receipts(scope, hybrid, receipts):
    """Match only Controller-persisted evidence, not present remote state."""
    ids = scope["expected_agent_ids"]
    binding = {key: scope[key] for key in ("transaction_id", "release_sha256",
                                           "issued_at", "expires_at")}
    if set(receipts) != set(ids):
        raise InstalledTransactionBlocked("inspection_receipt_inventory_mismatch")

    def canonical(value):
        return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()

    states = {}
    for agent in ids:
        record = receipts[agent]
        if record is None:
            states[agent] = "missing"
            continue
        body = record[0]
        if agent == hybrid:
            expected = {
                "kind": "DSM928ControllerQuiescenceAck", "schema_version": 1,
                **binding, "local_hybrid_agent_id": hybrid, "expected_agent_ids": ids,
                "controller_registry_inventory_matched": True,
                "controller_worker_flocks_retained": True,
                "managed_mutator_coverage_clear": True, "managed_systemd_work_quiescent": True,
                "live_no_drain_authorized": False,
            }
        else:
            recovery = body.get("recovery_scope")
            if type(recovery) is not bool:
                raise InstalledTransactionBlocked("inspection_remote_ack_binding_mismatch")
            ack = {
                "kind": "DSM928AgentQuiescenceAck", "schema_version": 1,
                **binding, "agent_id": agent, "expected_agent_ids": ids,
                "cooperating_local_lock_families_retained": 2,
                "persistent_hold_prepared": True, "managed_systemd_work_quiescent": True,
                "managed_cron_inventory_clear": True, "live_no_drain_authorized": False,
            }
            expected = {
                "kind": "DSM928ControllerReceivedAgentAck", "schema_version": 1,
                **binding, "agent_id": agent, "recovery_scope": recovery,
                "ack": {**ack, "sha256": hashlib.sha256(canonical(ack)).hexdigest()},
                "live_no_drain_authorized": False,
            }
        if canonical(body) != canonical(expected):
            raise InstalledTransactionBlocked("inspection_quiescence_ack_binding_mismatch")
        states[agent] = "historical_match"
    return states


def _classify_recovery_evidence(tx, records, *, now, boot_id):
    """Classify local records only. A positive match never authorizes recovery."""
    if type(tx) is not str or not re.fullmatch(r"[0-9a-f]{32}", tx):
        raise InstalledTransactionBlocked("invalid_installed_recovery_transaction")
    admission = records["admission"]
    if admission is None:
        raise InstalledTransactionBlocked("immutable_admission_evidence_missing")
    manifest, admission_sha = admission
    _validate_admission_evidence(manifest, tx)
    scope = manifest["scope"]
    digest, ids = scope["release_sha256"], scope["expected_agent_ids"]
    hybrid = manifest["local_hybrid_agent_id"]
    binding = {key: scope[key] for key in ("transaction_id", "release_sha256",
                                          "issued_at", "expires_at")}
    expected_distributed = {"kind": "DSM928DistributedTransaction", "schema_version": 1,
                            **binding, "participant_agent_ids": ids,
                            "local_hybrid_agent_id": hybrid,
                            "standalone_agent_ids": sorted(set(ids) - {hybrid}),
                            "live_no_drain_authorized": False}
    receipt_states = _historical_quiescence_receipts(scope, hybrid, records["quiescence_receipts"])
    distributed = records["distributed"]
    if distributed is not None and distributed[0] != expected_distributed:
        raise InstalledTransactionBlocked("inspection_distributed_binding_mismatch")
    for name, phase in (("prepared", "prepared"), ("apply", "apply_started")):
        value = records[name]
        expected = {"kind": "DSM928DistributedPhase", "schema_version": 1,
                    "transaction_id": tx, "release_sha256": digest,
                    "participant_agent_ids": ids, "phase": phase,
                    "live_no_drain_authorized": False}
        if value is not None and (distributed is None or value[0] != expected):
            raise InstalledTransactionBlocked("inspection_phase_binding_mismatch")
    if records["apply"] is not None and records["prepared"] is None:
        raise InstalledTransactionBlocked("inspection_apply_without_prepare")

    report_status, report_sha = None, None
    if records["report"] is not None:
        report, report_sha = records["report"]
        _validate_recovery_report_evidence(report, tx)
        if (report["scope"] != scope or report["local_hybrid_agent_id"] != hybrid
                or report["product_identity"] != manifest["product_identity"]):
            raise InstalledTransactionBlocked("inspection_product_journal_binding_mismatch")
        if report.get("recovery_mode", "product_transaction") == "admission_only":
            if (report["status"] != "recovered_rollback" or records["apply"] is not None
                    or report["product_file_journal_sha256"] != admission_sha):
                raise InstalledTransactionBlocked("inspection_admission_terminal_mismatch")
        elif records["prepared"] is None:
            raise InstalledTransactionBlocked("inspection_product_journal_without_prepare")
        report_status = report["status"]

    local_states = {}
    for name, kind, expected_extra in (
            ("pending", "CapivaraDSMNoDrainPendingJournal",
             {"state": "prepared_requires_distributed_fence", "live_no_drain_authorized": False}),
            ("hold", "CapivaraDSMNoDrainMaintenanceHold", {})):
        value = records[name]
        if value is None:
            local_states[name] = "missing"
            continue
        body = value[0]
        other_tx = body.get("transaction_id")
        if type(other_tx) is not str or not re.fullmatch(r"[0-9a-f]{32}", other_tx):
            raise InstalledTransactionBlocked("inspection_local_sentinel_invalid")
        observed_binding = {"transaction_id": other_tx, "issued_at": body.get("issued_at"),
                            "expires_at": body.get("expires_at")}
        if (body != {"kind": kind, "schema_version": 1, **observed_binding, **expected_extra}
                or any(type(observed_binding[k]) is not int for k in ("issued_at", "expires_at"))
                or not 0 < observed_binding["issued_at"] < observed_binding["expires_at"]
                    <= observed_binding["issued_at"] + 900):
            raise InstalledTransactionBlocked("inspection_local_sentinel_invalid")
        if other_tx != tx:
            local_states[name] = "other_transaction"
        elif any(observed_binding[k] != scope[k] for k in observed_binding):
            raise InstalledTransactionBlocked("inspection_local_sentinel_binding_mismatch")
        else:
            local_states[name] = "matched"

    for name, expected in (
            ("binding", {"kind": "CapivaraDSMNoDrainReleaseBinding", "schema_version": 1,
                         **binding, "scope": "root_pinned_release_identity_only",
                         "live_no_drain_authorized": False}),
            ("inventory", {"kind": "DSM928OperatorAgentInventory", "schema_version": 1,
                           **binding, "agent_ids": ids})):
        value = records[name]
        if value is None:
            local_states[name] = "missing"
        elif value[0] == expected:
            local_states[name] = "matched"
        elif (type(value[0].get("transaction_id")) is str
                and re.fullmatch(r"[0-9a-f]{32}", value[0]["transaction_id"])
                and value[0]["transaction_id"] != tx):
            local_states[name] = "other_transaction"
        else:
            raise InstalledTransactionBlocked("inspection_local_" + name + "_binding_mismatch")

    witness = records["game_witness"]
    boot_state = "unobserved"
    if witness is not None:
        body = witness[0]
        snapshot = body.get("snapshot")
        if (type(snapshot) is not dict or set(snapshot) != {"boot_id", "units"}
                or type(snapshot["units"]) is not list
                or type(snapshot["boot_id"]) is not str
                or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", snapshot["boot_id"])
                or body != {"kind": "DSM928InstalledGameIdentityWitness", "schema_version": 1,
                            "transaction_id": tx, "release_sha256": digest, "agent_id": hybrid,
                            "snapshot": snapshot, "live_no_drain_authorized": False}):
            raise InstalledTransactionBlocked("inspection_game_witness_binding_mismatch")
        boot_state = "same_boot" if snapshot["boot_id"] == boot_id else "boot_changed"

    archive = records["archive"]
    if archive is not None:
        value = archive[0]
        if (report_status not in ("verified", "rolled_back", "recovered_rollback")
                or value.get("kind") not in ("DSM928ArchivedInstalledHold", "DSM928ArchivedControllerRebootHold")
                or type(value.get("schema_version")) is not int or value.get("schema_version") != 1 or value.get("transaction_id") != tx
                or value.get("outcome") != report_status or value.get("journal_sha256") != report_sha
                or value.get("live_no_drain_authorized") is not False
                or type(value.get("evidence")) is not dict):
            raise InstalledTransactionBlocked("inspection_local_archive_binding_mismatch")
        clock = {key: scope[key] for key in ("transaction_id", "issued_at", "expires_at")}
        archived_expected = {
            "no-drain-maintenance.json": {"kind": "CapivaraDSMNoDrainMaintenanceHold",
                                          "schema_version": 1, **clock},
            "no-drain-pending.json": {"kind": "CapivaraDSMNoDrainPendingJournal",
                                     "schema_version": 1, **clock,
                                     "state": "prepared_requires_distributed_fence",
                                     "live_no_drain_authorized": False},
            "no-drain-release-binding.json": {"kind": "CapivaraDSMNoDrainReleaseBinding",
                                              "schema_version": 1, **binding,
                                              "scope": "root_pinned_release_identity_only",
                                              "live_no_drain_authorized": False},
            "no-drain-agent-inventory.json": {"kind": "DSM928OperatorAgentInventory",
                                              "schema_version": 1, **binding, "agent_ids": ids},
        }
        if value["kind"] == "DSM928ArchivedControllerRebootHold":
            # Record the observed absence, never fabricate the original volatile bytes.
            reboot = value.get("reboot_observation")
            rollback = report_status in ("rolled_back", "recovered_rollback")
            reboot_fields = {"original_boot_id", "observed_boot_id", "game_witness_sha256", "volatile_hold"}
            if rollback:
                reboot_fields |= {"baseline_sha256", "admission_sha256"}
            if (witness is None
                    or (rollback and (manifest["schema_version"] != 2
                        or manifest["baseline_sha256"] == digest
                        or report.get("recovery_mode", "product_transaction") != "product_transaction"
                        or type(reboot) is not dict
                        or reboot.get("baseline_sha256") != manifest["baseline_sha256"]
                        or reboot.get("admission_sha256") != admission_sha))
                    or boot_state != "boot_changed" or local_states["hold"] != "missing"
                    or type(reboot) is not dict
                    or set(reboot) != reboot_fields
                    or reboot["original_boot_id"] != witness[0]["snapshot"]["boot_id"]
                    or type(reboot["observed_boot_id"]) is not str
                    or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", reboot["observed_boot_id"])
                    or reboot["observed_boot_id"] == reboot["original_boot_id"]
                    or reboot["game_witness_sha256"] != witness[1]
                    or reboot["volatile_hold"] != "observed_absent"
                    or set(value) != {"kind", "schema_version", "transaction_id", "outcome",
                                      "journal_sha256", "evidence", "live_no_drain_authorized", "reboot_observation"}):
                raise InstalledTransactionBlocked("inspection_reboot_archive_binding_mismatch")
            del archived_expected["no-drain-maintenance.json"]
        if set(value["evidence"]) != set(archived_expected):
            raise InstalledTransactionBlocked("inspection_local_archive_evidence_incomplete")
        for name, expected in archived_expected.items():
            content = json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
            if value["evidence"][name] != {"content": content,
                                          "sha256": hashlib.sha256(content.encode()).hexdigest()}:
                raise InstalledTransactionBlocked("inspection_local_archive_evidence_mismatch")

    lease = ("not_yet_valid" if now < scope["issued_at"] else
             "expired" if now >= scope["expires_at"] else "original_window_open")
    terminal = report_status in ("verified", "rolled_back", "recovered_rollback")
    phase = ("terminal_journal_recorded" if terminal else
             "apply_started" if records["apply"] is not None else
             "prepared" if records["prepared"] is not None else
             "partial_prepare" if distributed is not None else "admission_registered")
    blockers = ["remote_participant_state_not_verified", "retained_fences_not_verified",
                "product_and_daemon_state_not_verified"]
    if lease != "original_window_open":
        blockers.append("original_lease_" + lease)
    if boot_state != "same_boot":
        blockers.append("original_boot_" + boot_state)
    if report_status == "manual_recovery_required":
        blockers.append("product_manual_recovery_required")
    if records["apply"] is not None and report_status is None:
        blockers.append("apply_marker_without_product_journal")
    for name, state in local_states.items():
        if state != "matched":
            blockers.append("local_" + name + "_" + state)
    if archive is not None and "matched" in local_states.values():
        blockers.append("local_archive_with_remaining_sentinel")
    if any(state == "missing" for state in receipt_states.values()):
        blockers.append("historical_quiescence_receipts_incomplete")
    if terminal:
        blockers.append("terminal_release_requires_participant_reconciliation")
    return {"status": "inspection_only", "transaction_id": tx,
            "release_sha256": digest, "expected_agent_count": len(ids),
            "phase": phase, "journal_status": report_status, "local_report_sha256": report_sha,
            "historical_quiescence_receipts": receipt_states,
            "current_remote_quiescence_verified": False,
            "lease_state": lease, "boot_state": boot_state,
            "local_pending_state": local_states["pending"],
            "local_hold_state": local_states["hold"],
            "local_release_binding_state": local_states["binding"],
            "local_inventory_state": local_states["inventory"],
            "local_archive_observed": archive is not None,
            "local_archive_kind": archive[0]["kind"] if archive is not None else None,
            "admission_baseline_sha256": manifest.get("baseline_sha256"),
            "admission_sha256": admission_sha,
            "local_archive_sha256": archive[1] if archive is not None else None,
            "blockers": sorted(blockers), "recovery_authorized": False,
            "live_no_drain_authorized": False, "hold_release_performed": False,
            "lease_renewed": False, "remote_release_verified": False}


def _recovery_readers(tx):
    """Fixed root paths shared by inspection and archived terminal completion."""
    if type(tx) is not str or not re.fullmatch(r"[0-9a-f]{32}", tx):
        raise InstalledTransactionBlocked("invalid_installed_recovery_transaction")
    _trusted(Path("/run"), directory=True)
    workspace = STATE / ("transaction-" + tx)
    _trusted(workspace, directory=True)
    if stat.S_IMODE(workspace.lstat().st_mode) != 0o700:
        raise InstalledTransactionBlocked("installed_recovery_workspace_not_private")
    paths = {
        "admission": (workspace / "admission.json", 0o600),
        "report": (workspace / "game-uptime-transaction.json", 0o600),
        "distributed": (STATE / ("distributed-transaction-" + tx + ".json"), 0o600),
        "prepared": (STATE / ("distributed-prepared-" + tx + ".json"), 0o600),
        "apply": (STATE / ("distributed-apply-started-" + tx + ".json"), 0o600),
        "game_witness": (STATE / ("game-witness-" + tx + ".json"), 0o600),
        "archive": (STATE / ("released-" + tx + ".json"), 0o600),
        "pending": (STATE / "no-drain-pending.json", 0o600),
        "binding": (STATE / "no-drain-release-binding.json", 0o644),
        "inventory": (STATE / "no-drain-agent-inventory.json", 0o600),
        "hold": (_INSPECT_HOLD, 0o644),
    }
    def read_all():
        records = {name: _read_inspection_json(path, mode=mode)
                   for name, (path, mode) in paths.items()}
        if records["admission"] is None:
            raise InstalledTransactionBlocked("immutable_admission_evidence_missing")
        manifest = records["admission"][0]
        _validate_admission_evidence(manifest, tx)
        hybrid = manifest["local_hybrid_agent_id"]
        records["quiescence_receipts"] = {
            agent: _read_inspection_json(
                STATE / (("distributed-local-ack-" + tx + ".json") if agent == hybrid
                         else ("distributed-ack-" + tx + "-" + agent + ".json")))
            for agent in manifest["scope"]["expected_agent_ids"]}
        return records
    def read_boot():
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot):
            raise InstalledTransactionBlocked("inspection_current_boot_unverified")
        return boot
    return paths, read_all, read_boot


def _inspect_product_journal_binding(records, product):
    """Observe journal identity only; never read or recover installed files."""
    manifest = records["admission"][0]
    report = records["report"][0] if records["report"] is not None else None
    admission_only = report is not None and report.get("recovery_mode") == "admission_only"
    if product is None:
        if report is not None and not admission_only:
            return "missing_for_report"
        return "not_observed"
    value, digest = product
    entries = value.get("entries")
    planned = manifest["planned_paths"]
    if (set(value) != {"kind", "schema_version", "transaction_id", "release_sha256",
                      "entries", "product_identity", "installed_execution",
                      "live_no_drain_authorized"}
            or value["kind"] != "DSM928ProductFileTransaction"
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or value["transaction_id"] != manifest["scope"]["transaction_id"]
            or value["release_sha256"] != manifest["scope"]["release_sha256"]
            or value["product_identity"] != manifest["product_identity"]
            or value["installed_execution"] is not True
            or value["live_no_drain_authorized"] is not False
            or type(entries) is not list or not 1 <= len(entries) <= 256
            or any(type(entry) is not dict or set(entry) != {"path", "before", "after"}
                   or type(entry["path"]) is not str for entry in entries)
            or any(type(path) is not str for path in planned)):
        return "admission_binding_conflict"
    paths = [entry["path"] for entry in entries]
    if len(set(paths)) != len(paths) or sorted(paths) != sorted(planned):
        return "admission_plan_conflict"
    if admission_only:
        return "admission_only_with_product_journal"
    if report is None:
        return "admission_match_report_missing"
    if digest != report["product_file_journal_sha256"]:
        return "report_digest_conflict"
    return "report_digest_matched"


def inspect_recovery(tx, *, distributed=False):
    """Read historical facts after expiry/reboot; never acquire or release a fence."""
    _require_trusted_snapshot_code()
    _, read_all, read_boot = _recovery_readers(tx)
    boot, records = read_boot(), read_all()
    result = _classify_recovery_evidence(tx, records, now=int(time.time()), boot_id=boot)
    product_path = STATE / ("transaction-" + tx) / "dsm928-product-files.json"
    product = _read_inspection_json(product_path, maximum=48 * 1024 * 1024)
    product_digest = product[1] if product is not None else None
    product_state = _inspect_product_journal_binding(records, product)
    del product
    result["product_journal_binding_state"] = product_state
    result["product_journal_sha256_observed"] = product_digest
    if product_state not in ("not_observed", "report_digest_matched"):
        result["blockers"].append("product_journal_" + product_state)
    result["blockers"].sort()
    if distributed:
        manifest = records["admission"][0]
        scope = manifest["scope"]
        decision = None
        if result["journal_status"] in ("verified", "rolled_back", "recovered_rollback"):
            decision = {"outcome": result["journal_status"],
                        "journal_sha256": records["report"][1]}
        with _installed_runtime_imports():
            from game_uptime_ssh_transport import inspect_ssh_agent_recovery
            if decision is not None:
                from game_uptime_hold_coordinator import _installed_confirmation, _recovery_bytes
                confirmation = _installed_confirmation(scope, manifest["local_hybrid_agent_id"],
                                                        scope["expected_agent_ids"], **decision)
                result["expected_terminal_confirmation_sha256"] = hashlib.sha256(
                    _recovery_bytes(confirmation)).hexdigest()
            observations = inspect_ssh_agent_recovery(
                scope=scope, local_hybrid_agent_id=manifest["local_hybrid_agent_id"], decision=decision)
        expected = set(scope["expected_agent_ids"]) - {manifest["local_hybrid_agent_id"]}
        if set(observations) != expected:
            raise InstalledTransactionBlocked("inspection_remote_inventory_incomplete")
        result["remote_terminal_observations"] = observations
        if any(value["state"] == "blocked_or_unreachable" for value in observations.values()):
            result["blockers"].append("remote_terminal_inspection_incomplete")
        if any(value["state"] == "archive_matched_sentinels_remaining" for value in observations.values()):
            result["blockers"].append("remote_partial_release_observed")
        if any(value["state"] == "sentinel_conflict" for value in observations.values()):
            result["blockers"].append("remote_sentinel_conflict")
        result["blockers"].sort()
        # These are sequential observations, not a distributed retained fence.
        # They never remove the original recovery blockers or authorize release.
    observed_again = _read_inspection_json(product_path, maximum=48 * 1024 * 1024)
    current_digest = observed_again[1] if observed_again is not None else None
    if current_digest != product_digest or read_all() != records or read_boot() != boot:
        raise InstalledTransactionBlocked("inspection_evidence_changed_during_observation")
    return result


def _review_expired_local_evidence(tx, records, *, now, boot_id):
    """Common historical gates; no admission renewal or product mutation."""
    result = _classify_recovery_evidence(tx, records, now=now, boot_id=boot_id)
    manifest, digest = records["admission"]
    if (manifest["schema_version"] != 2
            or manifest["baseline_sha256"] == manifest["scope"]["release_sha256"]
            or result["lease_state"] != "expired" or records["archive"] is not None
            or records["restart_evidence_present"] is not False
            or any(v != "historical_match" for v in result["historical_quiescence_receipts"].values())
            or any(result[name] != "matched" for name in
                   ("local_pending_state", "local_release_binding_state", "local_inventory_state"))
            or (result["boot_state"], result["local_hold_state"]) not in
               (("same_boot", "matched"), ("boot_changed", "missing"))):
        raise InstalledTransactionBlocked("expired_admission_abort_original_evidence_required")
    scope = manifest["scope"]
    daemon = records["daemon"]
    inventory_sha = daemon[0].get("inventory_sha256") if daemon is not None else None
    expected_daemon = {"kind": "DSM928InstalledDaemonInventoryWitness", "schema_version": 1,
                       **scope, "local_hybrid_agent_id": manifest["local_hybrid_agent_id"],
                       "controller_uid": manifest["product_identity"][0],
                       "inventory_sha256": inventory_sha, "live_no_drain_authorized": False}
    if (type(inventory_sha) is not str or not re.fullmatch(r"[0-9a-f]{64}", inventory_sha)
            or daemon[0] != expected_daemon):
        raise InstalledTransactionBlocked("expired_admission_abort_daemon_witness_unverified")
    return result


def _review_expired_admission_abort(tx, admission_sha256, records, *, now, boot_id):
    """Derive only an admission-only decision; no product transition may exist."""
    result = _review_expired_local_evidence(tx, records, now=now, boot_id=boot_id)
    manifest, digest = records["admission"]
    if (type(admission_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", admission_sha256)
            or digest != admission_sha256 or result["phase"] != "prepared"
            or any(records[name] is not None for name in ("report", "apply"))
            or records["product_present"] is not False):
        raise InstalledTransactionBlocked("expired_admission_abort_original_evidence_required")
    scope = manifest["scope"]
    report = {"kind": "DSM928InstalledUptimeTransaction", "schema_version": 2,
              "scope": scope, "local_hybrid_agent_id": manifest["local_hybrid_agent_id"],
              "product_identity": manifest["product_identity"], "product_file_journal_sha256": digest,
              "recovery_mode": "admission_only", "status": "recovered_rollback",
              "live_no_drain_authorized": False}
    raw = (json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n").encode()
    report_sha = hashlib.sha256(raw).hexdigest()
    candidate = _classify_recovery_evidence(tx, {**records, "report": (report, report_sha)},
                                            now=now, boot_id=boot_id)
    if candidate["phase"] != "terminal_journal_recorded":
        raise InstalledTransactionBlocked("expired_admission_abort_terminal_binding_invalid")
    return report, report_sha


def _require_remote_admission_pending(observations, ids, hybrid):
    if type(observations) is not dict or set(observations) != set(ids) - {hybrid}:
        raise InstalledTransactionBlocked("expired_admission_abort_remote_inventory_incomplete")
    for item in observations.values():
        if (type(item) is not dict or set(item) != {"state", "sentinels", "terminal_matched",
                                                   "confirmation_matched", "archive_matched"}
                or item["state"] != "sentinels_without_terminal"
                or any(item[k] is not False for k in ("terminal_matched", "confirmation_matched", "archive_matched"))
                or type(item["sentinels"]) is not dict
                or set(item["sentinels"]) != {"no-drain-maintenance.json", "no-drain-pending.json",
                                             "no-drain-release-binding.json", "no-drain-agent-inventory.json"}
                or any(v != "matched" for v in item["sentinels"].values())):
            raise InstalledTransactionBlocked("expired_admission_abort_remote_evidence_unverified")


def _record_expired_admission_abort(tx, admission_sha256, *, read, persist, checkpoint, remote_check, now, boot_id):
    original = read()
    report, digest = _review_expired_admission_abort(tx, admission_sha256, original, now=now(), boot_id=boot_id)
    checkpoint()
    remote_check()
    checkpoint()
    if read() != original:
        raise InstalledTransactionBlocked("expired_admission_abort_evidence_changed")
    persist(report)
    checkpoint()
    if read() != {**original, "report": (report, digest)}:
        raise InstalledTransactionBlocked("expired_admission_abort_evidence_changed")
    return {"status": "expired_admission_abort_recorded", "transaction_id": tx,
            "report_sha256": digest, "product_mutation_started": False, "product_changed": False,
            "hold_release_performed": False, "remote_terminal_written": False,
            "lease_renewed": False, "original_game_uptime_verified": False,
            "global_release_verified": False, "live_no_drain_authorized": False}


def _review_expired_restored_product(tx, prepared_sha256, records, *, now, boot_id):
    """Only reconcile an already-restored file-only transaction; no file writes."""
    result = _review_expired_local_evidence(tx, records, now=now, boot_id=boot_id)
    manifest, admission_sha = records["admission"]
    prior = records["report"]
    product = records["product"]
    if (type(prepared_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", prepared_sha256)
            or prior is None or prior[1] != prepared_sha256
            or result["phase"] != "apply_started" or result["journal_status"] != "prepared"
            or prior[0].get("recovery_mode", "product_transaction") != "product_transaction"
            or manifest["restart_required"] is not False or records["product_present"] is not True
            or any(type(path) is not str or path.endswith(".py") for path in manifest["planned_paths"])
            or _inspect_product_journal_binding(records, product) != "report_digest_matched"):
        raise InstalledTransactionBlocked("expired_restored_product_original_evidence_required")
    terminal = {**prior[0], "status": "recovered_rollback"}
    def encoded_digest(value):
        return hashlib.sha256((json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()
    terminal_sha = encoded_digest(terminal)
    receipt = {"kind": "DSM928ExpiredRestoredProductWitness", "schema_version": 1,
               "transaction_id": tx, "admission_sha256": admission_sha,
               "baseline_sha256": manifest["baseline_sha256"],
               "prepared_report_sha256": prepared_sha256, "prepared_report": prior[0],
               "product_file_journal_sha256": product[1], "terminal_report_sha256": terminal_sha,
               "live_no_drain_authorized": False}
    witness = (receipt, encoded_digest(receipt))
    if records["prior_report_witness"] not in (None, witness):
        raise InstalledTransactionBlocked("expired_restored_product_prior_report_conflict")
    candidate = _classify_recovery_evidence(tx, {**records, "report": (terminal, terminal_sha)},
                                           now=now, boot_id=boot_id)
    if candidate["phase"] != "terminal_journal_recorded":
        raise InstalledTransactionBlocked("expired_restored_product_terminal_binding_invalid")
    return terminal, terminal_sha, witness


def _record_expired_restored_product(tx, prepared_sha256, *, read, persist_witness, persist_report,
                                     checkpoint, remote_check, now, boot_id):
    original = read()
    terminal, digest, witness = _review_expired_restored_product(tx, prepared_sha256, original,
                                                                now=now(), boot_id=boot_id)
    checkpoint()
    remote_check()
    checkpoint()
    if read() != original:
        raise InstalledTransactionBlocked("expired_restored_product_evidence_changed")
    # Preserve the original prepared report before atomically replacing it.
    persist_witness(witness[0])
    expected = {**original, "prior_report_witness": witness}
    checkpoint()
    if read() != expected:
        raise InstalledTransactionBlocked("expired_restored_product_evidence_changed")
    remote_check()
    checkpoint()
    if read() != expected:
        raise InstalledTransactionBlocked("expired_restored_product_evidence_changed")
    persist_report(terminal)
    checkpoint()
    if read() != {**expected, "report": (terminal, digest)}:
        raise InstalledTransactionBlocked("expired_restored_product_evidence_changed")
    return {"status": "expired_restored_product_recorded", "transaction_id": tx,
            "report_sha256": digest, "prepared_report_sha256": prepared_sha256,
            "apply_marker_observed": True, "product_changed": False, "hold_release_performed": False,
            "remote_terminal_written": False, "lease_renewed": False, "original_game_uptime_verified": False,
            "global_release_verified": False, "live_no_drain_authorized": False}


def _classify_expired_mixed_product(records, baseline_proof, target_proof, signed, target, actual,
                                    *, metadata, reconcile):
    """Authenticate both immutable states and the exact reverse plan; never write files."""
    manifest, admission_sha = records["admission"]
    product, journal_sha = records["product"]
    if (baseline_proof.get("artifact_origin_verified") is not True
            or baseline_proof.get("target_tree_bound_to_signed_tar") is not True
            or baseline_proof.get("verified_archive_sha256") != manifest["baseline_sha256"]
            or target_proof.get("artifact_origin_verified") is not True
            or target_proof.get("target_tree_bound_to_signed_tar") is not True
            or target_proof.get("verified_archive_sha256") != manifest["scope"]["release_sha256"]
            or _inspect_product_journal_binding(records, records["product"]) != "report_digest_matched"):
        raise InstalledTransactionBlocked("mixed_product_signed_sources_unverified")
    entries = product["entries"]
    paths = [entry["path"] for entry in entries]
    if paths != sorted(paths, key=lambda name: (name in ("version", "release-manifest.json"), name)):
        raise InstalledTransactionBlocked("mixed_product_journal_order_mismatch")
    _validate_static_plan({"operational_release_review": target_proof, "release_impact": {
        "fixed_file_transaction_plan": {"status": "compatible_file_plan_only",
            "bootstrap_installation_required": False, "blockers": [], "changed_paths": paths,
            "file_count": len(paths)}}})
    projected = dict(actual)
    states = {}
    for entry in entries:
        name = entry["path"]
        pair = {}
        if any(not re.fullmatch(r"[A-Za-z0-9_.+-]+", part) or part in (".", "..")
               for part in name.split("/")):
            raise InstalledTransactionBlocked("mixed_product_path_unverified")
        for direction, inventory in (("before", signed), ("after", target)):
            item = entry[direction]
            if (type(item) is not dict or set(item) != {"sha256", "bytes", "mode", "uid", "gid"}
                    or type(item["mode"]) is not int or not 0 <= item["mode"] <= 0o777 or item["mode"] & 0o7133
                    or type(item["sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
                    or type(item["bytes"]) is not str or any(type(item[k]) is not int for k in ("uid", "gid"))
                    or [item["uid"], item["gid"]] != manifest["product_identity"]):
                raise InstalledTransactionBlocked("mixed_product_journal_entry_invalid")
            raw = base64.b64decode(item["bytes"], validate=True)
            pair[direction] = (item["mode"], item["sha256"])
            if (len(raw) > 4 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != item["sha256"]
                    or base64.b64encode(raw).decode("ascii") != item["bytes"]
                    or inventory.get(name) != pair[direction]):
                raise InstalledTransactionBlocked("mixed_product_journal_signed_state_mismatch")
        if (pair["before"] == pair["after"] or pair["before"][0] != pair["after"][0]
                or metadata(name) != (pair["before"][0], *manifest["product_identity"])):
            raise InstalledTransactionBlocked("mixed_product_metadata_or_mode_mismatch")
        found = actual.get(name)
        if found == pair["before"]:
            states[name] = "before"
        elif found == pair["after"]:
            states[name] = "after"
        else:
            raise InstalledTransactionBlocked("mixed_product_unknown_installed_state")
        projected[name] = pair["before"]
    # Normalize only the hypothetical original view, NOT the installed tree.
    # Every unplanned path still has its actual observed value.
    normalized = reconcile(projected, signed, target)
    changed = {name for name in projected.keys() | normalized.keys()
               if projected.get(name) != normalized.get(name)}
    if changed != set(paths):
        raise InstalledTransactionBlocked("mixed_product_exact_plan_mismatch")
    reverse = [name for name in reversed(paths) if states[name] == "after"]
    kind = "all_before" if not reverse else "all_after" if len(reverse) == len(paths) else "mixed"
    result = {"transaction_id": manifest["scope"]["transaction_id"], "admission_sha256": admission_sha,
              "prepared_report_sha256": records["report"][1], "product_journal_sha256": journal_sha,
              "baseline_sha256": manifest["baseline_sha256"], "target_sha256": manifest["scope"]["release_sha256"],
              "product_state": kind, "file_states": states, "rollback_order": reverse}
    digest = hashlib.sha256((json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()
    return {**result, "rollback_plan_sha256": digest}


def _review_expired_rollback_intent(current, reviewed_sha256, existing):
    """Resume only the untouched suffix of the originally reviewed reverse plan."""
    if type(reviewed_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", reviewed_sha256):
        raise InstalledTransactionBlocked("expired_rollback_plan_digest_invalid")
    if existing is None:
        if current["rollback_plan_sha256"] != reviewed_sha256 or not current["rollback_order"]:
            raise InstalledTransactionBlocked("expired_rollback_original_plan_required")
        intent = {"kind": "DSM928ExpiredMixedRollbackIntent", "schema_version": 1,
                  "reviewed_plan": current, "live_no_drain_authorized": False}
    else:
        intent = existing
    if (type(intent) is not dict or set(intent) != {"kind", "schema_version", "reviewed_plan", "live_no_drain_authorized"}
            or intent["kind"] != "DSM928ExpiredMixedRollbackIntent"
            or type(intent["schema_version"]) is not int or intent["schema_version"] != 1
            or intent["live_no_drain_authorized"] is not False or type(intent["reviewed_plan"]) is not dict):
        raise InstalledTransactionBlocked("expired_rollback_intent_invalid")
    plan = intent["reviewed_plan"]
    mutable = {"product_state", "file_states", "rollback_order", "rollback_plan_sha256"}
    raw = (json.dumps({k: v for k, v in plan.items() if k != "rollback_plan_sha256"},
                      sort_keys=True, separators=(",", ":")) + "\n").encode()
    if (set(plan) != set(current) or plan["rollback_plan_sha256"] != reviewed_sha256
            or hashlib.sha256(raw).hexdigest() != reviewed_sha256
            or {k: v for k, v in plan.items() if k not in mutable} !=
               {k: v for k, v in current.items() if k not in mutable}
            or type(plan["rollback_order"]) is not list or not plan["rollback_order"]
            or type(plan["file_states"]) is not dict
            or set(plan["file_states"]) != set(current["file_states"])
            or any(v not in ("before", "after") for v in plan["file_states"].values())
            or len(set(plan["rollback_order"])) != len(plan["rollback_order"])
            or set(plan["rollback_order"]) != {k for k, v in plan["file_states"].items() if v == "after"}):
        raise InstalledTransactionBlocked("expired_rollback_intent_binding_mismatch")
    order, remaining = plan["rollback_order"], current["rollback_order"]
    completed = len(order) - len(remaining)
    if completed < 0 or order[completed:] != remaining:
        raise InstalledTransactionBlocked("expired_rollback_progress_not_original_suffix")
    expected = {**plan["file_states"], **{name: "before" for name in order[:completed]}}
    if current["file_states"] != expected:
        raise InstalledTransactionBlocked("expired_rollback_progress_not_original_suffix")
    return intent


def record_expired_admission_abort(tx, admission_sha256, *, restored_product=False, inspect_mixed=False,
                                   reviewed_rollback_sha256=None):
    """Recover a reviewed mixed product only within existing retained distributed fences."""
    execute_mixed = reviewed_rollback_sha256 is not None
    if execute_mixed and (not restored_product or inspect_mixed):
        raise InstalledTransactionBlocked("mixed_product_execution_scope_required")
    if inspect_mixed and not restored_product:
        raise InstalledTransactionBlocked("mixed_product_inspection_scope_required")
    _require_trusted_snapshot_code()
    if inspect_mixed or execute_mixed:
        _require_trusted_snapshot(TARGET)
    paths, read_all, read_boot = _recovery_readers(tx)
    def present(path):
        try:
            path.lstat()
            return True
        except FileNotFoundError:
            return False
    workspace = paths["report"][0].parent
    product_path = workspace / "dsm928-product-files.json"
    witness_path = workspace / "expired-restored-product-witness.json"
    intent_path = workspace / "expired-mixed-rollback-intent.json"
    if present(intent_path) and not execute_mixed and not inspect_mixed:
        raise InstalledTransactionBlocked("expired_mixed_rollback_requires_retained_recovery")
    def read():
        records = {**read_all(), "product_present": present(product_path),
                   "daemon": _read_inspection_json(STATE / ("daemon-witness-" + tx + ".json")),
                   "restart_evidence_present": any(present(STATE / (prefix + tx + "-" + str(n) + ".json"))
                       for prefix in ("daemon-restart-", "daemon-restart-intent-") for n in (1, 2))}
        if restored_product:
            records["product"] = _read_inspection_json(product_path, maximum=48 * 1024 * 1024)
            records["prior_report_witness"] = _read_inspection_json(witness_path)
        elif present(witness_path):
            raise InstalledTransactionBlocked("expired_restored_product_existing_witness")
        return records
    boot, initial = read_boot(), read()
    reviewer = _review_expired_restored_product if restored_product else _review_expired_admission_abort
    reviewer(tx, admission_sha256, initial, now=int(time.time()), boot_id=boot)
    if inspect_mixed and initial["prior_report_witness"] is not None:
        raise InstalledTransactionBlocked("mixed_product_existing_restored_witness")
    if execute_mixed and initial["prior_report_witness"] is not None and not present(intent_path):
        raise InstalledTransactionBlocked("mixed_product_existing_restored_witness")
    manifest = initial["admission"][0]
    scope, hybrid, uid = manifest["scope"], manifest["local_hybrid_agent_id"], manifest["product_identity"][0]
    with _installed_runtime_imports():
        lease = _load("game-uptime-local-scope-lease.py")
        from game_uptime_hold_coordinator import (
            _check_installed_systemd_work, _installed_game_snapshot, _write_once, _persist_terminal_receipt)
        from game_uptime_ssh_transport import inspect_ssh_agent_recovery, retain_expired_ssh_agent_sessions
        with lease.retain_archived_controller_locks(uid) as lock_checkpoint:
            if read() != initial or read_boot() != boot:
                raise InstalledTransactionBlocked("expired_admission_abort_evidence_changed")
            review = _load("game-uptime-operational-release-review.py")
            plan = _load("game-uptime-plan.py")
            baseline = STATE / "installed-baseline"
            def verify_product():
                proof = review.verify_installed_baseline()
                if (proof.get("artifact_origin_verified") is not True
                        or proof.get("target_tree_bound_to_signed_tar") is not True
                        or proof.get("verified_archive_sha256") != manifest["baseline_sha256"]):
                    raise InstalledTransactionBlocked("expired_admission_abort_original_baseline_unverified")
                signed = plan._inventory(baseline / "payload")
                overrides = plan._reviewed_local_overlays(baseline)
                if inspect_mixed or execute_mixed:
                    target_proof = review.verify_reviewed_artifact(TARGET)
                    target = plan._inventory(TARGET)
                    actual = plan._inventory(INSTALLED, signed_paths=set(signed) | set(target))
                    mixed = _classify_expired_mixed_product(initial, proof, target_proof, signed, target, actual,
                        metadata=_restored_product_metadata,
                        reconcile=lambda projected, old, new: plan._reconcile_signed_baseline(
                            INSTALLED, projected, old, new, overrides)[0])
                    return proof, signed, overrides, target_proof, target, mixed
                actual = plan._inventory(INSTALLED, signed_paths=set(signed))
                plan._reconcile_signed_baseline(INSTALLED, actual, signed, signed, overrides)
                if restored_product:
                    _verify_reboot_rollback_baseline(initial, initial["product"], proof, signed, actual,
                                                     metadata=_restored_product_metadata)
                return proof, signed, overrides
            proof = verify_product()
            def inventory():
                return lease._read_installed_controller_agents(scope["expected_agent_ids"], hybrid, expected_uid=uid)
            current, games = inventory(), _installed_game_snapshot()
            original_games = initial["game_witness"][0]["snapshot"]
            if boot == original_games["boot_id"] and games != original_games:
                raise InstalledTransactionBlocked("expired_admission_abort_original_game_identity_changed")
            def checkpoint():
                lock_checkpoint()
                if read_boot() != boot:
                    raise InstalledTransactionBlocked("expired_admission_abort_boot_changed")
                lease._check_controller_topology_settled()
                _check_installed_systemd_work()
                if (inventory() != current or _installed_game_snapshot() != games
                        or lease.observe_managed_mutator_coverage(baseline=baseline / "payload")):
                    raise InstalledTransactionBlocked("expired_admission_abort_current_state_unverified")
            def remote_check():
                lock_checkpoint()
                observations = inspect_ssh_agent_recovery(scope=scope, local_hybrid_agent_id=hybrid, decision=None)
                _require_remote_admission_pending(observations, scope["expected_agent_ids"], hybrid)
                if verify_product() != proof:
                    raise InstalledTransactionBlocked("expired_admission_abort_signed_baseline_changed")
            def persist(report):
                _trusted(paths["report"][0].parent, directory=True)
                _write_once(paths["report"][0], report, 0, max_bytes=65536)
            if inspect_mixed:
                checkpoint()
                remote_check()
                checkpoint()
                if read() != initial:
                    raise InstalledTransactionBlocked("mixed_product_evidence_changed")
                return {**proof[-1], "status": "mixed_product_rollback_plan_only",
                    "current_remote_fences_retained": False, "rollback_authorized": False,
                    "product_changed": False, "hold_release_performed": False, "lease_renewed": False,
                    "live_no_drain_authorized": False}
            if restored_product:
                def persist_witness(payload):
                    _persist_terminal_receipt(witness_path, payload, 0)
                def persist_report(payload):
                    digest = _write_status(workspace, payload, "recovered_rollback")
                    if digest != hashlib.sha256((json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest():
                        raise InstalledTransactionBlocked("expired_restored_product_report_digest_mismatch")
                if execute_mixed:
                    with retain_expired_ssh_agent_sessions(
                            scope=scope, local_hybrid_agent_id=hybrid,
                            recovery_binding_sha256=reviewed_rollback_sha256) as remote_checkpoint:
                        def combined_checkpoint():
                            checkpoint()
                            remote_checkpoint()
                            lock_checkpoint()
                        combined_checkpoint()
                        fresh = verify_product()
                        if fresh != proof or read() != initial:
                            raise InstalledTransactionBlocked("expired_rollback_initial_state_changed")
                        prior_intent = _read_inspection_json(intent_path)
                        intent = _review_expired_rollback_intent(fresh[-1], reviewed_rollback_sha256,
                                                                None if prior_intent is None else prior_intent[0])
                        if initial["prior_report_witness"] is not None and fresh[-1]["rollback_order"]:
                            raise InstalledTransactionBlocked("expired_rollback_terminal_witness_before_restore")
                        _persist_terminal_receipt(intent_path, intent, 0)
                        pinned_intent = _read_inspection_json(intent_path)
                        if pinned_intent is None or pinned_intent[0] != intent:
                            raise InstalledTransactionBlocked("expired_rollback_intent_not_durable")
                        def rollback_checkpoint():
                            combined_checkpoint()
                            if read() != initial or _read_inspection_json(intent_path) != pinned_intent:
                                raise InstalledTransactionBlocked("expired_rollback_evidence_changed")
                        engine = _engine(_load("game-uptime-file-transaction.py"), workspace,
                                         tuple(manifest["product_identity"]), {
                            "kind": "DSM928ExpiredRollbackOnlyScope", "transaction_id": tx,
                            "release_sha256": scope["release_sha256"], "checkpoint": rollback_checkpoint,
                            "existing_controller_locks_retained": True, "existing_remote_locks_retained": True,
                            "product_journal_sha256": initial["product"][1],
                            "rollback_order": fresh[-1]["rollback_order"],
                        }, scope["release_sha256"], tx)
                        engine.rollback()
                        engine.verify_terminal("recovered_rollback")
                        def restored_checkpoint():
                            combined_checkpoint()
                            if _read_inspection_json(intent_path) != pinned_intent:
                                raise InstalledTransactionBlocked("expired_rollback_intent_changed")
                        def verify_restored():
                            restored_checkpoint()
                            verified = verify_product()
                            if verified[:-1] != proof[:-1] or verified[-1]["product_state"] != "all_before":
                                raise InstalledTransactionBlocked("expired_rollback_baseline_not_restored")
                            _review_expired_rollback_intent(verified[-1], reviewed_rollback_sha256, intent)
                        verify_restored()
                        result = _record_expired_restored_product(tx, admission_sha256, read=read,
                            persist_witness=persist_witness, persist_report=persist_report,
                            checkpoint=restored_checkpoint, remote_check=verify_restored,
                            now=lambda: int(time.time()), boot_id=boot)
                        return {**result, "status": "expired_mixed_product_rollback_recorded",
                                "product_changed": bool(fresh[-1]["rollback_order"]),
                                "reviewed_rollback_plan_sha256": reviewed_rollback_sha256}
                return _record_expired_restored_product(tx, admission_sha256, read=read,
                    persist_witness=persist_witness, persist_report=persist_report, checkpoint=checkpoint,
                    remote_check=remote_check, now=lambda: int(time.time()), boot_id=boot)
            return _record_expired_admission_abort(tx, admission_sha256, read=read, persist=persist,
                checkpoint=checkpoint, remote_check=remote_check, now=lambda: int(time.time()), boot_id=boot)


_CONTROLLER_ARCHIVED_RELEASE_ORDER = ("hold", "binding", "inventory", "pending")


def _review_archived_controller_release(tx, archive_sha256, records, *, now, boot_id):
    """Only finish the original Controller archive; absence never means success."""
    result = _classify_recovery_evidence(tx, records, now=now, boot_id=boot_id)
    archive = records["archive"]
    if (type(archive_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", archive_sha256)
            or archive is None or archive[1] != archive_sha256
            or result["lease_state"] != "expired"
            or result["phase"] != "terminal_journal_recorded"
            or records["distributed"] is None or records["prepared"] is None
            or records["game_witness"] is None
            or any(v != "historical_match" for v in result["historical_quiescence_receipts"].values())):
        raise InstalledTransactionBlocked("reviewed_archived_controller_terminal_evidence_required")
    body = archive[0]
    fields = {"kind", "schema_version", "transaction_id", "outcome",
              "journal_sha256", "evidence", "live_no_drain_authorized"}
    if body["kind"] == "DSM928ArchivedControllerRebootHold":
        fields.add("reboot_observation")
    if set(body) != fields or type(body["schema_version"]) is not int:
        raise InstalledTransactionBlocked("archived_controller_archive_shape_invalid")
    names = {"hold": "local_hold_state", "binding": "local_release_binding_state",
             "inventory": "local_inventory_state", "pending": "local_pending_state"}
    states = [result[names[name]] for name in _CONTROLLER_ARCHIVED_RELEASE_ORDER]
    if any(state not in ("matched", "missing") for state in states):
        raise InstalledTransactionBlocked("archived_controller_sentinel_conflict")
    remaining = [state == "matched" for state in states]
    if remaining != sorted(remaining):
        raise InstalledTransactionBlocked("archived_controller_release_order_conflict")
    # Require exact canonical equality, not Python's bool/int-equivalent dict comparison.
    filenames = {"hold": "no-drain-maintenance.json", "binding": "no-drain-release-binding.json",
                 "inventory": "no-drain-agent-inventory.json", "pending": "no-drain-pending.json"}
    for name, present in zip(_CONTROLLER_ARCHIVED_RELEASE_ORDER, remaining):
        if present:
            raw = (json.dumps(records[name][0], sort_keys=True, separators=(",", ":")) + "\n").encode()
            if (body["evidence"][filenames[name]] != {"content": raw.decode(), "sha256": hashlib.sha256(raw).hexdigest()}
                    or records[name][1] != hashlib.sha256(raw).hexdigest()):
                raise InstalledTransactionBlocked("archived_controller_sentinel_digest_mismatch")
    return remaining


def _review_unarchived_controller_terminal(tx, report_sha256, records, *, now, boot_id, reboot=False):
    """Derive an archive only from surviving original canonical records."""
    result = _classify_recovery_evidence(tx, records, now=now, boot_id=boot_id)
    if (type(report_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", report_sha256)
            or records["report"] is None or records["report"][1] != report_sha256
            or records["archive"] is not None
            or result["boot_state"] != ("boot_changed" if reboot else "same_boot")
            or result["lease_state"] != "expired"
            or result["phase"] != "terminal_journal_recorded"
            or (reboot and records["hold"] is not None)):
        raise InstalledTransactionBlocked("unarchived_controller_terminal_evidence_required")
    names = {"hold": "no-drain-maintenance.json", "binding": "no-drain-release-binding.json",
             "inventory": "no-drain-agent-inventory.json", "pending": "no-drain-pending.json"}
    evidence = {}
    if reboot:
        del names["hold"]
    for name, filename in names.items():
        if records[name] is None:
            raise InstalledTransactionBlocked("unarchived_controller_original_sentinel_missing")
        body, digest = records[name]
        content = json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n"
        if hashlib.sha256(content.encode()).hexdigest() != digest:
            raise InstalledTransactionBlocked("unarchived_controller_sentinel_digest_mismatch")
        evidence[filename] = {"content": content, "sha256": digest}
    archive = {"kind": "DSM928ArchivedInstalledHold", "schema_version": 1,
               "transaction_id": tx, "outcome": result["journal_status"],
               "journal_sha256": report_sha256, "evidence": evidence,
               "live_no_drain_authorized": False}
    if reboot:
        witness = records["game_witness"]
        archive["kind"] = "DSM928ArchivedControllerRebootHold"
        archive["reboot_observation"] = {"original_boot_id": witness[0]["snapshot"]["boot_id"],
                                         "observed_boot_id": boot_id, "game_witness_sha256": witness[1],
                                         "volatile_hold": "observed_absent"}
        if result["journal_status"] != "verified":
            manifest, admission_sha = records["admission"]
            if (manifest["schema_version"] != 2
                    or manifest["baseline_sha256"] == manifest["scope"]["release_sha256"]
                    or records["report"][0].get("recovery_mode", "product_transaction") != "product_transaction"):
                raise InstalledTransactionBlocked("reboot_rollback_original_baseline_unbound")
            archive["reboot_observation"].update(baseline_sha256=manifest["baseline_sha256"],
                                                 admission_sha256=admission_sha)
    raw = (json.dumps(archive, sort_keys=True, separators=(",", ":")) + "\n").encode()
    digest = hashlib.sha256(raw).hexdigest()
    candidate = {**records, "archive": (archive, digest)}
    # Use the existing archive verifier as an independent shape/binding gate.
    expected_remaining = [False, True, True, True] if reboot else [True] * 4
    if _review_archived_controller_release(tx, digest, candidate, now=now, boot_id=boot_id) != expected_remaining:
        raise InstalledTransactionBlocked("unarchived_controller_original_sentinels_required")
    return archive, digest


def _create_terminal_controller_archive(tx, report_sha256, *, read, persist, checkpoint,
                                        remote_check, now, boot_id, reboot=False):
    original = read()
    archive, digest = _review_unarchived_controller_terminal(tx, report_sha256, original,
                                                              now=now(), boot_id=boot_id, reboot=reboot)
    checkpoint()
    remote_check()
    checkpoint()
    if read() != original:
        raise InstalledTransactionBlocked("unarchived_controller_evidence_changed")
    persist(archive)
    checkpoint()
    if read() != {**original, "archive": (archive, digest)}:
        raise InstalledTransactionBlocked("unarchived_controller_evidence_changed")
    return {"status": "terminal_controller_archive_created", "transaction_id": tx,
            "archive_sha256": digest, "archive_kind": archive["kind"], "hold_release_performed": False,
            "original_game_uptime_verified": False,
            "lease_renewed": False, "product_changed": False,
            "global_release_verified": False, "live_no_drain_authorized": False}


def _require_archived_remote_completion(observations, ids, hybrid):
    expected = set(ids) - {hybrid}
    if type(observations) is not dict or set(observations) != expected:
        raise InstalledTransactionBlocked("archived_controller_remote_inventory_incomplete")
    for value in observations.values():
        if (type(value) is not dict or value.get("state") != "archive_matched_sentinels_absent"
                or any(value.get(k) is not True for k in ("terminal_matched", "confirmation_matched", "archive_matched"))
                or type(value.get("sentinels")) is not dict
                or set(value["sentinels"]) != {"no-drain-maintenance.json", "no-drain-pending.json",
                                                "no-drain-release-binding.json", "no-drain-agent-inventory.json"}
                or any(v != "missing" for v in value["sentinels"].values())):
            raise InstalledTransactionBlocked("archived_controller_remote_completion_unverified")


def _complete_archived_controller_release(tx, archive_sha256, *, read, remove, checkpoint, remote_check,
                                          now, boot_id):
    original = read()
    remaining = _review_archived_controller_release(tx, archive_sha256, original, now=now(), boot_id=boot_id)
    expected = dict(original)
    checkpoint()
    remote_check()
    removed = []
    for name, present in zip(_CONTROLLER_ARCHIVED_RELEASE_ORDER, remaining):
        if not present:
            continue
        if name == "pending":
            # Fresh authenticated observations before the persistent barrier is cleared.
            remote_check()
        checkpoint()
        if read() != expected:
            raise InstalledTransactionBlocked("archived_controller_evidence_changed")
        remove(name, expected[name])
        expected[name] = None
        removed.append(name)
    checkpoint()
    if read() != expected:
        raise InstalledTransactionBlocked("archived_controller_evidence_changed")
    return {"status": "archived_controller_release_completed" if removed else "archived_controller_release_already_complete",
            "transaction_id": tx, "removed_sentinels": removed,
            "lease_renewed": False, "product_changed": False,
            "original_game_uptime_verified": False, "global_release_verified": False,
            "live_no_drain_authorized": False}


def _restored_product_metadata(name):
    path = INSTALLED / name
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or os.listxattr(path, follow_symlinks=False)):
        raise InstalledTransactionBlocked("reboot_rollback_product_metadata_unverified")
    return (stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)


def _verify_reboot_rollback_baseline(records, product, proof, signed, actual, *, metadata):
    """Require the pre-PREPARE baseline and exact original journal before-state."""
    manifest = records["admission"][0]
    if (manifest["schema_version"] != 2 or manifest["baseline_sha256"] == manifest["scope"]["release_sha256"]
            or proof.get("verified_archive_sha256") != manifest["baseline_sha256"]
            or _inspect_product_journal_binding(records, product) != "report_digest_matched"):
        raise InstalledTransactionBlocked("reboot_rollback_original_baseline_unverified")
    identity = manifest["product_identity"]
    for entry in product[0]["entries"]:
        name, before = entry["path"], entry["before"]
        if (type(before) is not dict or set(before) != {"sha256", "bytes", "mode", "uid", "gid"}
                or type(before["mode"]) is not int or before["mode"] & 0o7133
                or not 0 <= before["mode"] <= 0o777
                or type(before["bytes"]) is not str
                or type(before["sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", before["sha256"])
                or any(type(before[k]) is not int for k in ("uid", "gid"))
                or [before["uid"], before["gid"]] != identity):
            raise InstalledTransactionBlocked("reboot_rollback_journal_before_invalid")
        raw = base64.b64decode(before["bytes"], validate=True)
        pair = (before["mode"], before["sha256"])
        if (hashlib.sha256(raw).hexdigest() != before["sha256"]
                or base64.b64encode(raw).decode("ascii") != before["bytes"]
                or signed.get(name) != pair or actual.get(name) != pair
                or metadata(name) != (before["mode"], before["uid"], before["gid"])):
            raise InstalledTransactionBlocked("reboot_rollback_journal_before_mismatch")


def finalize_archived_controller_recovery(tx, archive_sha256, *, archive_only=False, reboot_archive=False, distributed=False):
    """Root-only terminal recovery; archive creation and release are distinct actions."""
    if reboot_archive and not archive_only:
        raise InstalledTransactionBlocked("reboot_archive_requires_archive_only")
    _require_trusted_snapshot_code()
    paths, read_all, read_boot = _recovery_readers(tx)
    boot, initial = read_boot(), read_all()
    if distributed:
        if archive_only or reboot_archive or initial["report"] is None or initial["report"][1] != archive_sha256:
            raise InstalledTransactionBlocked("distributed_terminal_reviewed_report_required")
        if initial["archive"] is None:
            archive_only = True
            reboot_archive = (boot != initial["game_witness"][0]["snapshot"]["boot_id"])
        else:
            archive_sha256 = initial["archive"][1]
    if archive_only:
        _review_unarchived_controller_terminal(tx, archive_sha256, initial, now=int(time.time()), boot_id=boot,
                                               reboot=reboot_archive)
    else:
        _review_archived_controller_release(tx, archive_sha256, initial, now=int(time.time()), boot_id=boot)
    manifest = initial["admission"][0]
    scope, hybrid = manifest["scope"], manifest["local_hybrid_agent_id"]
    uid = manifest["product_identity"][0]
    decision = {"outcome": initial["report"][0]["status"], "journal_sha256": initial["report"][1]}
    # Retain the original daemon witness and restart evidence as historical
    # records; the original PIDs need not (and after reboot cannot) match.
    witness_paths = {"daemon": STATE / ("daemon-witness-" + tx + ".json")}
    for n in (1, 2):
        witness_paths["restart-" + str(n)] = STATE / ("daemon-restart-" + tx + "-" + str(n) + ".json")
        witness_paths["intent-" + str(n)] = STATE / ("daemon-restart-intent-" + tx + "-" + str(n) + ".json")
    def read_witnesses():
        return {name: _read_inspection_json(path) for name, path in witness_paths.items()}
    with _installed_runtime_imports():
        lease = _load("game-uptime-local-scope-lease.py")
        from game_uptime_hold_coordinator import _check_installed_systemd_work, _installed_game_snapshot
        from game_uptime_ssh_transport import inspect_ssh_agent_recovery, retain_expired_ssh_agent_sessions
        with lease.retain_archived_controller_locks(uid) as lock_checkpoint:
            if read_all() != initial or read_boot() != boot:
                raise InstalledTransactionBlocked("archived_controller_evidence_changed")
            witnesses = read_witnesses()
            daemon = witnesses["daemon"]
            expected_scope = {**scope, "local_hybrid_agent_id": hybrid, "controller_uid": uid}
            if daemon is None:
                raise InstalledTransactionBlocked("archived_controller_daemon_witness_missing")
            inventory_digest = daemon[0].get("inventory_sha256")
            expected = {"kind": "DSM928InstalledDaemonInventoryWitness", "schema_version": 1,
                        **expected_scope, "inventory_sha256": inventory_digest, "live_no_drain_authorized": False}
            if (daemon[0] != expected or type(inventory_digest) is not str
                    or not re.fullmatch(r"[0-9a-f]{64}", inventory_digest)):
                raise InstalledTransactionBlocked("archived_controller_daemon_witness_invalid")
            previous_digest = daemon[1]
            gap = False
            count = 0
            for n in (1, 2):
                receipt, intent = witnesses["restart-" + str(n)], witnesses["intent-" + str(n)]
                if receipt is None and intent is None:
                    gap = True
                    continue
                if gap or receipt is None or intent is None:
                    raise InstalledTransactionBlocked("archived_controller_restart_evidence_incomplete")
                after = receipt[0].get("after_inventory_sha256")
                expected = {"kind": "DSM928DaemonRestartTransitionWitness", "schema_version": 1,
                            "transaction_id": tx, "release_sha256": scope["release_sha256"], "sequence": n,
                            "previous_sha256": previous_digest, "before_inventory_sha256": inventory_digest,
                            "after_inventory_sha256": after, "live_no_drain_authorized": False}
                expected_intent = {"kind": "DSM928DaemonRestartIntent", "schema_version": 1,
                                   "transaction_id": tx, "release_sha256": scope["release_sha256"], "sequence": n,
                                   "before_inventory_sha256": inventory_digest, "live_no_drain_authorized": False}
                if (receipt[0] != expected or intent[0] != expected_intent
                        or type(after) is not str or not re.fullmatch(r"[0-9a-f]{64}", after) or after == inventory_digest):
                    raise InstalledTransactionBlocked("archived_controller_restart_evidence_invalid")
                previous_digest, inventory_digest = receipt[1], after
                count += 1
            product_mode = initial["report"][0].get("recovery_mode", "product_transaction")
            _verify_terminal_restart({"restart_receipt_count": lambda: count},
                manifest["restart_required"] and product_mode == "product_transaction", decision["outcome"])

            review = _load("game-uptime-operational-release-review.py")
            plan = _load("game-uptime-plan.py")
            baseline = STATE / "installed-baseline"
            reboot_rollback = (decision["outcome"] != "verified" and
                (reboot_archive or (not archive_only and initial["archive"][0]["kind"] == "DSM928ArchivedControllerRebootHold")))
            def verify_product():
                product_journal = None
                if archive_only or initial["archive"][0]["kind"] == "DSM928ArchivedControllerRebootHold":
                    product = _read_inspection_json(STATE / ("transaction-" + tx) / "dsm928-product-files.json",
                                                    maximum=48 * 1024 * 1024)
                    expected_binding = "report_digest_matched" if product_mode == "product_transaction" else "not_observed"
                    if _inspect_product_journal_binding(initial, product) != expected_binding:
                        raise InstalledTransactionBlocked("unarchived_controller_product_journal_unverified")
                    del product
                if product_mode == "product_transaction":
                    product_journal = _read_inspection_json(
                        STATE / ("transaction-" + tx) / "dsm928-product-files.json",
                        maximum=48 * 1024 * 1024)
                    if (product_journal is None
                            or product_journal[1] != initial["report"][0]["product_file_journal_sha256"]
                            or product_journal[0].get("kind") != "DSM928ProductFileTransaction"
                            or product_journal[0].get("transaction_id") != tx
                            or product_journal[0].get("release_sha256") != scope["release_sha256"]
                            or product_journal[0].get("product_identity") != manifest["product_identity"]
                            or product_journal[0].get("installed_execution") is not True
                            or product_journal[0].get("live_no_drain_authorized") is not False):
                        raise InstalledTransactionBlocked("archived_controller_product_journal_unverified")
                proof = review.verify_installed_baseline()
                if (proof.get("artifact_origin_verified") is not True
                        or proof.get("target_tree_bound_to_signed_tar") is not True
                        or (decision["outcome"] == "verified"
                            and proof.get("verified_archive_sha256") != scope["release_sha256"])):
                    raise InstalledTransactionBlocked("archived_controller_signed_baseline_mismatch")
                signed = plan._inventory(baseline / "payload")
                overrides = plan._reviewed_local_overlays(baseline)
                actual = plan._inventory(INSTALLED, signed_paths=set(signed))
                plan._reconcile_signed_baseline(INSTALLED, actual, signed, signed, overrides)
                if distributed and decision["outcome"] != "verified":
                    if (manifest["schema_version"] != 2
                            or proof.get("verified_archive_sha256") != manifest["baseline_sha256"]):
                        raise InstalledTransactionBlocked("distributed_terminal_original_baseline_unverified")
                    if product_mode == "product_transaction":
                        _verify_reboot_rollback_baseline(initial, product_journal, proof, signed, actual,
                                                         metadata=_restored_product_metadata)
                elif reboot_rollback:
                    _verify_reboot_rollback_baseline(initial, product_journal, proof, signed, actual,
                                                     metadata=_restored_product_metadata)
                return proof
            proof = verify_product()
            def inventory():
                # No old expired cutoff: assess current queues with the normal forward margin.
                return lease._read_installed_controller_agents(scope["expected_agent_ids"], hybrid, expected_uid=uid)
            current = inventory()
            games = _installed_game_snapshot()
            if archive_only and not reboot_archive and games != initial["game_witness"][0]["snapshot"]:
                raise InstalledTransactionBlocked("unarchived_controller_original_game_identity_changed")
            def checkpoint():
                lock_checkpoint()
                if read_boot() != boot or read_witnesses() != witnesses:
                    raise InstalledTransactionBlocked("archived_controller_witness_changed")
                lease._check_controller_topology_settled()
                _check_installed_systemd_work()
                if manifest["restart_required"] and product_mode == "product_transaction":
                    _verify_live_cache_policy()
                if (inventory() != current or _installed_game_snapshot() != games
                        or lease.observe_managed_mutator_coverage(baseline=baseline / "payload")):
                    raise InstalledTransactionBlocked("archived_controller_current_state_unverified")
            def remote_check():
                # Fresh SSH must prove every original standalone completed.
                # For archive-only this precedes creation; for finalization it
                # supplements the existing archive. Neither is a new fence.
                lock_checkpoint()
                observations = inspect_ssh_agent_recovery(scope=scope, local_hybrid_agent_id=hybrid, decision=decision)
                _require_archived_remote_completion(observations, scope["expected_agent_ids"], hybrid)
                if verify_product() != proof:
                    raise InstalledTransactionBlocked("archived_controller_signed_baseline_changed")
            def identity(path):
                info = path.lstat()
                return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
                        info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            def remove(name, expected):
                if name not in _CONTROLLER_ARCHIVED_RELEASE_ORDER:
                    raise InstalledTransactionBlocked("archived_controller_unexpected_path")
                path, mode = paths[name]
                before = identity(path)
                if _read_inspection_json(path, mode=mode) != expected:
                    raise InstalledTransactionBlocked("archived_controller_sentinel_changed")
                folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    found = os.stat(path.name, dir_fd=folder, follow_symlinks=False)
                    named = (found.st_dev, found.st_ino, found.st_uid, found.st_gid, found.st_mode,
                             found.st_nlink, found.st_size, found.st_mtime_ns, found.st_ctime_ns)
                    if named != before or identity(path) != before:
                        raise InstalledTransactionBlocked("archived_controller_sentinel_changed")
                    os.unlink(path.name, dir_fd=folder)
                    os.fsync(folder)
                finally:
                    os.close(folder)
            checkpoint()
            if read_all() != initial:
                raise InstalledTransactionBlocked("archived_controller_evidence_changed")
            from game_uptime_hold_coordinator import _write_once
            def persist(payload):
                path, _ = paths["archive"]
                _trusted(path.parent, directory=True)
                _write_once(path, payload, 0, max_bytes=32768)
            if distributed:
                # Keep local and all standalone locks through terminal, archive,
                # remote release, and the persistent Controller sentinel removal.
                with retain_expired_ssh_agent_sessions(scope=scope, local_hybrid_agent_id=hybrid,
                        recovery_binding_sha256=decision["journal_sha256"], decision=decision) as remote:
                    def combined():
                        checkpoint()
                        remote["checkpoint"]()
                        lock_checkpoint()
                    def retained_remote_check():
                        combined()
                        _require_archived_remote_completion(remote["observations"](), scope["expected_agent_ids"], hybrid)
                        if verify_product() != proof:
                            raise InstalledTransactionBlocked("distributed_terminal_signed_baseline_changed")
                    combined()
                    if read_all() != initial or verify_product() != proof:
                        raise InstalledTransactionBlocked("distributed_terminal_evidence_changed")
                    def local_phase_checkpoint():
                        checkpoint()
                        if read_all() != initial:
                            raise InstalledTransactionBlocked("distributed_terminal_evidence_changed")
                    _require_archived_remote_completion(remote["finish"](local_phase_checkpoint),
                                                        scope["expected_agent_ids"], hybrid)
                    if read_all() != initial:
                        raise InstalledTransactionBlocked("distributed_terminal_evidence_changed")
                    if archive_only:
                        created = _create_terminal_controller_archive(tx, archive_sha256, read=read_all, persist=persist,
                            checkpoint=combined, remote_check=retained_remote_check, now=lambda: int(time.time()),
                            boot_id=boot, reboot=reboot_archive)
                        archive_sha256 = created["archive_sha256"]
                    result = _complete_archived_controller_release(tx, archive_sha256, read=read_all, remove=remove,
                        checkpoint=combined, remote_check=retained_remote_check, now=lambda: int(time.time()), boot_id=boot)
                    return {**result, "status": "expired_distributed_terminal_reconciled",
                            "remote_terminal_release_verified": True, "controller_archive_sha256": archive_sha256}
            if archive_only:
                return _create_terminal_controller_archive(tx, archive_sha256, read=read_all, persist=persist,
                    checkpoint=checkpoint, remote_check=remote_check, now=lambda: int(time.time()), boot_id=boot,
                    reboot=reboot_archive)
            return _complete_archived_controller_release(tx, archive_sha256, read=read_all, remove=remove,
                checkpoint=checkpoint, remote_check=remote_check, now=lambda: int(time.time()), boot_id=boot)


def main():
    try:
        if len(sys.argv) == 3 and sys.argv[1] in ("--inspect-recovery", "--inspect-distributed-recovery"):
            result = inspect_recovery(sys.argv[2], distributed=sys.argv[1] == "--inspect-distributed-recovery")
        elif len(sys.argv) == 4 and sys.argv[1] == "--reconcile-expired-distributed-terminal":
            result = finalize_archived_controller_recovery(sys.argv[2], sys.argv[3], distributed=True)
        elif len(sys.argv) == 4 and sys.argv[1] == "--finalize-archived-controller-recovery":
            result = finalize_archived_controller_recovery(sys.argv[2], sys.argv[3])
        elif len(sys.argv) == 4 and sys.argv[1] == "--archive-terminal-controller-recovery":
            result = finalize_archived_controller_recovery(sys.argv[2], sys.argv[3], archive_only=True)
        elif len(sys.argv) == 4 and sys.argv[1] == "--archive-rebooted-terminal-controller-recovery":
            result = finalize_archived_controller_recovery(sys.argv[2], sys.argv[3], archive_only=True, reboot_archive=True)
        elif len(sys.argv) == 4 and sys.argv[1] == "--record-expired-admission-abort":
            result = record_expired_admission_abort(sys.argv[2], sys.argv[3])
        elif len(sys.argv) == 4 and sys.argv[1] == "--record-expired-restored-product":
            result = record_expired_admission_abort(sys.argv[2], sys.argv[3], restored_product=True)
        elif len(sys.argv) == 4 and sys.argv[1] == "--inspect-expired-mixed-product":
            result = record_expired_admission_abort(sys.argv[2], sys.argv[3], restored_product=True, inspect_mixed=True)
        elif len(sys.argv) == 5 and sys.argv[1] == "--rollback-expired-mixed-product":
            result = record_expired_admission_abort(sys.argv[2], sys.argv[3], restored_product=True,
                                                    reviewed_rollback_sha256=sys.argv[4])
        elif len(sys.argv) == 3 and sys.argv[1] == "--recover":
            result = recover(sys.argv[2])
        elif sys.argv[1:] == ["--provision-operational-inputs"]:
            result = provision_operational_inputs()
        elif len(sys.argv) == 3 and sys.argv[1] == "--reconcile-conventional-baseline":
            result = reconcile_conventional_baseline(sys.argv[2])
        elif len(sys.argv) == 2:
            result = run(sys.argv[1])
        else:
            raise InstalledTransactionBlocked("exactly_one_reviewed_payload_or_recovery_id_required")
        print(json.dumps(result, sort_keys=True))
        return 0 if result["status"] in ("verified", "provisioned", "baseline_reconciled",
            "archived_controller_release_completed", "archived_controller_release_already_complete",
            "terminal_controller_archive_created", "expired_admission_abort_recorded", "expired_restored_product_recorded", "expired_mixed_product_rollback_recorded", "expired_distributed_terminal_reconciled") else 2
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)[:1000],
                          "ordinary_draining_fallback": False}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
