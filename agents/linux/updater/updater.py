#!/usr/bin/env python3
"""Privileged, rollback-safe Linux Agent updater."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

STATE_DIR = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent"))
INSTALL_ROOT = Path(os.environ.get("CAPIVARA_AGENT_ROOT", "/opt/capivara-agent"))
CONFIG_PATH = Path(os.environ.get("CAPIVARA_AGENT_CONFIG", "/etc/capivara-agent/agent.json"))
CLI_PATH = Path(os.environ.get("CAPIVARA_AGENT_CLI_PATH", "/usr/local/bin/cap"))
POLKIT_RULES_DIR = Path(os.environ.get("CAPIVARA_POLKIT_RULES_DIR", "/etc/polkit-1/rules.d"))
SYSTEMD_DIR = Path(os.environ.get("SYSTEMD_DIR", "/etc/systemd/system"))
REQUEST_PATH = STATE_DIR / "update-request.json"
RESULT_PATH = STATE_DIR / "update-result.json"
HISTORY_DIR = STATE_DIR / "update-history"
AGENT_LOG = STATE_DIR / "agent-runtime.log"
UNINSTALL_STATE_DIR = STATE_DIR / "uninstall"
UNINSTALL_PATH_UNIT = "capivara-agent-uninstall.path"
CONSOLE_READER_UNIT = "capivara-agent-console-reader.service"
REPOSITORY = os.environ.get("CAPIVARA_AGENT_GITHUB_REPOSITORY", "EzequielRibeiro/Distributed-Server-Manager")
# Fixed root-owned staging boundary; remote commands cannot supply arbitrary paths.
MANUAL_PACKAGE_DIR = Path("/var/cache/capivara-agent/manual")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ensure_state_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        metadata = STATE_DIR.stat()
        os.chown(path, metadata.st_uid, metadata.st_gid)
        # The runtime user needs traverse-only access through the Agent root
        # to the shared game-data directory. Private children remain 0700.
        os.chmod(path, 0o710 if path == STATE_DIR else 0o700)
    except OSError:
        pass


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    _ensure_state_directory(path.parent)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temp, 0o600)
    try:
        metadata = STATE_DIR.stat()
        os.chown(temp, metadata.st_uid, metadata.st_gid)
    except OSError:
        pass
    os.replace(temp, path)


def _write_result(status: str, **extra: Any) -> dict[str, Any]:
    payload = {"status": status, "generated_at": _utc_now(), **extra}
    _atomic_json(RESULT_PATH, payload)
    _atomic_json(
        HISTORY_DIR / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".json"),
        payload,
    )
    return payload


def _read_request_summary() -> dict[str, Any]:
    try:
        request = json.loads(REQUEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {
        key: request.get(key)
        for key in ("desired_version", "channel", "rollout_id", "batch_number")
    } if isinstance(request, dict) else {}


def _load_persistent_identity() -> dict[str, Any]:
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"persistent Agent identity is unreadable: {exc}") from exc
    if not isinstance(config, dict):
        raise RuntimeError("persistent Agent identity must be a JSON object")
    required = (
        "controller_url",
        "agent_id",
        "node_id",
        "fingerprint",
        "credential_id",
        "credential_secret",
    )
    missing = [key for key in required if not str(config.get(key) or "").strip()]
    if missing:
        raise RuntimeError(
            "persistent Agent identity is incomplete; relink/recovery required before update: "
            + ", ".join(missing)
        )
    if str(config.get("pairing_token") or "").strip():
        raise RuntimeError(
            "persistent Agent identity still contains a pairing_token; "
            "relink/recovery required before update"
        )
    return config


def _snapshot_persistent_config() -> tuple[bytes, os.stat_result]:
    return CONFIG_PATH.read_bytes(), CONFIG_PATH.stat()


def _write_persistent_config(payload: dict[str, Any], metadata: os.stat_result) -> None:
    temp = CONFIG_PATH.with_name(f".{CONFIG_PATH.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temp, metadata.st_mode & 0o7777)
    try:
        os.chown(temp, metadata.st_uid, metadata.st_gid)
    except OSError:
        pass
    os.replace(temp, CONFIG_PATH)


def _sync_persistent_version(version: str, identity: dict[str, Any]) -> None:
    current = _load_persistent_identity()
    for key in (
        "agent_id",
        "node_id",
        "controller_id",
        "fingerprint",
        "credential_id",
        "credential_secret",
    ):
        if current.get(key) != identity.get(key):
            raise RuntimeError(f"persistent Agent identity changed during update: {key}")
    metadata = CONFIG_PATH.stat()
    updated = dict(current)
    updated["capivara_version"] = version
    _write_persistent_config(updated, metadata)


def _restore_persistent_config(snapshot: tuple[bytes, os.stat_result]) -> None:
    content, metadata = snapshot
    temp = CONFIG_PATH.with_name(f".{CONFIG_PATH.name}.{os.getpid()}.rollback")
    temp.write_bytes(content)
    os.chmod(temp, metadata.st_mode & 0o7777)
    try:
        os.chown(temp, metadata.st_uid, metadata.st_gid)
    except OSError:
        pass
    os.replace(temp, CONFIG_PATH)


def _validate_persistent_version(version: str) -> None:
    config = _load_persistent_identity()
    if str(config.get("capivara_version") or "").strip() != version:
        raise RuntimeError("post-update persistent capivara_version validation failed")


def _download(url: str, path: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "Capivara-Agent-Updater"})
    with urllib.request.urlopen(request, timeout=60) as response, path.open("wb") as output:
        shutil.copyfileobj(response, output)


def _stage_local_manual_package(
    version: str, archive: Path, checksum: Path, manifest: Path,
) -> None:
    """Copy root-owned, operator-staged preview assets into the sandbox.

    The Agent may request a version but never an arbitrary source path.
    Parent and staging directories are owned by the updater effective UID,
    and the staging directory is private (0700).
    """
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[0-9A-Za-z.-]+", version):
        raise RuntimeError("local/manual requires a prerelease version")

    root = MANUAL_PACKAGE_DIR
    owner = os.geteuid()
    for directory in (root.parent, root):
        metadata = directory.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != owner
            or (metadata.st_mode & 0o022)
        ):
            raise PermissionError("unsafe local/manual package staging directory")
    if stat.S_IMODE(root.stat().st_mode) != 0o700:
        raise PermissionError("local/manual staging directory must be 0700")

    for destination in (archive, checksum, manifest):
        source = root / destination.name
        fd = os.open(source, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source_stream:
            metadata = os.fstat(source_stream.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or metadata.st_uid != owner
                or (stat.S_IMODE(metadata.st_mode) & 0o077)
            ):
                raise PermissionError("unsafe local/manual package artifact")
            with destination.open("xb") as output:
                shutil.copyfileobj(source_stream, output)


def _safe_extract(package: tarfile.TarFile, destination: Path) -> None:
    members = []
    for member in package.getmembers():
        name = PurePosixPath(member.name)
        if name.is_absolute() or ".." in name.parts:
            raise RuntimeError(f"unsafe archive path: {member.name}")
        if not (member.isfile() or member.isdir()):
            raise RuntimeError(f"unsupported archive member: {member.name}")
        members.append(member)
    package.extractall(destination, members=members)


def _load_manifest(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"invalid Agent manifest: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError("invalid Agent manifest")
    return value


def _verify_manifest(manifest: dict[str, Any], version: str, channel: str) -> None:
    if manifest.get("kind") != "CapivaraAgentPackage" or manifest.get("platform") != "linux":
        raise RuntimeError("invalid Linux Agent manifest")
    if str(manifest.get("version")) != version:
        raise RuntimeError("package version mismatch")
    expected = "beta" if channel in {"beta", "local/manual"} else "stable"
    if str(manifest.get("channel") or "").lower() != expected:
        raise RuntimeError("package channel mismatch")


def _verify_package(
    package_root: Path,
    version: str,
    channel: str,
    external_manifest: dict[str, Any],
) -> dict[str, Any]:
    manifest = _load_manifest(package_root / "manifest.json")
    _verify_manifest(manifest, version, channel)
    if manifest != external_manifest:
        raise RuntimeError("external and packaged manifests differ")
    for relative in manifest.get("required_files", []):
        path = package_root / str(relative)
        expected = ((manifest.get("files") or {}).get(relative) or {}).get("sha256")
        if (
            not path.is_file()
            or not expected
            or hashlib.sha256(path.read_bytes()).hexdigest() != expected
        ):
            raise RuntimeError(f"invalid package file: {relative}")
    return manifest


def _validate_python(package_root: Path) -> None:
    files = sorted(str(path) for path in (package_root / "agent").rglob("*.py"))
    completed = subprocess.run(
        ["python3", "-m", "py_compile", *files],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            (completed.stderr or completed.stdout or "Python validation failed")[:2000]
        )


def _mapping(package_root: Path) -> list[tuple[Path, Path, int, str]]:
    mapping: list[tuple[Path, Path, int, str]] = []
    for source in sorted((package_root / "agent" / "runtime").rglob("*.py")):
        rel = source.relative_to(package_root).as_posix()
        dest = INSTALL_ROOT / source.relative_to(package_root / "agent")
        mode = 0o755 if source.name in {
            "agent.py",
            "local_cli.py",
            "cap_dispatch.py",
            "game_data_executor.py",
            "provisioning_executor.py",
        } else 0o644
        mapping.append((source, dest, mode, rel))

    for source in sorted((package_root / "agent" / "common").glob("*.py")):
        rel = source.relative_to(package_root).as_posix()
        dest = INSTALL_ROOT / "common" / source.name
        mapping.append((source, dest, 0o644, rel))

    # New packages carry a complete, fixed allowlist of operator staging assets.
    # Legacy packages omit this directory; never activate live proof services
    # or write the protected root snapshot as part of an Agent update.
    proof = package_root / "agent" / "prestart"
    if proof.exists():
        for name in ("broker.py", "client.py", "validate.py", "stage.py",
                     "capivara-dayz-prestart.socket", "capivara-dayz-prestart@.service"):
            relative = "agent/prestart/" + name
            source = package_root / relative
            if not source.is_file():
                raise ValueError("incomplete pre-start staging payload: " + name)
            mapping.append((source, INSTALL_ROOT / "prestart" / name, 0o644, relative))

    fixed = [
        (
            package_root / "agent/privileged/materialize_instance.py",
            INSTALL_ROOT / "privileged/materialize_instance.py",
            0o755,
            "agent/privileged/materialize_instance.py",
        ),
        (
            package_root / "agent/privileged/reconcile_firewall.py",
            INSTALL_ROOT / "privileged/reconcile_firewall.py",
            0o755,
            "agent/privileged/reconcile_firewall.py",
        ),
        (
            package_root / "agent/privileged/reconcile_runtime_identity.py",
            INSTALL_ROOT / "privileged/reconcile_runtime_identity.py",
            0o755,
            "agent/privileged/reconcile_runtime_identity.py",
        ),
        (
            package_root / "agent/privileged/uninstall_agent.py",
            INSTALL_ROOT / "privileged/uninstall_agent.py",
            0o755,
            "agent/privileged/uninstall_agent.py",
        ),
        (
            package_root / "agent/privileged/console_journal_reader.py",
            INSTALL_ROOT / "privileged/console_journal_reader.py",
            0o755,
            "agent/privileged/console_journal_reader.py",
        ),
        (
            package_root / "agent/privileged/prepare_customer_files.py",
            INSTALL_ROOT / "privileged/prepare_customer_files.py",
            0o755,
            "agent/privileged/prepare_customer_files.py",
        ),
        (
            package_root / "agent/privileged/restore_instance_backup.py",
            INSTALL_ROOT / "privileged/restore_instance_backup.py",
            0o755,
            "agent/privileged/restore_instance_backup.py",
        ),
        (
            package_root / "agent/privileged/create_instance_backup.py",
            INSTALL_ROOT / "privileged/create_instance_backup.py",
            0o755,
            "agent/privileged/create_instance_backup.py",
        ),
        (
            package_root / "agent/policy/49-capivara-agent-instance-units.rules",
            POLKIT_RULES_DIR / "49-capivara-agent-instance-units.rules",
            0o644,
            "agent/policy/49-capivara-agent-instance-units.rules",
        ),
        (
            package_root / "services/capivara-agent.service",
            SYSTEMD_DIR / "capivara-agent.service",
            0o644,
            "services/capivara-agent.service",
        ),
        (
            package_root / "services/capivara-agent-console-reader.service",
            SYSTEMD_DIR / "capivara-agent-console-reader.service",
            0o644,
            "services/capivara-agent-console-reader.service",
        ),
        (
            package_root / "services/capivara-agent-update.service",
            SYSTEMD_DIR / "capivara-agent-update.service",
            0o644,
            "services/capivara-agent-update.service",
        ),
        (
            package_root / "services/capivara-agent-update.path",
            SYSTEMD_DIR / "capivara-agent-update.path",
            0o644,
            "services/capivara-agent-update.path",
        ),
        (
            package_root / "services/capivara-agent-materialize@.service",
            SYSTEMD_DIR / "capivara-agent-materialize@.service",
            0o644,
            "services/capivara-agent-materialize@.service",
        ),
        (
            package_root / "services/capivara-agent-firewall@.service",
            SYSTEMD_DIR / "capivara-agent-firewall@.service",
            0o644,
            "services/capivara-agent-firewall@.service",
        ),
        (
            package_root / "services/capivara-agent-backup-restore@.service",
            SYSTEMD_DIR / "capivara-agent-backup-restore@.service",
            0o644,
            "services/capivara-agent-backup-restore@.service",
        ),
        (
            package_root / "services/capivara-agent-backup-create@.service",
            SYSTEMD_DIR / "capivara-agent-backup-create@.service",
            0o644,
            "services/capivara-agent-backup-create@.service",
        ),
        (
            package_root / "services/capivara-agent-runtime-identity.service",
            SYSTEMD_DIR / "capivara-agent-runtime-identity.service",
            0o644,
            "services/capivara-agent-runtime-identity.service",
        ),
        (
            package_root / "services/capivara-agent-uninstall.path",
            SYSTEMD_DIR / "capivara-agent-uninstall.path",
            0o644,
            "services/capivara-agent-uninstall.path",
        ),
        (
            package_root / "services/capivara-agent-uninstall.service",
            SYSTEMD_DIR / "capivara-agent-uninstall.service",
            0o644,
            "services/capivara-agent-uninstall.service",
        ),
        (
            package_root / "agent/updater/updater.py",
            INSTALL_ROOT / "updater/updater.py",
            0o755,
            "agent/updater/updater.py",
        ),
        (
            package_root / "manifest.json",
            INSTALL_ROOT / "manifest.json",
            0o644,
            "manifest.json",
        ),
        (
            package_root / "VERSION",
            INSTALL_ROOT / "VERSION",
            0o644,
            "VERSION",
        ),
    ]
    return mapping + fixed


def _validate_cli_target() -> tuple[bool, str | None]:
    if not (CLI_PATH.exists() or CLI_PATH.is_symlink()):
        return False, None
    if not CLI_PATH.is_symlink():
        raise RuntimeError(f"{CLI_PATH} exists and is not managed by Capivara Agent")
    target = os.path.realpath(CLI_PATH)
    allowed = {
        os.path.realpath(INSTALL_ROOT / "runtime/local_cli.py"),
        os.path.realpath(INSTALL_ROOT / "runtime/cap_dispatch.py"),
    }
    if target not in allowed:
        raise RuntimeError(f"{CLI_PATH} points outside the Capivara Agent installation")
    return True, os.readlink(CLI_PATH)


def _reconcile_cli() -> None:
    CLI_PATH.parent.mkdir(parents=True, exist_ok=True)
    expected = INSTALL_ROOT / "runtime/cap_dispatch.py"
    temp = CLI_PATH.with_name(f".{CLI_PATH.name}.{os.getpid()}.new")
    try:
        temp.unlink()
    except FileNotFoundError:
        pass
    os.symlink(str(expected), temp)
    os.replace(temp, CLI_PATH)


def _restore_cli(existed: bool, old_target: str | None) -> None:
    try:
        CLI_PATH.unlink()
    except FileNotFoundError:
        pass
    if existed and old_target is not None:
        os.symlink(old_target, CLI_PATH)


def _snapshot_files(
    mapping: list[tuple[Path, Path, int, str]],
    backup_root: Path,
) -> dict[Path, Path | None]:
    snapshots: dict[Path, Path | None] = {}
    for index, (_, destination, _, _) in enumerate(mapping):
        if destination.is_file():
            backup = backup_root / str(index)
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(destination, backup)
            snapshots[destination] = backup
        else:
            snapshots[destination] = None
    return snapshots


def _restore_files(snapshots: dict[Path, Path | None]) -> None:
    for destination, backup in reversed(list(snapshots.items())):
        if backup is None:
            try:
                destination.unlink()
            except FileNotFoundError:
                pass
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            temp = destination.with_name(f".{destination.name}.rollback")
            shutil.copy2(backup, temp)
            os.replace(temp, destination)


def _apply_files(mapping: list[tuple[Path, Path, int, str]]) -> None:
    for source, destination, mode, _ in mapping:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp = destination.with_name(f".{destination.name}.{os.getpid()}.new")
        shutil.copy2(source, temp)
        os.chmod(temp, mode)
        os.replace(temp, destination)


def _daemon_reload() -> None:
    completed = subprocess.run(
        ["systemctl", "daemon-reload"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            (completed.stderr or completed.stdout or "systemctl daemon-reload failed")[:2000]
        )


def _unit_enabled(unit: str) -> bool:
    try:
        return subprocess.run(
            ["systemctl", "is-enabled", "--quiet", unit],
            check=False,
            timeout=10,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0
    except OSError:
        return False


def _set_console_reader(enabled: bool) -> None:
    action = "enable" if enabled else "disable"
    completed = subprocess.run(
        ["systemctl", action, "--now", CONSOLE_READER_UNIT],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or completed.stdout or f"systemctl {action} console reader failed")[:2000])


def _set_uninstall_watch(enabled: bool) -> None:
    action = "enable" if enabled else "disable"
    completed = subprocess.run(
        ["systemctl", action, "--now", UNINSTALL_PATH_UNIT],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            (
                completed.stderr
                or completed.stdout
                or f"systemctl {action} uninstall watch failed"
            )[:2000]
        )


def _reconcile_runtime_identity() -> None:
    completed = subprocess.run(
        ["systemctl", "start", "capivara-agent-runtime-identity.service"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            (
                completed.stderr
                or completed.stdout
                or "runtime identity reconciliation failed"
            )[:2000]
        )


def _validate_installed(
    version: str,
    manifest: dict[str, Any],
    mapping: list[tuple[Path, Path, int, str]],
) -> None:
    if (INSTALL_ROOT / "VERSION").read_text(encoding="utf-8").strip() != version:
        raise RuntimeError("post-update VERSION validation failed")
    files = manifest.get("files") or {}
    for _, destination, _, relative in mapping:
        if relative in {"manifest.json", "VERSION"}:
            continue
        expected = ((files.get(relative) or {}).get("sha256"))
        if not expected or hashlib.sha256(destination.read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"post-update checksum mismatch: {relative}")
    if (
        not CLI_PATH.is_symlink()
        or os.path.realpath(CLI_PATH)
        != os.path.realpath(INSTALL_ROOT / "runtime/cap_dispatch.py")
    ):
        raise RuntimeError("Agent CLI symlink target is invalid")


def _log_checkpoint() -> tuple[int | None, int]:
    try:
        stat = AGENT_LOG.stat()
        return stat.st_ino, stat.st_size
    except OSError:
        return None, 0


def _heartbeat_ok_since(
    checkpoint: tuple[int | None, int],
    expected_agent_id: str,
) -> bool:
    old_inode, old_size = checkpoint
    try:
        stat = AGENT_LOG.stat()
        start = old_size if old_inode == stat.st_ino and stat.st_size >= old_size else 0
        with AGENT_LOG.open("rb") as handle:
            handle.seek(start)
            payload = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    expected = f"INFO heartbeat ok agent={expected_agent_id} health=online status=active"
    return expected in payload


def _restart_agent(expected_agent_id: str) -> None:
    # Take the checkpoint after the old process has stopped so a final
    # heartbeat from that process cannot satisfy readiness for its successor.
    for action in ("stop", "start"):
        if action == "start":
            checkpoint = _log_checkpoint()
        completed = subprocess.run(
            ["systemctl", action, "capivara-agent.service"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                (completed.stderr or completed.stdout or f"Agent {action} failed")[:2000]
            )
    deadline = time.monotonic() + 45.0
    observed_active = False
    while time.monotonic() < deadline:
        active = subprocess.run(
            ["systemctl", "is-active", "--quiet", "capivara-agent.service"],
            check=False,
            timeout=5,
        ).returncode == 0
        if active:
            observed_active = True
            if _heartbeat_ok_since(checkpoint, expected_agent_id):
                return
        elif observed_active:
            raise RuntimeError(
                "Agent service left active state before confirming a post-update heartbeat"
            )
        time.sleep(0.5)
    if not observed_active:
        raise RuntimeError("Agent service did not become active after update")
    raise RuntimeError(
        "Agent did not confirm an accepted post-update heartbeat within 45 seconds"
    )


def apply_request(*, backup_lock_namespace="legacy") -> int:
    if os.geteuid() != 0:
        raise RuntimeError("Linux Agent updater must run as root")
    request = json.loads(REQUEST_PATH.read_text(encoding="utf-8"))
    if not isinstance(request, dict):
        raise RuntimeError("invalid update request")
    version = str(request.get("desired_version", "")).strip()
    channel = str(request.get("channel", "stable")).strip().lower()
    if not version:
        raise RuntimeError("desired_version is required")
    if channel not in {"stable", "beta", "local/manual"}:
        raise RuntimeError("unsupported update channel")
    if channel == "local/manual" and not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+-[0-9A-Za-z.-]+",
        version.removeprefix("v"),
    ):
        raise RuntimeError("local/manual requires a prerelease version")

    identity = _load_persistent_identity()
    persistent_config_snapshot = _snapshot_persistent_config()
    expected_agent_id = str(identity["agent_id"])
    plain = version[1:] if version.startswith("v") else version
    tag = version if version.startswith("v") else f"v{version}"
    package_name = f"capivara-agent-linux-{plain}"
    archive_name = package_name + ".tar.gz"
    manifest_name = package_name + ".manifest.json"
    base = f"https://github.com/{REPOSITORY}/releases/download/{tag}"

    with tempfile.TemporaryDirectory(prefix="capivara-agent-update-") as temporary:
        work = Path(temporary)
        archive = work / archive_name
        checksum = work / f"{archive_name}.sha256"
        external_path = work / manifest_name
        if channel == "local/manual":
            _stage_local_manual_package(plain, archive, checksum, external_path)
        else:
            _download(f"{base}/{archive_name}", archive)
            _download(f"{base}/{archive_name}.sha256", checksum)
            _download(f"{base}/{manifest_name}", external_path)
        if (
            checksum.read_text().split()[0].strip().lower()
            != hashlib.sha256(archive.read_bytes()).hexdigest()
        ):
            raise RuntimeError("release checksum mismatch")

        external = _load_manifest(external_path)
        _verify_manifest(external, plain, channel)
        extract = work / "extract"
        extract.mkdir()
        with tarfile.open(archive, "r:gz") as package:
            _safe_extract(package, extract)
        root = extract / package_name
        manifest = _verify_package(root, plain, channel, external)
        if backup_lock_namespace == "protected-v1":
            from permission_lock_migration import require_package_contract
            require_package_contract(manifest, backup_lock_namespace)
        _validate_python(root)

        mapping = _mapping(root)
        cli_existed, old_cli_target = _validate_cli_target()
        snapshots = _snapshot_files(mapping, work / "rollback")
        uninstall_watch_was_enabled = _unit_enabled(UNINSTALL_PATH_UNIT)
        console_reader_was_enabled = _unit_enabled(CONSOLE_READER_UNIT)

        try:
            _apply_files(mapping)
            _sync_persistent_version(plain, identity)
            _ensure_state_directory(STATE_DIR / "privileged-firewall")
            _ensure_state_directory(UNINSTALL_STATE_DIR)
            _daemon_reload()
            _set_uninstall_watch(True)
            _set_console_reader(True)
            subprocess.run(["systemctl", "restart", CONSOLE_READER_UNIT], check=True, timeout=30)
            _reconcile_runtime_identity()
            _reconcile_cli()
            _validate_installed(plain, manifest, mapping)
            _validate_persistent_version(plain)
            _restart_agent(expected_agent_id)
        except Exception as update_error:
            rollback_errors: list[str] = []

            def rollback_step(label: str, action) -> None:
                try:
                    action()
                except Exception as rollback_error:
                    rollback_errors.append(f"{label}: {rollback_error}")

            rollback_step("disable uninstall watch", lambda: _set_uninstall_watch(False))
            rollback_step("disable console reader", lambda: _set_console_reader(False))
            rollback_step("managed files", lambda: _restore_files(snapshots))
            rollback_step(
                "persistent Agent config",
                lambda: _restore_persistent_config(persistent_config_snapshot),
            )
            rollback_step("CLI", lambda: _restore_cli(cli_existed, old_cli_target))
            rollback_step("systemd daemon-reload", _daemon_reload)
            if uninstall_watch_was_enabled:
                rollback_step("restore uninstall watch", lambda: _set_uninstall_watch(True))
            if console_reader_was_enabled:
                rollback_step("restore console reader", lambda: _set_console_reader(True))
            rollback_step("Agent recovery", lambda: _restart_agent(expected_agent_id))
            if rollback_errors:
                raise RuntimeError(
                    f"{update_error}; rollback incomplete: " + "; ".join(rollback_errors)
                ) from update_error
            raise

    REQUEST_PATH.unlink(missing_ok=True)
    _write_result(
        "applied",
        installed_version=plain,
        desired_version=plain,
        channel=channel,
        rollout_id=request.get("rollout_id"),
        batch_number=request.get("batch_number"),
        source=(f"local-manual:{manifest.get('git_commit')}"
                if channel == "local/manual"
                else f"github-release:{REPOSITORY}@{tag}"),
    )
    return 0


def _execute_request(*, backup_lock_namespace="legacy") -> int:
    summary = _read_request_summary()
    try:
        if backup_lock_namespace == "legacy":
            return apply_request()
        return apply_request(backup_lock_namespace=backup_lock_namespace)
    except Exception as exc:
        REQUEST_PATH.unlink(missing_ok=True)
        _write_result("failed", **summary, error=str(exc)[:2000])
        return 1


def main() -> int:
    # The independent installed Agent updater is a mutator too. It must
    # share the persistent admission inode with the retained coordinator,
    # including during its own rollback, before consuming a request.
    installed = Path("/opt/capivara-agent")
    if (INSTALL_ROOT != installed and
            Path(__file__).resolve() != installed / "updater/updater.py"):
        # Preserve the existing isolated package/rollback test entrypoint.
        return _execute_request()
    runtime = str(Path(__file__).resolve().parents[1] / "runtime")
    sys.path.insert(0, runtime)
    try:
        from game_uptime_privileged_flock import exclusive_update_admission
        from game_uptime_maintenance_hold import observe
        from permission_lock_cutover import check_installation
        with exclusive_update_admission(provision=False):
            namespace = check_installation("standalone-linux", STATE_DIR)
            if observe().get("active") is not False:
                print("Agent update deferred: DSM maintenance or recovery hold active",
                      file=sys.stderr)
                return 2
            if namespace == "legacy":
                return _execute_request()
            return _execute_request(backup_lock_namespace=namespace)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError):
        # A busy, missing or untrusted mutex is not an update failure.
        # Leave the original request and result untouched for operator retry.
        print("Agent update deferred: DSM update admission unavailable",
              file=sys.stderr)
        return 2
    finally:
        sys.path.remove(runtime)


if __name__ == "__main__":
    raise SystemExit(main())
