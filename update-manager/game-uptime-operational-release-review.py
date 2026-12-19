#!/usr/bin/env python3
"""#928: production-facing READ-ONLY review of signed no-drain release inputs.

No release enrollment, mutation, Agent ACK, journal creation, or grant occurs
here. A real source of trust is an operator-provisioned root-owned directory
and the independent root-owned publisher key already required by the signed
release verifier. The updater's --no-drain-report calls this through preflight.
"""
from __future__ import annotations

import ast
import hashlib
from importlib.machinery import SourceFileLoader
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import tarfile
import sys

REVIEW_DIR = Path("/var/lib/capivara-dsm-928/reviewed-release")
BASELINE_DIR = Path("/var/lib/capivara-dsm-928/installed-baseline")
_MARKER = re.compile(r"[0-9a-f]{40}\Z")
_ALLOWED_MANIFEST = re.compile(r"capivara-dsm-[a-zA-Z0-9._+-]+\.manifest\.json\Z")


class OperationalReviewBlocked(RuntimeError):
    pass


def _load(name: str, filename: str):
    loader = SourceFileLoader(name, str(Path(__file__).with_name(filename)))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _trusted_root_dir(path: Path):
    """Refuse replaced, world-writable or non-root-owned trust directories."""
    path = Path(path)
    if not path.is_absolute() or path.is_symlink():
        raise OperationalReviewBlocked("review_directory_not_absolute_or_symlink")
    # /var/lib/capivara-dsm-928 and reviewed-release are deliberately
    # outside /opt/dsm and may NOT be created from this read-only code.
    for current in (path.parent, path):
        try:
            entry = current.lstat()
        except OSError as exc:
            raise OperationalReviewBlocked("review_directory_missing") from exc
        if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != 0
                or entry.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            raise OperationalReviewBlocked("review_directory_unsafe")


def _trusted_reviewed_commit(path: Path) -> str:
    try:
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                or before.st_nlink != 1 or before.st_size != 41
                or before.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            raise OperationalReviewBlocked("reviewed_commit_file_untrusted")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_CLOEXEC", 0))
        try:
            after = os.fstat(fd)
            if (before.st_ino, before.st_dev, before.st_size,
                    before.st_mtime_ns) != (
                    after.st_ino, after.st_dev, after.st_size,
                    after.st_mtime_ns):
                raise OperationalReviewBlocked("reviewed_commit_file_changed")
            raw = os.read(fd, 42)
        finally:
            os.close(fd)
        value = raw.decode("ascii").removesuffix("\n")
        if not _MARKER.fullmatch(value):
            raise OperationalReviewBlocked("reviewed_commit_invalid")
        return value
    except (OSError, UnicodeError) as exc:
        raise OperationalReviewBlocked("reviewed_commit_unreadable") from exc


def _wire_contract(root, relative):
    with (root / relative).open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise OperationalReviewBlocked("reviewed_wire_contract_source_too_large")
    matches = [node.value for node in ast.parse(raw).body if isinstance(node, ast.Assign)
               and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
               and node.targets[0].id == "WIRE_CONTRACT"]
    if len(matches) != 1:
        raise OperationalReviewBlocked("reviewed_wire_contract_source_unverified")
    return ast.literal_eval(matches[0])


