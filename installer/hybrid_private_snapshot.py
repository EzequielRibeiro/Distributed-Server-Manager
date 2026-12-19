#!/usr/bin/env python3
"""Explicit root admission of the new Hybrid helper from a signed review.

Never copy executable code from the installed service-owned product.
This operation does not grant no-drain or release publication permission.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

SNAPSHOT = Path("/usr/local/libexec/capivara-dsm-hybrid-private")
REVIEW = Path("/var/lib/capivara-dsm-928/reviewed-release")
VERIFIER = Path("/usr/local/libexec/capivara-dsm-928-updater/update-manager/game-uptime-operational-release-review.py")
UNIT = Path("systemd/dsm-hybrid-agent-backup-create@.service.in")


def trusted(path, *, directory):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise PermissionError("noncanonical trusted path")
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        want_directory = item != path or directory
        if (not (stat.S_ISDIR(info.st_mode) if want_directory else stat.S_ISREG(info.st_mode))
                or info.st_uid != 0 or info.st_mode & 0o022
                or (not want_directory and info.st_nlink != 1)):
            raise PermissionError("untrusted root executable custody: " + str(item))


def inventory(root):
    """Every executable dependency and package data file is root-controlled."""
    trusted(root, directory=True)
    values = {}
    def failed(exc):
        raise exc
    for current, dirs, names in os.walk(root, followlinks=False, onerror=failed):
        for name in dirs:
            trusted(Path(current) / name, directory=True)
        for name in names:
            path = Path(current) / name
            trusted(path, directory=False)
            values[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return values


def check_snapshot(snapshot):
    # Only this fixed, root-owned code and its copied dependencies can execute.
    trusted(snapshot, directory=True)
    for relative in ("admission.py", "receipt.json", "release-manifest.json", "version", str(UNIT)):
        trusted(snapshot / relative, directory=False)
    proof = json.loads((snapshot / "receipt.json").read_text())
    if proof.get("kind") != "CapivaraHybridPrivateSnapshot" or proof.get("artifact_origin_verified") is not True:
        raise PermissionError("missing signed release admission")
    if inventory(snapshot / "agents") != proof["agents_sha256"]:
        raise PermissionError("private helper executable inventory changed")
    # The new unit template is itself copied from the verified release.
    if hashlib.sha256((snapshot / UNIT).read_bytes()).hexdigest() != proof["unit_sha256"]:
        raise PermissionError("private helper unit changed")
    return proof


def check(installed, snapshot=SNAPSHOT):
    proof = check_snapshot(snapshot)
    for relative in ("version", "release-manifest.json"):
        path = Path(installed) / relative
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 1024 * 1024:
                raise PermissionError("unsafe installed release identity")
            current = stream.read(1024 * 1024 + 1)
        if (snapshot / relative).read_bytes() != current:
            raise PermissionError("private helper release does not match installed release")
    return proof


def reviewed_payload(target):
    if os.geteuid() != 0:
        raise PermissionError("root required")
    if Path(target) != REVIEW / "payload":
        raise PermissionError("Hybrid rotation requires the canonical reviewed payload")
    # Deliberately require the authenticated reviewed payload as the source.
    # The verifier must already be installed under separate root custody.
    trusted(VERIFIER, directory=False)
    for name in ("game-uptime-release-provenance.py", "game-uptime-release-integrity.py"):
        trusted(VERIFIER.with_name(name), directory=False)
    trusted(REVIEW, directory=True)
    payload = REVIEW / "payload"
    inventory(payload)
    for entry in REVIEW.iterdir():
        if entry != payload:
            trusted(entry, directory=False)
    spec = importlib.util.spec_from_file_location("hybrid_snapshot_release_review", VERIFIER)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    proof = verifier.verify_reviewed_artifact(payload)
    if not (proof.get("artifact_origin_verified") is True and proof.get("target_tree_bound_to_signed_tar") is True):
        raise PermissionError("reviewed package verification failed")
    return payload, proof


def require_quiescence():
    # Provision only during an explicitly quiesced conventional window.
    # No unit is started/stopped by this tool.
    for unit in ("dsm-dashboard.service", "dsm-dashboard-worker.service"):
        state = subprocess.check_output(["/usr/bin/systemctl", "show", unit, "-p", "ActiveState", "--value"], text=True, timeout=5).strip()
        if state != "inactive":
            raise PermissionError("Controller/Worker must be inactive")
    listing = subprocess.check_output(["/usr/bin/systemctl", "list-units", "--all", "--no-legend",
                                       "--plain", "dsm-hybrid-agent-backup-create@*.service"], text=True, timeout=5)
    for row in listing.splitlines():
        parts = row.split()
        if len(parts) < 4 or parts[2:4] not in (["inactive", "dead"], ["failed", "failed"]):
            raise PermissionError("private helper is not drained")
    jobs = subprocess.check_output(["/usr/bin/systemctl", "list-jobs", "--no-legend"], text=True, timeout=5)
    if "dsm-hybrid-agent-backup-create@" in jobs:
        raise PermissionError("private helper job pending")


def previous_path():
    return SNAPSHOT.with_name(SNAPSHOT.name + ".previous")


def exists(path):
    return path.exists() or path.is_symlink()


def stage_snapshot(payload, proof):
    trusted(SNAPSHOT.parent, directory=True)
    stage = Path(tempfile.mkdtemp(prefix=".hybrid-private-", dir=SNAPSHOT.parent))
    try:
        shutil.copytree(payload / "agents", stage / "agents")
        shutil.copyfile(payload / "installer/hybrid_private_snapshot.py", stage / "admission.py")
        for name in ("version", "release-manifest.json"):
            shutil.copyfile(payload / name, stage / name)
        (stage / UNIT.parent).mkdir()
        shutil.copyfile(payload / UNIT, stage / UNIT)
        for current, dirs, files in os.walk(stage):
            os.chmod(current, 0o700)
            for name in files:
                os.chmod(Path(current) / name, 0o600)
        receipt = {"kind": "CapivaraHybridPrivateSnapshot", **proof,
                   "agents_sha256": inventory(stage / "agents"),
                   "unit_sha256": hashlib.sha256((stage / UNIT).read_bytes()).hexdigest()}
        (stage / "receipt.json").write_text(json.dumps(receipt, sort_keys=True))
        (stage / "receipt.json").chmod(0o600)
        check(payload, stage)
        for current, dirs, files in os.walk(stage, topdown=False):
            for name in files:
                with (Path(current) / name).open("rb") as stream:
                    os.fsync(stream.fileno())
            sync_directory(Path(current))
        return stage
    except BaseException:
        shutil.rmtree(stage)
        raise


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_parent():
    sync_directory(SNAPSHOT.parent)


def provision():
    payload, proof = reviewed_payload(REVIEW / "payload")
    require_quiescence()
    # Initial admission remains explicit. Never overwrite a prior snapshot.
    if exists(SNAPSHOT) or exists(previous_path()):
        raise FileExistsError("retire previous admitted snapshot before provisioning")
    stage = stage_snapshot(payload, proof)
    try:
        os.rename(stage, SNAPSHOT)
        sync_parent()
        print("SIGNED_HYBRID_PRIVATE_SNAPSHOT_ADMITTED")
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def preflight_update(target):
    if exists(previous_path()):
        raise PermissionError("unfinished Hybrid snapshot rotation; recover before updating")
    check_snapshot(SNAPSHOT)
    return reviewed_payload(target)


def activate_update(target, installed):
    payload, proof = preflight_update(target)
    require_quiescence()
    stage = stage_snapshot(payload, proof)
    try:
        # Verify the candidate against the actual installed version before
        # making it reachable. The old snapshot is retained for rollback.
        check(installed, stage)
        os.rename(SNAPSHOT, previous_path())
        sync_parent()
        os.rename(stage, SNAPSHOT)
        sync_parent()
        check(installed, SNAPSHOT)
        print("SIGNED_HYBRID_PRIVATE_SNAPSHOT_ROTATED")
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def archive_snapshot(path, prefix):
    # Preserve the exact old signed snapshot rather than recursively deleting it.
    check_snapshot(path)
    archive = Path(tempfile.mkdtemp(prefix=prefix, dir=SNAPSHOT.parent))
    os.rename(path, archive / "snapshot")
    sync_directory(archive)
    sync_parent()
    print("Hybrid private snapshot retained: " + str(archive / "snapshot"))


def rollback_update():
    require_quiescence()
    if not exists(previous_path()):
        # No snapshot rotation started; the original remains in place.
        check_snapshot(SNAPSHOT)
        return
    check_snapshot(previous_path())
    if exists(SNAPSHOT):
        archive_snapshot(SNAPSHOT, ".hybrid-private-failed-")
    os.rename(previous_path(), SNAPSHOT)
    sync_parent()
    check_snapshot(SNAPSHOT)
    print("HYBRID_PRIVATE_SNAPSHOT_ROLLBACK_COMPLETE")


def finish_update(installed):
    check(installed, SNAPSHOT)
    archive_snapshot(previous_path(), ".hybrid-private-retired-")
    print("HYBRID_PRIVATE_SNAPSHOT_ROTATION_COMMITTED")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["provision"]:
            provision()
        elif len(sys.argv) == 3 and sys.argv[1] == "check":
            check(Path(sys.argv[2]))
        elif len(sys.argv) == 3 and sys.argv[1] == "preflight-update":
            preflight_update(Path(sys.argv[2]))
        elif len(sys.argv) == 4 and sys.argv[1] == "activate-update":
            activate_update(Path(sys.argv[2]), Path(sys.argv[3]))
        elif sys.argv[1:] == ["rollback-update"]:
            rollback_update()
        elif len(sys.argv) == 3 and sys.argv[1] == "finish-update":
            finish_update(Path(sys.argv[2]))
        else:
            raise ValueError("usage: provision | check INSTALLED_ROOT | preflight-update REVIEWED_PAYLOAD | activate-update REVIEWED_PAYLOAD INSTALLED_ROOT | rollback-update | finish-update INSTALLED_ROOT")
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print("Hybrid private snapshot unavailable: " + str(exc), file=sys.stderr)
        raise SystemExit(1)