def installed_daemon_witness():
    probe = _load("dsm928_operational_inputs_identity", "game-uptime-live-daemon-identity.py")
    controller = probe._controller_identity()
    workers = probe._workers_identity()
    if (controller.get("identity_verified") is not True
            or workers.get("all_nine_workers_verified") is not True):
        raise OperationalReviewBlocked("operational_inputs_daemon_identity_unverified")
    identities = {"controller": controller, "worker_supervisor": workers["supervisor_identity"],
                  **workers["worker_identities"]}
    witness = {name: {key: item[key] for key in ("pid", "start_ticks")}
               for name, item in identities.items()}
    witness["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return witness


_INPUT_FIELDS = {"schema_version", "release_sha256", "installed_version",
                 "controller_contract", "agent_contract", "expected_active_units",
                 "supervisor_expected_sha256"}
_CONTRACTS = (
    ("controller_contract", "dashboard/game_uptime_heartbeat_compat.py"),
    ("agent_contract", "agents/linux/runtime/game_uptime_agent_wire.py"),
)


def _canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _active_supervisor_pin(versions):
    _trusted_root_dir(versions)
    path = versions / "active-pin.json"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                or before.st_nlink != 1 or before.st_mode & 0o022
                or not 0 < before.st_size <= 256):
            raise OperationalReviewBlocked("untrusted_active_supervisor_pin")
        raw = stream.read(257)
        def identity(info):
            return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
                    info.st_size, info.st_ctime_ns, info.st_mtime_ns)
        if (len(raw) != before.st_size or identity(before) != identity(os.fstat(stream.fileno()))
                or identity(before) != identity(path.lstat())):
            raise OperationalReviewBlocked("active_supervisor_pin_changed")
    record = json.loads(raw)
    if (type(record) is not dict or set(record) != {"sha256"}
            or type(record["sha256"]) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"])):
        raise OperationalReviewBlocked("active_supervisor_pin_invalid")
    return record["sha256"]


def read_operational_inputs(installed: Path, target: Path, proof: dict, *,
                            review_dir: Path = REVIEW_DIR):
    """Read an independent host review bound to the signed release bytes."""
    if (proof.get("artifact_origin_verified") is not True
            or proof.get("target_tree_bound_to_signed_tar") is not True):
        raise OperationalReviewBlocked("operational_inputs_require_signed_candidate")
    _trusted_root_dir(review_dir)
    path = review_dir / "operational-inputs.json"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                or before.st_nlink != 1 or before.st_mode & 0o022
                or not 0 < before.st_size <= 16384):
            raise OperationalReviewBlocked("untrusted_operational_inputs")
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(16385)
        def fingerprint(item):
            return (item.st_dev, item.st_ino, item.st_uid, item.st_mode,
                    item.st_nlink, item.st_size, item.st_ctime_ns, item.st_mtime_ns)
        if (len(raw) != before.st_size or fingerprint(os.fstat(fd)) != fingerprint(before)
                or fingerprint(path.lstat()) != fingerprint(before)):
            raise OperationalReviewBlocked("operational_inputs_changed")
    finally:
        os.close(fd)
    inputs = json.loads(raw)
    if type(inputs) is not dict or raw != _canonical(inputs):
        raise OperationalReviewBlocked("operational_inputs_binding_invalid")
    schema = inputs.get("schema_version")
    if (type(schema) is not int or schema not in (1, 2)
            or (Path(review_dir) == REVIEW_DIR and schema != 2)
            or set(inputs) != (_INPUT_FIELDS | ({"active_game_witness", "baseline_sha256", "daemon_witness"}
                                                if schema == 2 else set()))
            or not re.fullmatch(r"[0-9a-f]{64}", str(inputs["release_sha256"]))
            or inputs["release_sha256"] != proof.get("verified_archive_sha256")
            or inputs["installed_version"] != (installed / "version").read_text().strip()):
        raise OperationalReviewBlocked("operational_inputs_binding_invalid")
    pin = inputs["supervisor_expected_sha256"]
    if type(pin) is not str or not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise OperationalReviewBlocked("operational_supervisor_pin_invalid")
    for role, relative in _CONTRACTS:
        expected = inputs[role]
        if type(expected) is not dict or any(
                _wire_contract(root, relative) != expected for root in (installed, target)):
            raise OperationalReviewBlocked("reviewed_wire_contract_mismatch:" + role)
    versions = review_dir.parent / "supervisor-versions"
    _trusted_root_dir(versions)
    identity = {}
    if schema == 2:
        baseline = verify_installed_baseline()
        if (baseline["verified_archive_sha256"] != inputs["baseline_sha256"]
                or inputs["installed_version"] != (BASELINE_DIR / "payload/version").read_text().strip()
                or pin != _active_supervisor_pin(versions)):
            raise OperationalReviewBlocked("operational_inputs_baseline_or_supervisor_changed")
        witness = inputs["active_game_witness"]
        if installed_daemon_witness() != inputs["daemon_witness"]:
            raise OperationalReviewBlocked("operational_daemon_identity_changed")
        if type(witness) is not list:
            raise OperationalReviewBlocked("operational_game_witness_invalid")
        identity["expected_game_witness"] = witness
    return {
        **identity,
        "expected_active_units": inputs["expected_active_units"],
        "controller_contract": inputs["controller_contract"],
        "agent_contract": inputs["agent_contract"],
        "supervisor_expected_sha256": pin,
        "supervisor_versions_dir": versions,
    }, hashlib.sha256(raw).hexdigest()


def _target_byte_match(target: Path, archive: Path, root_name: str) -> int:
    """Match every signed TAR file against the proposed installation tree.

    A symlink in the target, modified script or missing file fails closed.
    The target is a release payload, not an installed tree: every entry
    must belong to the signed archive. Reject extra files, special entries,
    hard links and mode drift before any updater consumes this directory.
    """
    if target.is_symlink() or not target.is_dir():
        raise OperationalReviewBlocked("target_tree_untrusted")
    verified = 0
    signed_files = set()
    signed_dirs = {""}
    seen = set()
    try:
        with tarfile.open(archive, "r:gz") as package:
            for member in package:
                parts = member.name.rstrip("/").split("/")
                if (not parts or parts[0] != root_name
                        or len(parts) < 1
                        or any(part in ("", ".", "..") for part in parts)):
                    raise OperationalReviewBlocked("unsafe_signed_archive_path")
                suffix = parts[1:]
                relative = "/".join(suffix)
                if relative in seen:
                    raise OperationalReviewBlocked("duplicate_signed_archive_path")
                seen.add(relative)
                signed_dirs.update("/".join(suffix[:n]) for n in range(len(suffix)))
                if member.isdir():
                    signed_dirs.add(relative)
                    candidate = target.joinpath(*suffix)
                    if (any(target.joinpath(*suffix[:n]).is_symlink()
                            for n in range(1, len(suffix) + 1))
                            or not stat.S_ISDIR(candidate.lstat().st_mode)):
                        raise OperationalReviewBlocked("signed_target_directory_missing_or_unsafe")
                    continue
                if not member.isfile():
                    raise OperationalReviewBlocked("archive_not_file_or_directory")
                if not suffix:
                    raise OperationalReviewBlocked("archive_root_is_not_a_file")
                signed_files.add(relative)
                candidate = target.joinpath(*suffix)
                if any(item.is_symlink() for item in (
                        target.joinpath(*suffix[:n])
                        for n in range(1, len(suffix) + 1))):
                    raise OperationalReviewBlocked("target_symlink_in_signed_path")
                before = candidate.lstat()
                if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                        or stat.S_IMODE(before.st_mode) != (member.mode & 0o7777)
                        or before.st_mode & 0o6022):
                    raise OperationalReviewBlocked("target_file_missing_or_unsafe")
                signed_file = package.extractfile(member)
                if signed_file is None:
                    raise OperationalReviewBlocked("signed_member_unreadable")
                digest_signed, digest_target = hashlib.sha256(), hashlib.sha256()
                with candidate.open("rb") as current:
                    while True:
                        block = signed_file.read(1024 * 1024)
                        if not block:
                            break
                        digest_signed.update(block)
                    for block in iter(lambda: current.read(1024 * 1024), b""):
                        digest_target.update(block)
                    after = os.fstat(current.fileno())
                if (digest_signed.digest() != digest_target.digest()
                        or before.st_dev != after.st_dev
                        or before.st_ino != after.st_ino
                        or before.st_size != after.st_size
                        or before.st_mtime_ns != after.st_mtime_ns
                        or before.st_ctime_ns != after.st_ctime_ns
                        or before.st_mode != after.st_mode
                        or candidate.lstat() != after):
                    raise OperationalReviewBlocked("target_differs_from_signed_tar")
                verified += 1
        # The old one-way member comparison accepted unsigned extras,
        # including scripts copied by the real updater's staging routine.
        # Traverse the target without following directory symlinks.
        actual_files, actual_dirs = set(), {""}
        def walk_error(exc):
            raise exc
        for current, dirs, names in os.walk(target, followlinks=False, onerror=walk_error):
            for name in dirs:
                item = Path(current) / name
                info = item.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
                    raise OperationalReviewBlocked("unsafe_target_directory")
                actual_dirs.add(item.relative_to(target).as_posix())
            for name in names:
                item = Path(current) / name
                info = item.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OperationalReviewBlocked("unsafe_target_file")
                actual_files.add(item.relative_to(target).as_posix())
        if actual_files != signed_files or actual_dirs != signed_dirs:
            raise OperationalReviewBlocked("target_inventory_differs_from_signed_tar")
    except (OSError, tarfile.TarError, UnicodeError) as exc:
        raise OperationalReviewBlocked("signed_tree_unreadable") from exc
    if verified == 0:
        raise OperationalReviewBlocked("signed_archive_has_no_files")
    return verified


def verify_reviewed_artifact(target: Path, *, review_dir: Path = REVIEW_DIR,
                             trusted_inputs_only: bool = True) -> dict:
    """Check the exact root-anchored artifact without claiming operational ACKs."""
    # Fixtures MUST NOT masquerade as proof that production trust exists.
    if not trusted_inputs_only or Path(review_dir) != REVIEW_DIR:
        raise OperationalReviewBlocked("production_trust_path_is_fixed")
    return _verify_fixed_artifact(Path(target), Path(review_dir))


def verify_installed_baseline() -> dict:
    """Verify the prior signed release separately from the candidate."""
    for directory in (Path("/var"), Path("/var/lib"), BASELINE_DIR.parent, BASELINE_DIR):
        _trusted_root_dir(directory)
    return _verify_fixed_artifact(BASELINE_DIR / "payload", BASELINE_DIR)


def _verify_fixed_artifact(target: Path, folder: Path) -> dict:
    status = {}
    _trusted_root_dir(folder)
    reviewed_commit = _trusted_reviewed_commit(folder / "reviewed-commit")
    manifests = [p for p in folder.iterdir()
                 if _ALLOWED_MANIFEST.fullmatch(p.name)]
    if len(manifests) != 1:
        raise OperationalReviewBlocked("exactly_one_reviewed_manifest_required")
    manifest = manifests[0]
    archive = folder / manifest.name.replace(".manifest.json", ".tar.gz")
    statement = folder / manifest.name.replace(".manifest.json", ".provenance.json")
    signature = folder / manifest.name.replace(".manifest.json", ".provenance.sig")
    provenance = _load("dsm928_production_readonly_provenance",
                       "game-uptime-release-provenance.py")
    proof = provenance.verify_signed_release(
        archive, manifest, statement, signature,
        expected_commit=reviewed_commit, disposable_fixture=False)
    if (proof.get("artifact_signature_verified") is not True
            or proof.get("scope") != "root_anchored_release_artifact_only"
            or proof.get("live_no_drain_authorized") is not False):
        raise OperationalReviewBlocked("publisher_verification_failed")
    integrity = _load("dsm928_production_readonly_integrity",
                      "game-uptime-release-integrity.py")
    version = manifest.name.removeprefix("capivara-dsm-").removesuffix(".manifest.json")
    integrity.verify_pinned_archive(
        archive, expected_sha256=proof["artifact_sha256"],
        expected_git_commit=reviewed_commit, expected_version=version)
    status["artifact_origin_verified"] = True
    status["verified_release_commit"] = reviewed_commit
    status["verified_archive_sha256"] = proof["artifact_sha256"]
    status["verified_file_count"] = _target_byte_match(
        Path(target), archive, "capivara-dsm-" + version)
    status["target_tree_bound_to_signed_tar"] = True
    return status


def _local_fence_identities(snapshot):
    """Use inode identity for readiness and leave occupancy to admission."""
    if snapshot.get("status") != "incomplete_live_admission_evidence":
        return None
    entries = [snapshot["controller_agent_http"], *snapshot["workers"].values()]
    if any(entry.get("status") not in ("lock_free_not_ack", "in_flight_or_fenced")
           or not entry.get("inode_identity") for entry in entries):
        return None
    return {entry["path"]: entry["inode_identity"] for entry in entries}


def evaluate(target: Path, *, review_dir: Path = REVIEW_DIR,
             trusted_inputs_only: bool = True,
             include_remote_diagnostics: bool = True) -> dict:
    """Advisory state: never authorization, even with all signed bytes verified."""
    status = {
        "kind": "DSM928OperationalReleaseReview",
        "mode": "read_only",
        "artifact_origin_verified": False,
        "target_tree_bound_to_signed_tar": False,
        "operational_quiescence_acked": False,
        "external_jobs_acked": False,
        "durable_cross_host_recovery_verified": False,
        "maintenance_hold": {"active": True, "reason": "hold_observation_unavailable"},
        "live_no_drain_authorized": False,
        "blockers": [],
    }
    # Reuse the exact read-only Agent/Worker maintenance hold reader,
    # including its persistent pending journal check across reboot.
    # Missing hold is NOT a quiescence ACK; expired/corrupt hold stays blocked.
    try:
        hold_path = (Path(__file__).resolve().parents[1]
                     / "agents/linux/runtime/game_uptime_maintenance_hold.py")
        loader = SourceFileLoader("dsm928_operational_hold_observation", str(hold_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        hold = importlib.util.module_from_spec(spec)
        loader.exec_module(hold)
        observed = hold.observe()
        if (not isinstance(observed, dict)
                or type(observed.get("active")) is not bool):
            raise OperationalReviewBlocked("maintenance_hold_observation_invalid")
        status["maintenance_hold"] = {
            "active": observed["active"],
            "reason": str(observed.get("reason", "unknown"))[:100],
        }
    except (OSError, RuntimeError, ValueError, TypeError):
        status["maintenance_hold"] = {
            "active": True, "reason": "hold_observation_unavailable"}
    if status["maintenance_hold"]["active"]:
        status["blockers"].append("maintenance_or_recovery_hold_requires_review")
    else:
        status["blockers"].append("no_durable_quiescence_hold_established")
    # Read actual systemd MainPIDs, kernel start stamps, UID, executable
    # locations, cgroups and Controller startup opt-in. Reuse the preexisting
    # nine-Worker identity verifier; no booleans from untrusted Agents count.
    try:
        identity_probe = _load("dsm928_installed_process_identity",
                               "game-uptime-live-daemon-identity.py")
        status["daemon_process_identity"] = identity_probe.observe()
        status["blockers"].extend(
            status["daemon_process_identity"]["blockers"])
    except Exception:
        status["daemon_process_identity"] = {
            "status": "diagnostic_unavailable",
            "controller_mutations_acked": False,
            "worker_cycles_acked": False,
            "remote_agents_acked": False,
            "live_no_drain_authorized": False,
        }
        status["blockers"].append("installed_daemon_identity_diagnostic_unavailable")
    # Observe actual kernel locks from the installed Controller and the nine
    # tracked Worker entrypoints. This is a snapshot, never a retained fence
    # or a positive ACK from any daemon.
    try:
        local_probe = _load("dsm928_live_local_kernel_fences",
                            "game-uptime-local-fence-diagnostics.py")
        status["local_kernel_fences"] = local_probe.observe_local_fences()
        if status["local_kernel_fences"].get("status") != "incomplete_live_admission_evidence":
            status["blockers"].append("local_kernel_fence_diagnostic_unavailable")
        else:
            controller = status["local_kernel_fences"]["controller_agent_http"]
            workers = status["local_kernel_fences"]["workers"]
            for name, entries in (("controller_http", [controller]),
                                  ("worker", workers.values())):
                if any(not entry.get("inode_identity") for entry in entries):
                    status["blockers"].append(name + "_lock_unverified")
                elif any(entry["in_flight"] for entry in entries):
                    status["blockers"].append(name + "_lock_busy")
    except Exception:
        status["local_kernel_fences"] = {
            "status": "diagnostic_unavailable", "controller_http_acked": False,
            "workers_acked": False, "remote_agents_acked": False,
            "live_no_drain_authorized": False,
        }
        status["blockers"].append("local_kernel_fence_diagnostic_unavailable")
    try:
        status.update(verify_reviewed_artifact(target, review_dir=review_dir,
                                               trusted_inputs_only=trusted_inputs_only))
    except (OperationalReviewBlocked, ValueError, KeyError, TypeError,
            OSError, RuntimeError) as exc:
        # No operational evidence is ever trusted on a failed verification.
        status["blockers"].append(
            "release_provenance_or_tree_blocked:" + str(exc)[:120])
    # Re-sample installed process identities after the potentially lengthy
    # signed-archive review. A restart during review invalidates the diagnostic
    # witness, even when each isolated observation appears healthy. Neither
    # stable identity nor this comparison is an operational ACK.
    try:
        if "identity_probe" not in locals():
            raise OperationalReviewBlocked("initial_daemon_probe_unavailable")
        second_observation = identity_probe.observe()
        comparison = identity_probe.compare_installed_daemon_observations(
            status["daemon_process_identity"], second_observation)
        status["daemon_identity_drift_guard"] = comparison
        if not comparison["identity_snapshots_stable"]:
            status["blockers"].append("daemon_identity_changed_during_review")
            status["blockers"].extend(comparison["blockers"])
    except Exception:
        status["daemon_identity_drift_guard"] = {
            "status": "blocked", "identity_snapshots_stable": False,
            "live_no_drain_authorized": False,
        }
        status["blockers"].append("daemon_identity_second_observation_unavailable")
    # Local lock observations must also remain unchanged across the review.
    # These are snapshots, not retained locks or operational ACKs.
    try:
        if "local_probe" not in locals():
            raise OperationalReviewBlocked("initial_local_fence_probe_unavailable")
        second_fences = local_probe.observe_local_fences()
        first_fences = status["local_kernel_fences"]
        def inode_inventory(fences):
            if fences.get("status") != "incomplete_live_admission_evidence":
                return {}
            return {"controller": fences["controller_agent_http"].get("inode_identity"),
                    **{name: entry.get("inode_identity")
                       for name, entry in fences["workers"].items()}}

        inodes = inode_inventory(first_fences)
        stable = bool(inodes and all(inodes.values())
                      and inodes == inode_inventory(second_fences))
        status["local_fence_drift_guard"] = {
            "status": "stable_read_only_lock_snapshots" if stable else "blocked",
            "snapshots_stable": stable,
            "live_no_drain_authorized": False,
        }
        if not stable:
            status["blockers"].append("local_kernel_fence_changed_during_review")
    except Exception:
        status["local_fence_drift_guard"] = {
            "status": "blocked", "snapshots_stable": False,
            "live_no_drain_authorized": False,
        }
        status["blockers"].append("local_kernel_fence_second_observation_unavailable")
    # Recover the persisted negative receipt inventory only when the signed
    # candidate is independently verified. Never convert coverage to an ACK.
    if include_remote_diagnostics:
        try:
            if status.get("target_tree_bound_to_signed_tar") is not True:
                raise OperationalReviewBlocked("signed_candidate_unverified")
            runtime = str(Path(__file__).resolve().parents[1] / "agents/linux/runtime")
            sys.path.insert(0, runtime)
            try:
                from game_uptime_wire_replay_service import inspect_persisted_receipts
                status["durable_remote_wire_inventory"] = inspect_persisted_receipts(
                    expected_release_sha256=status["verified_archive_sha256"])
            finally:
                sys.path.remove(runtime)
            if status["durable_remote_wire_inventory"]["wire_receipt_inventory_complete"] is not True:
                status["blockers"].append("expected_agent_wire_receipts_missing")
        except Exception:
            status["durable_remote_wire_inventory"] = {
                "status": "blocked", "wire_receipt_inventory_complete": False,
                "remote_agents_acked": False, "live_no_drain_authorized": False,
            }
            status["blockers"].append("durable_remote_wire_inventory_unverified")
    # Three independent operational guarantees. Read-only snapshots, wire
    # receipts and a persistent pending journal are NOT positive proofs.
    # Keep each unmet requirement visible and fail closed until its owning
    # daemon implements a durable, independently authenticated protocol.
    daemon_guard = status.get("daemon_identity_drift_guard") or {}
    lock_guard = status.get("local_fence_drift_guard") or {}
    hold = status.get("maintenance_hold") or {}
    guarantees = {
        "continuous_local_fence": {
            "status": "blocked",
            "identity_snapshots_stable": daemon_guard.get(
                "identity_snapshots_stable") is True,
            "lock_snapshots_stable": lock_guard.get("snapshots_stable") is True,
            "retained_controller_worker_fence_verified": False,
            "new_mutations_rejected_during_transaction": False,
        },
        "authenticated_remote_quiescence": {
            "status": "blocked",
            "all_expected_agents_acked": False,
            "external_jobs_acked": False,
            "release_and_transaction_bound": False,
            "replay_resistant_durable_receipts_verified": False,
        },
        "distributed_crash_recovery": {
            "status": "blocked",
            "pending_journal_observed": hold.get("active") is True,
            "reboot_reconciliation_verified": False,
            "expired_lease_blocks_mutations": False,
            "cross_host_commit_or_rollback_verified": False,
        },
    }
    status["operational_guarantees"] = guarantees
    status["operational_guarantees_complete"] = False
    status["blockers"].extend(
        "operational_guarantee_" + key + "_unverified"
        for key in guarantees
    )
    # Real Controller/Worker/Agent/external-job acknowledgements MUST be
    # implemented by their owners and persisted with replay-resistant IDs.
    # No synthetic fixture receipt from 2.6 can satisfy these requirements.
    try:
        lease = _load("dsm928_installed_mutator_review", "game-uptime-local-scope-lease.py")
        status["managed_mutator_coverage_blockers"] = list(
            lease.observe_managed_mutator_coverage())
    except Exception:
        status["managed_mutator_coverage_blockers"] = ["installed_mutator_observation_unavailable"]
    implementation_blockers = (["managed_local_mutator_coverage_unverified"]
                               if status["managed_mutator_coverage_blockers"] else [])
    status["blockers"].extend(implementation_blockers)
    status["blockers"].append("updater_no_drain_production_entrypoint_not_authorized")
    # A missing retained ACK is not itself a preparation failure. Keep all
    # unknown blockers, especially missing enforcement implementations and
    # unhealthy observations, fail-closed before any persistent hold.
    retained_only = {
        "no_durable_quiescence_hold_established",
        "controller_http_lock_busy",
        "worker_lock_busy",
        "daemon_lock_coverage_and_inflight_jobs_not_proven",
        "transactional_fence_not_held_by_live_updater",
        "remote_agent_quiescence_not_acknowledged",
        "expected_agent_wire_receipts_missing",
        "durable_remote_wire_inventory_unverified",
        "updater_no_drain_production_entrypoint_not_authorized",
        *("operational_guarantee_" + key + "_unverified" for key in guarantees),
    }
    status["operational_preparation_blockers"] = sorted(
        set(status["blockers"]) - retained_only)
    return status
