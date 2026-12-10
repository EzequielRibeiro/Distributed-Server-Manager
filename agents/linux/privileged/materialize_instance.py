#!/usr/bin/env python3
"""Root-owned helper that applies/removes only validated Capivara instance runtimes."""
from __future__ import annotations

import grp
import hashlib
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

INSTALL_ROOT = Path(os.environ.get("CAPIVARA_AGENT_ROOT", "/opt/capivara-agent"))
RUNTIME_DIR = INSTALL_ROOT / "runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from catalog_runtime_policy import materialize_network_properties, materialize_templates
from content_activation_runtime import materialize_content_activation
from minecraft_rcon_secret import materialize_password as materialize_minecraft_rcon_password
from palworld_admin_secret import materialize_admin_password
from server_settings_runtime import materialize_server_settings
from server_settings_surface import materialize_dynamic_values
from materializers import resolve_materializer
from runtime_spec import validate_runtime_spec
from game_uptime_privileged_admission import (
    require_privileged_mutation_admission, privileged_mutation_blocked,
    fence_privileged_helper_run, shared_privileged_helper_lock,
)
from storage_pools import resolve_storage_pool

COMMON_DIR = INSTALL_ROOT / "common"
if not COMMON_DIR.is_dir():
    COMMON_DIR = Path(__file__).resolve().parents[2] / "common"
if str(COMMON_DIR) not in sys.path:
    sys.path.insert(0, str(COMMON_DIR))

from minecraft_committed_content_guard import refuse_content_sync_during_serverpack_transaction

STATE_DIR = Path(os.environ.get("CAPIVARA_AGENT_STATE_DIR", "/var/lib/capivara-agent"))
CONFIG_PATH = Path(os.environ.get("CAPIVARA_AGENT_CONFIG", "/etc/capivara-agent/agent.json"))
REQUEST_ROOT = STATE_DIR / "privileged-materialization"
_DEFAULT_RUNTIME_USER = "capivara-instance"
_AGENT_GROUP = "capivara-agent"
_FORBIDDEN_STORAGE_ROOTS = tuple(Path(value) for value in ("/boot", "/dev", "/etc", "/proc", "/root", "/run", "/sys", "/usr"))


def _token(value: Any, label: str = "instance_id", max_length: int = 191) -> str:
    text = str(value or "").strip()
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
    if not text or len(text) > max_length or any(ch not in allowed for ch in text):
        raise ValueError(f"invalid {label}")
    return text


def _storage_root(value: Any, label: str) -> Path:
    raw = str(value or "").strip()
    path = Path(raw)
    if not raw or not path.is_absolute():
        raise RuntimeError(f"{label} must be an absolute path")
    resolved = path.resolve(strict=False)
    if resolved == Path("/"):
        raise RuntimeError(f"{label} cannot be filesystem root")
    for forbidden in _FORBIDDEN_STORAGE_ROOTS:
        try:
            resolved.relative_to(forbidden)
        except ValueError:
            continue
        raise RuntimeError(f"{label} is inside a protected system path")
    return resolved


def _instance_storage_root(config: dict[str, Any], storage_pool_id: str | None = None) -> Path:
    try:
        pool = resolve_storage_pool(config, storage_pool_id)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    return _storage_root(pool["root_path"], f"Agent storage pool {pool['id']} root")


def _write_result(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temp, 0o600)
    try:
        account = pwd.getpwnam(os.environ.get("CAPIVARA_AGENT_RESULT_USER", "capivara-agent"))
        os.chown(temp, account.pw_uid, account.pw_gid)
    except (KeyError, OSError):
        pass
    os.replace(temp, path)


def _validate_runtime_user(user: str) -> pwd.struct_passwd:
    try:
        group = grp.getgrnam(_AGENT_GROUP)
    except KeyError as exc:
        raise RuntimeError("capivara-agent group is unavailable") from exc
    try:
        account = pwd.getpwnam(user)
    except KeyError as exc:
        raise RuntimeError(f"runtime user does not exist: {user}") from exc
    if user == _DEFAULT_RUNTIME_USER:
        memberships = set(os.getgrouplist(user, account.pw_gid))
        if group.gr_gid not in memberships:
            raise RuntimeError("capivara-instance is not associated with capivara-agent group")
    return account


def _runtime_boundary(working_directory: str, user: str) -> tuple[Path, Path] | None:
    if user != _DEFAULT_RUNTIME_USER:
        return None
    state = STATE_DIR.resolve()
    game_data = (STATE_DIR / "game-data").resolve()
    working = Path(working_directory).resolve()
    try:
        working.relative_to(game_data)
    except ValueError:
        return None
    if not state.is_dir() or not game_data.is_dir() or not working.is_dir():
        raise RuntimeError("runtime working directory is unavailable")
    return state, game_data


def _prepare_runtime_access(working_directory: str, user: str) -> None:
    boundary = _runtime_boundary(working_directory, user)
    if boundary is None:
        return
    try:
        runtime_group = grp.getgrnam(_AGENT_GROUP)
    except KeyError as exc:
        raise RuntimeError("capivara-agent group is unavailable") from exc
    for path, required in ((boundary[0], 0o010), (boundary[1], 0o050)):
        current = path.stat()
        if current.st_gid != runtime_group.gr_gid:
            os.chown(path, -1, runtime_group.gr_gid)
            current = path.stat()
        mode = stat.S_IMODE(current.st_mode)
        if (mode & required) != required:
            os.chmod(path, mode | required)


def _validate_runtime_access(working_directory: str, user: str) -> None:
    boundary = _runtime_boundary(working_directory, user)
    if boundary is None:
        return
    try:
        runtime_group = grp.getgrnam(_AGENT_GROUP)
    except KeyError as exc:
        raise RuntimeError("capivara-agent group is unavailable") from exc
    state, game_data = boundary
    state_stat = state.stat()
    game_stat = game_data.stat()
    if state_stat.st_gid != runtime_group.gr_gid or game_stat.st_gid != runtime_group.gr_gid:
        raise RuntimeError("Hybrid runtime directories are not owned by the runtime group")
    if not (state_stat.st_mode & 0o010):
        raise RuntimeError("Agent state root is not traversable by runtime group")
    if (game_stat.st_mode & 0o050) != 0o050:
        raise RuntimeError("game-data is not readable/traversable by runtime group")


def _within(root: Path, value: str, label: str) -> Path:
    root = root.resolve()
    path = Path(value).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise RuntimeError(f"{label} escapes its allowed root") from exc
    return path


def _serverpack_migration_root(spec: dict[str, Any], config: dict[str, Any], *, allow_missing_active: bool = False) -> Path:
    """Resolve a Minecraft Java instance root without trusting request paths.

    All privileged migration phases must derive their root from the Agent's
    configured storage pool, not an arbitrary path supplied by the Worker.
    """
    if str(spec.get("game_id") or "").lower() != "minecraft":
        raise RuntimeError("Server Pack migration requires Minecraft")
    if not str(spec.get("environment_id") or "").lower().startswith("minecraft.java."):
        raise RuntimeError("Server Pack migration requires Minecraft Java")
    instance_id = _token(spec["instance_id"])
    storage_root = _instance_storage_root(config, spec.get("storage_pool_id"))
    expected = storage_root / instance_id
    configured = Path(str(spec.get("instance_state_root") or ""))
    if not configured.is_absolute() or configured != expected:
        raise RuntimeError("Server Pack migration instance root differs from storage policy")
    if expected.is_symlink() or not expected.is_dir():
        raise RuntimeError("Server Pack migration instance root is unsafe")
    if expected.resolve() != configured.resolve():
        raise RuntimeError("Server Pack migration instance root resolves outside storage policy")
    # Never permit root operations through a symlink at a storage boundary.
    if storage_root.is_symlink() or not storage_root.is_dir():
        raise RuntimeError("Server Pack migration storage root is unsafe")
    active = expected / "runtime"
    if active.is_symlink() or (not active.is_dir() and not (allow_missing_active and not active.exists())):
        raise RuntimeError("Server Pack migration active runtime is unsafe")
    if Path(str(spec.get("working_directory") or "")) != active:
        raise RuntimeError("Server Pack migration working directory differs from storage policy")
    return expected


def _serverpack_migration_paths(spec: dict[str, Any], config: dict[str, Any], *, allow_missing_active: bool = False) -> dict[str, Path]:
    """Bind privileged migration writes to fixed, instance-local filenames."""
    root = _serverpack_migration_root(spec, config, allow_missing_active=allow_missing_active)
    control = root / ".dsm"
    if control.is_symlink() or (control.exists() and not control.is_dir()):
        raise RuntimeError("Server Pack migration control directory is unsafe")
    stage = root / "runtime.migration-stage"
    rollback = root / "runtime.migration-rollback"
    failed = root / "runtime.migration-failed"
    for label, path in (("stage", stage), ("rollback", rollback), ("failed", failed)):
        if path.is_symlink():
            raise RuntimeError(f"Server Pack migration {label} directory is unsafe")
    journal = control / "minecraft-serverpack-migration.json"
    journal_temp = control / ".minecraft-serverpack-migration.json.tmp"
    for path in (journal, journal_temp):
        if path.is_symlink():
            raise RuntimeError("Server Pack migration journal path is unsafe")
    return {
        "root": root, "active": root / "runtime", "control": control,
        "stage": stage, "rollback": rollback, "failed": failed,
        "journal": journal, "journal_temp": journal_temp,
    }


def _serverpack_require_inactive(instance_id: str) -> None:
    """Independently confirm the game unit is stopped before filesystem mutation."""
    unit = f"capivara-instance-{_token(instance_id)}.service"
    completed = subprocess.run(
        ["systemctl", "show", unit, "--property=LoadState", "--property=ActiveState", "--no-pager"],
        capture_output=True, text=True, timeout=15, check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError("Server Pack migration cannot verify instance systemd state")
    properties = dict(line.split("=", 1) for line in completed.stdout.splitlines() if "=" in line)
    if properties.get("LoadState") != "loaded" or properties.get("ActiveState") != "inactive":
        raise RuntimeError("Server Pack migration requires an inactive loaded instance unit")


def _serverpack_prepare_inputs(
    spec: dict[str, Any], config: dict[str, Any], *,
    migration_value: Any, selection: Any,
) -> dict[str, Any]:
    """Extract the re-attested archive under the fixed private control root."""
    from content_upload_quarantine import quarantine_destination, validate_quarantine_archive
    from minecraft_serverpack_migration_adapter import prepare_migration_inputs
    from minecraft_serverpack_migration_contract import validate_minecraft_serverpack_migration

    paths = _serverpack_migration_paths(spec, config)
    if paths["journal"].exists() or paths["journal_temp"].exists():
        raise RuntimeError("Server Pack migration journal already exists")
    if paths["stage"].exists() or paths["rollback"].exists() or paths["failed"].exists():
        raise RuntimeError("Server Pack migration destination already occupied")
    migration = validate_minecraft_serverpack_migration(
        migration_value, instance_id=str(spec["instance_id"])
    )
    archive = quarantine_destination(
        spec["instance_id"], migration["transfer_id"], migration["filename"]
    )
    if validate_quarantine_archive(archive).get("archive_type") != "zip":
        raise RuntimeError("Server Pack migration requires a quarantined ZIP")
    control = paths["control"]
    stage = control / "pr855-serverpack-stage"
    if stage.is_symlink():
        raise RuntimeError("Server Pack input stage is unsafe")
    if stage.exists():
        if not stage.is_dir():
            raise RuntimeError("Server Pack input stage is not a directory")
        _reject_symlinks(stage, label="Server Pack input stage")
        shutil.rmtree(stage)
    from backup_storage_accounting import stamp_managed_storage

    prepared = prepare_migration_inputs(
        archive=archive, stage_root=stage,
        migration=migration, selection=selection,
    )
    stamp_managed_storage(paths["root"], stage, transaction=migration["migration_plan_sha256"])
    return prepared


def _serverpack_build_candidate(
    spec: dict[str, Any], config: dict[str, Any], *,
    loader_seed_value: Any, target_loader_version: Any,
) -> dict[str, Any]:
    """Build an isolated candidate as root, never mutate the live runtime."""
    from game_data_state import GAME_DATA_ROOT
    from minecraft_serverpack_migration_runtime_stage import build_staged_runtime

    paths = _serverpack_migration_paths(spec, config)
    stage = paths["control"] / "pr855-serverpack-stage"
    if stage.is_symlink() or not stage.is_dir():
        raise RuntimeError("Server Pack input stage is missing or unsafe")
    seed_root = Path(GAME_DATA_ROOT) / "minecraft"
    seed = _within(seed_root, str(loader_seed_value or ""), "NeoForge loader seed")
    if not seed.is_dir() or seed.is_symlink() or seed == seed_root:
        raise RuntimeError("NeoForge loader seed is missing or unsafe")
    version = _token(target_loader_version, "target_loader_version", 80)
    if paths["stage"].exists() or paths["stage"].is_symlink():
        raise RuntimeError("Server Pack candidate already exists")
    if paths["journal"].exists() or paths["journal_temp"].exists():
        raise RuntimeError("Server Pack migration has a pending journal")
    from backup_storage_accounting import stamp_managed_storage

    staged = build_staged_runtime(
        active_runtime=paths["active"], target_loader_seed=seed,
        serverpack_stage=stage, destination=paths["stage"],
        target_loader_version=version,
    )
    stamp_managed_storage(paths["root"], paths["stage"])
    return staged


def _serverpack_swap_phase(
    spec: dict[str, Any], config: dict[str, Any], *,
    phase: Any, migration_plan_sha256: Any = None,
    target_loader_version: Any = None, backup: Any = None,
    readiness_evidence: Any = None, provisioning_id: Any = None,
) -> dict[str, Any]:
    """Only expose fixed transaction journal/swap phases to the root helper."""
    import minecraft_serverpack_migration_swap as swap

    operation = str(phase or "").strip()
    if operation not in {"prepare", "switch", "commit", "recover", "archive-committed", "cleanup-finalized", "archive-recovered", "cleanup-recovered"}:
        raise RuntimeError("unsupported Server Pack migration phase")
    paths = _serverpack_migration_paths(spec, config, allow_missing_active=(operation == "recover"))
    if operation in {"archive-recovered", "cleanup-recovered"}:
        from hybrid_private_storage import read_service_json
        from minecraft_serverpack_recovered_cleanup import cleanup_recovered_candidate
        from minecraft_serverpack_migration_provisioning import _attest_retained_backup
        from permission_policy import backup_create_lock

        account = pwd.getpwnam(os.environ.get("CAPIVARA_AGENT_RESULT_USER", "capivara-agent"))
        identity = (account.pw_uid, account.pw_gid)
        instance_id = spec["instance_id"]
        recovery = read_service_json(STATE_DIR / "recovery-evidence" / f"{instance_id}.json", identity)
        if operation == "archive-recovered":
            return cleanup_recovered_candidate(
                paths["root"], instance_id=instance_id, agent_id=config.get("agent_id"),
                recovery=recovery, archive_only=True,
            )
        with backup_create_lock(STATE_DIR, instance_id, existing_identity=identity, nonblocking=True):
            return cleanup_recovered_candidate(
                paths["root"], instance_id=instance_id, agent_id=config.get("agent_id"),
                recovery=recovery, attest_backup=_attest_retained_backup,
            )
    if operation == "cleanup-finalized":
        from hybrid_private_storage import read_service_json
        from minecraft_serverpack_finalization_checkpoint import cleanup_finalized_rollback, cleanup_finalized_staging
        from minecraft_serverpack_migration_provisioning import _attest_retained_backup
        from provisioning_state import paths as provisioning_paths
        from runtime_operations import _path as operation_path

        account = pwd.getpwnam(os.environ.get("CAPIVARA_AGENT_RESULT_USER", "capivara-agent"))
        identity = (account.pw_uid, account.pw_gid)
        instance_id = spec["instance_id"]
        pid = _token(provisioning_id, "provisioning_id")
        outer = read_service_json(operation_path(instance_id), identity)
        published = read_service_json(provisioning_paths(pid)[1], identity)
        if (outer.get("instance_id") != instance_id or outer.get("agent_id") != config.get("agent_id")
                or published.get("provisioning_id") != pid):
            raise PermissionError("Server Pack cleanup identity mismatch")
        backup = (published.get("minecraft_serverpack_migration") or {}).get("backup") or {}
        actual = _attest_retained_backup(backup.get("backup_id"), instance_id)
        if any(actual.get(key) != backup.get(key) for key in ("backup_id", "sha256", "size_bytes")):
            raise PermissionError("Server Pack cleanup backup identity mismatch")
        archive = cleanup_finalized_rollback(paths["root"], operation=outer, provisioning=published)
        cleanup_finalized_staging(paths["root"], archive, transaction=outer["migration_plan_sha256"])
        return {"status": "cleaned", "provisioning_id": pid}
    if operation == "archive-committed":
        from backup_storage_accounting import stamp_managed_storage
        archived = swap.archive_committed(paths["root"])
        stamp_managed_storage(paths["root"], Path(archived["history"]) / "runtime.migration-rollback")
        return archived
    if operation == "prepare":
        if not isinstance(backup, dict) or backup.get("integrity_verified") is not True:
            raise RuntimeError("verified migration backup is required")
        return swap.prepare(
            paths["root"],
            migration_plan_sha256=str(migration_plan_sha256 or ""),
            target_loader_version=str(target_loader_version or ""),
            backup=backup,
        )
    if operation == "switch":
        from backup_storage_accounting import stamp_managed_storage
        switched = swap.switch(paths["root"])
        stamp_managed_storage(paths["root"], paths["rollback"])
        # Root records a log baseline after the atomic swap, before readiness.
        log = paths["active"] / "logs/latest.log"
        if log.is_symlink():
            raise RuntimeError("Server Pack readiness log is unsafe")
        baseline = None
        if log.is_file():
            stat_result = log.stat()
            baseline = {"inode": stat_result.st_ino, "size": stat_result.st_size}
        journal_paths = swap._paths(paths["root"])
        checkpoint = swap._read(journal_paths)
        if checkpoint.get("phase") != "swapped":
            raise RuntimeError("Server Pack swap readiness checkpoint is invalid")
        checkpoint["readiness_log_baseline"] = baseline
        checkpoint["readiness_checkpoint_recorded"] = True
        swap._atomic(journal_paths, checkpoint)
        return switched
    if operation == "commit":
        if not isinstance(readiness_evidence, dict) or readiness_evidence.get("passed") is not True:
            raise RuntimeError("Server Pack commit requires successful readiness evidence")
        journal = swap._read(swap._paths(paths["root"]))
        if (journal.get("phase") != "swapped"
                or readiness_evidence.get("migration_plan_sha256") != journal.get("migration_plan_sha256")
                or readiness_evidence.get("target_loader_version") != journal.get("target_loader_version")):
            raise RuntimeError("Server Pack readiness evidence differs from migration checkpoint")
        if journal.get("readiness_checkpoint_recorded") is not True:
            raise RuntimeError("Server Pack readiness checkpoint is missing")
        log = paths["active"] / "logs/latest.log"
        if log.is_symlink() or not log.is_file():
            raise RuntimeError("Server Pack readiness log is unavailable or unsafe")
        baseline = journal.get("readiness_log_baseline")
        current = log.stat()
        offset = (baseline["size"] if isinstance(baseline, dict)
                  and baseline.get("inode") == current.st_ino
                  and type(baseline.get("size")) is int
                  and current.st_size >= baseline["size"] else 0)
        if (isinstance(baseline, dict) and baseline.get("inode") == current.st_ino
                and (type(baseline.get("size")) is not int
                     or current.st_size < baseline["size"])):
            raise RuntimeError("Server Pack readiness log changed unexpectedly")
        with log.open("rb") as stream:
            stream.seek(offset)
            recent = stream.read(8 * 1024 * 1024 + 1)
        if len(recent) > 8 * 1024 * 1024 or b"Done (" not in recent:
            raise RuntimeError("Server Pack has no fresh readiness log confirmation")
        count = readiness_evidence.get("serverpack_mod_count")
        if type(count) is not int or count <= 0:
            raise RuntimeError("Server Pack readiness mod count is invalid")
        mods = paths["active"] / "mods"
        if not mods.is_dir() or mods.is_symlink() or len(list(mods.glob("*.jar"))) != count:
            raise RuntimeError("Server Pack readiness mods differ from active runtime")
        return swap.commit(paths["root"], readiness_passed=True)
    if not paths["journal"].is_file():
        return {"status": "no_swap"}
    result = swap.recover(paths["root"])
    # Record only a fixed candidate identity after proven restoration; the
    # expensive verification and deletion happen after later reconciliation.
    if config.get("agent_id") and result.get("status") in {"recovered", "already_recovered"}:
        try:
            from minecraft_serverpack_recovered_cleanup import record_recovered_candidate
            digest = record_recovered_candidate(
                paths["root"], instance_id=spec["instance_id"], agent_id=config["agent_id"],
            )
            if digest:
                result["cleanup_journal_sha256"] = digest
        except (OSError, RuntimeError, ValueError) as exc:
            result["cleanup_pending_reason"] = type(exc).__name__
    return result


def _seed_source(spec: dict[str, Any], working_root: Path, value: Any, label: str) -> Path:
    raw = Path(str(value))
    path = (working_root / raw).resolve() if not raw.is_absolute() else raw.resolve()
    allowed_roots = [working_root.resolve()]
    profile_context = spec.get("profile_context") if isinstance(spec.get("profile_context"), dict) else {}
    content_value = str(profile_context.get("content_root") or "").strip()
    if content_value:
        content_root = _within((STATE_DIR / "game-data").resolve(), content_value, "content root")
        allowed_roots.append(content_root)
    for root in allowed_roots:
        try:
            path.relative_to(root)
            return path
        except ValueError:
            continue
    raise RuntimeError(f"{label} escapes its allowed root")


def _reject_symlinks(root: Path, *, label: str = "storage migration") -> None:
    if root.is_symlink():
        raise RuntimeError(f"{label} source root cannot be a symlink")
    for path in root.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"{label} refuses symlink: {path.relative_to(root)}")


def _chown_private_tree(root: Path, account: pwd.struct_passwd) -> None:
    for current in [root, *root.rglob("*")]:
        os.chown(current, account.pw_uid, account.pw_gid)
        if current.is_dir():
            os.chmod(current, 0o700)
        elif current.is_file():
            source_mode = current.stat().st_mode
            os.chmod(current, 0o700 if source_mode & 0o111 else 0o600)



def _repair_private_seed_modes(source: Path, target: Path, account: pwd.struct_passwd) -> None:
    for current in [target, *target.rglob("*")]:
        os.chown(current, account.pw_uid, account.pw_gid)
        if current.is_dir():
            os.chmod(current, 0o700)
            continue
        if not current.is_file():
            raise RuntimeError(f"seed target contains unsupported entry: {current}")
        source_peer = source / current.relative_to(target)
        executable = source_peer.is_file() and bool(source_peer.stat().st_mode & 0o111)
        os.chmod(current, 0o700 if executable else 0o600)

def _same_regular_file(source: Path, target: Path) -> bool:
    if not source.is_file() or not target.is_file():
        return False
    if source.stat().st_size != target.stat().st_size:
        return False
    with source.open("rb") as left, target.open("rb") as right:
        while True:
            a = left.read(1024 * 1024)
            b = right.read(1024 * 1024)
            if a != b:
                return False
            if not a:
                return True


def _overlay_seed_directory(source: Path, target: Path, account: pwd.struct_passwd, *, preserve_committed_launcher: bool = False) -> None:
    _reject_symlinks(source, label="directory seed")
    _reject_symlinks(target, label="directory seed target")
    for current in source.rglob("*"):
        relative = current.relative_to(source)
        # An already-committed NeoForge Server Pack owns its launch arguments.
        # Re-seeding the original installer must not revert the upgraded loader.
        if preserve_committed_launcher and relative.as_posix() in {
            "capivara-launch.args", "run.sh", "run.bat",
        }:
            continue
        destination = target / relative
        if current.is_dir():
            if destination.exists() and (not destination.is_dir() or destination.is_symlink()):
                raise RuntimeError(f"seed overlay target type mismatch: {destination}")
            destination.mkdir(parents=True, exist_ok=True)
            os.chown(destination, account.pw_uid, account.pw_gid)
            os.chmod(destination, 0o700)
            continue
        if not current.is_file():
            raise RuntimeError(f"seed overlay source contains unsupported entry: {current}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if not destination.is_file() or destination.is_symlink():
                raise RuntimeError(f"seed overlay target type mismatch: {destination}")
            if _same_regular_file(current, destination):
                executable = bool(current.stat().st_mode & 0o111)
                os.chown(destination, account.pw_uid, account.pw_gid)
                os.chmod(destination, 0o700 if executable else 0o600)
                continue
        temp = destination.with_name(f".{destination.name}.{os.getpid()}.seed-overlay.tmp")
        try:
            shutil.copy2(current, temp)
            executable = bool(current.stat().st_mode & 0o111)
            os.chown(temp, account.pw_uid, account.pw_gid)
            os.chmod(temp, 0o700 if executable else 0o600)
            os.replace(temp, destination)
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass


def _prepare_seed_parent(parent: Path, account: pwd.struct_passwd) -> None:
    """Secure new seed parents without changing an existing instance boundary."""
    missing: list[Path] = []
    current = parent
    while not current.exists():
        missing.append(current)
        current = current.parent
    if current.is_symlink() or not current.is_dir():
        raise RuntimeError("seed parent is not a safe directory")
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        os.chown(directory, account.pw_uid, account.pw_gid)
        os.chmod(directory, 0o700)


def _has_committed_minecraft_migration(target: Path) -> bool:
    control = target.parent / ".dsm"
    journal = control / "minecraft-serverpack-migration.json"
    if journal.is_symlink() or (journal.exists() and not journal.is_file()):
        raise RuntimeError("unsafe Minecraft migration journal during seed overlay")
    if journal.is_file():
        try:
            data = json.loads(journal.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("unreadable Minecraft migration journal during seed overlay") from exc
        if not isinstance(data, dict):
            raise RuntimeError("invalid Minecraft migration journal during seed overlay")
        if data.get("phase") == "committed":
            return True

    # Finalization moves the committed journal into migration-history. A
    # subsequent installer overlay must not revert the upgraded launcher.
    checkpoint = control / "minecraft-serverpack-archive-checkpoint.json"
    if checkpoint.is_symlink() or (checkpoint.exists() and not checkpoint.is_file()):
        raise RuntimeError("unsafe Minecraft archival checkpoint during seed overlay")
    if not checkpoint.exists():
        return False
    try:
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        digest = saved.get("sha256") if isinstance(saved, dict) and saved.get("schema_version") == 1 else None
        if (not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)):
            raise ValueError("invalid checkpoint digest")
        history = control / "migration-history"
        archived = history / digest[:24] / "minecraft-serverpack-migration.json"
        if (history.is_symlink() or archived.is_symlink() or not archived.is_file()):
            raise ValueError("archived journal is missing or unsafe")
        payload = archived.read_bytes()
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError("archived journal checksum mismatch")
        data = json.loads(payload)
        if not isinstance(data, dict) or data.get("phase") != "committed":
            raise ValueError("archived journal does not prove commit")
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError("unverified Minecraft archival evidence during seed overlay") from exc
    return True


def _seed_directory(source: Path, target: Path, account: pwd.struct_passwd, *, optional: bool = False, overlay: bool = False) -> None:
    if not source.is_dir():
        if optional:
            return
        raise RuntimeError(f"seed directory source is unavailable: {source}")
    _reject_symlinks(source, label="directory seed")
    if target.exists():
        if not target.is_dir() or target.is_symlink():
            raise RuntimeError(f"seed directory target is not a private directory: {target}")
        if any(target.iterdir()):
            if overlay:
                _overlay_seed_directory(source, target, account, preserve_committed_launcher=_has_committed_minecraft_migration(target))
            else:
                _reject_symlinks(target, label="directory seed target")
            _repair_private_seed_modes(source, target, account)
            return
        target.rmdir()
    _prepare_seed_parent(target.parent, account)
    staging = target.with_name(f".{target.name}.{os.getpid()}.seed.tmp")
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    try:
        shutil.copytree(source, staging, copy_function=shutil.copy2, symlinks=False)
        _reject_symlinks(staging, label="directory seed")
        _chown_private_tree(staging, account)
        try:
            os.replace(staging, target)
        except OSError:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(staging, ignore_errors=True)
                if overlay:
                    _overlay_seed_directory(source, target, account)
                    _repair_private_seed_modes(source, target, account)
                return
            raise
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise


def _prepare_dayz_content_directories(
    spec: dict[str, Any], state_root: Path,
    runtime_account: pwd.struct_passwd,
    agent_account: pwd.struct_passwd, agent_group: grp.struct_group,
) -> None:
    """Provision Agent-owned DayZ content entry points without following symlinks.

    Only the exact content and workshop directory entries are repaired; managed
    payloads, private control state, and other instances remain untouched.
    """
    if str(spec.get("game_id") or "").strip().lower() != "dayz":
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    def ensure_child(parent_fd: int, child: str, name: Path) -> int:
        if name.is_symlink():
            raise RuntimeError(f"DayZ managed content directory cannot be a symlink: {name}")
        try:
            os.mkdir(child, mode=0o750, dir_fd=parent_fd)
        except FileExistsError:
            pass
        try:
            fd = os.open(child, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise RuntimeError(f"DayZ managed content is not a safe directory: {name}") from exc
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISDIR(metadata.st_mode):
                raise RuntimeError(f"DayZ managed content path is not a directory: {name}")
            if metadata.st_uid not in {runtime_account.pw_uid, agent_account.pw_uid}:
                raise RuntimeError(f"DayZ managed content directory has a foreign owner: {name}")
            if metadata.st_gid not in {runtime_account.pw_gid, agent_group.gr_gid}:
                raise RuntimeError(f"DayZ managed content directory has a foreign group: {name}")
            os.fchown(fd, agent_account.pw_uid, agent_group.gr_gid)
            os.fchmod(fd, 0o750)
            return fd
        except Exception:
            os.close(fd)
            raise

    root_fd = os.open(state_root, flags)
    try:
        content = state_root / "content"
        content_fd = ensure_child(root_fd, "content", content)
        try:
            workshop_fd = ensure_child(content_fd, "workshop", content / "workshop")
            os.close(workshop_fd)
        finally:
            os.close(content_fd)
    finally:
        os.close(root_fd)


def _bind_mount_id(fd: int) -> int:
    """Read the mount identity, including same-device bind mounts."""
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split(":", 1)[1].strip())
    raise RuntimeError("DayZ bind target mount identity unavailable")


def _prepare_dayz_bind_target(
    working_root: Path, state_root: Path, binding: dict[str, Any],
    agent_account: pwd.struct_passwd, agent_group: grp.struct_group,
) -> None:
    """Create/repair only canonical empty shared DayZ mount placeholders.

    Existing provider files, private bind sources and mounted directories
    must never be chowned by this operation.
    """
    raw_source = Path(str(binding["source"]))
    raw_target = Path(str(binding["target"]))
    if (not raw_source.is_absolute() or not raw_target.is_absolute()
            or raw_source.resolve() != raw_source
            or raw_target.resolve() != raw_target
            or working_root.resolve() != working_root
            or state_root.resolve() != state_root):
        raise RuntimeError("unsafe DayZ bind path")
    try:
        parts = raw_target.relative_to(working_root).parts
        source_parts = raw_source.relative_to(state_root).parts
    except ValueError as exc:
        raise RuntimeError("DayZ bind path escapes its allowed root") from exc
    mission = (len(parts) == 2 and parts[0] == "mpmissions"
               and parts[1] not in {".", ".."}
               and all(c.isascii() and (c.isalnum() or c in "._-") for c in parts[1])
               and source_parts == parts)
    keyring = parts == ("keys",) and source_parts == (".dsm", "dayz-keys")
    if not (mission or keyring):
        raise RuntimeError("unapproved DayZ bind target")
    uid, gid = agent_account.pw_uid, agent_group.gr_gid
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fds = []
    try:
        parent = os.open(working_root, flags)
        fds.append(parent)
        root_stat = os.fstat(parent)
        root_mount = _bind_mount_id(parent)
        if (root_stat.st_uid != uid
                or root_stat.st_gid not in {agent_account.pw_gid, gid}):
            raise PermissionError("DayZ shared installation is not Agent-owned")
        for index, name in enumerate(parts):
            final = index == len(parts) - 1
            created = False
            try:
                child = os.open(name, flags, dir_fd=parent)
            except FileNotFoundError:
                # No recursive chown: every newly created directory is
                # opened by descriptor and provisioned individually.
                os.mkdir(name, 0o755, dir_fd=parent)
                created = True
                child = os.open(name, flags, dir_fd=parent)
            fds.append(child)
            info = os.fstat(child)
            if info.st_dev != root_stat.st_dev or _bind_mount_id(child) != root_mount:
                raise RuntimeError("DayZ bind target crosses a mount boundary")

            def require_pinned():
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    raise RuntimeError("DayZ bind target changed during preparation")

            require_pinned()
            if created:
                if not stat.S_ISDIR(info.st_mode) or os.listdir(child):
                    raise RuntimeError("new DayZ bind target is not an empty directory")
                os.fchown(child, uid, gid)
                os.fchmod(child, 0o755)
                require_pinned()
            elif final and info.st_uid == 0 and info.st_gid == 0 and uid != 0:
                # Repair the exact legacy root-created, empty 0755
                # placeholder. Nonempty provider data is never modified.
                if not os.listdir(child):
                    if stat.S_IMODE(info.st_mode) != 0o755 or os.listxattr(child):
                        raise PermissionError("noncanonical DayZ bind placeholder requires review")
                    os.fchown(child, uid, gid)
                    require_pinned()
            elif not final and info.st_uid != uid:
                raise PermissionError("DayZ bind target parent is not Agent-owned")
            parent = child
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _prepare_private_state(spec: dict[str, Any], account: pwd.struct_passwd, storage_root: Path) -> None:
    raw_root = spec.get("instance_state_root")
    if not raw_root:
        return
    expected = (storage_root / spec["instance_id"]).resolve()
    state_root = Path(str(raw_root)).resolve()
    if state_root != expected:
        raise RuntimeError("instance state root does not match Agent storage pool policy")
    storage_root.mkdir(parents=True, exist_ok=True)
    os.chmod(storage_root, 0o711)
    state_root.mkdir(parents=True, exist_ok=True)
    control_user = str(
        os.environ.get("CAPIVARA_AGENT_RESULT_USER") or "capivara-agent"
    ).strip()
    try:
        agent_account = pwd.getpwnam(control_user)
        agent_group = grp.getgrnam(_AGENT_GROUP)
    except KeyError as exc:
        raise RuntimeError("Agent control identity is unavailable") from exc
    os.chown(state_root, account.pw_uid, agent_group.gr_gid)
    os.chmod(state_root, 0o710)

    control_root = state_root / ".dsm"
    if control_root.exists():
        if not control_root.is_dir() or control_root.is_symlink():
            raise RuntimeError("Agent control state is not a private directory")
        _reject_symlinks(control_root, label="Agent control state")
    else:
        control_root.mkdir()
    # DayZ's public verification keys are bind-mounted into the game process.
    # Keep their directory owned by the Agent and readable by the runtime:
    # a generic private-state chmod(0700)/chown(runtime) breaks both signature
    # verification and the next unprivileged keyring reconciliation.
    dayz_keyring = (
        control_root / "dayz-keys"
        if str(spec.get("game_id") or "").strip().lower() == "dayz"
        else None
    )
    for current in [control_root, *control_root.rglob("*")]:
        os.chown(current, agent_account.pw_uid, agent_group.gr_gid)
        if dayz_keyring is not None and current == dayz_keyring:
            if not current.is_dir():
                raise RuntimeError("DayZ keyring must be a directory")
            os.chmod(current, 0o755)
        elif (dayz_keyring is not None and current.parent == dayz_keyring
              and current.is_file() and current.suffix.casefold() == ".bikey"):
            os.chmod(current, 0o644)
        else:
            os.chmod(current, 0o700 if current.is_dir() else 0o600)

    _prepare_dayz_content_directories(spec, state_root, account, agent_account, agent_group)

    working_root = Path(str(spec["working_directory"])).resolve()
    for item in spec.get("writable_directories", []):
        path = _within(state_root, str(item), "writable directory")
        path.mkdir(parents=True, exist_ok=True)
        os.chown(path, account.pw_uid, account.pw_gid)
        os.chmod(path, 0o700)
    for item in spec.get("seed_files", []):
        source = _seed_source(spec, working_root, item["source"], "seed source")
        target = _within(state_root, str(item["target"]), "seed target")
        if not source.is_file():
            raise RuntimeError(f"seed source is unavailable: {source}")
        _prepare_seed_parent(target.parent, account)
        if not target.exists():
            shutil.copy2(source, target)
        executable = bool(source.stat().st_mode & 0o111)
        os.chown(target, account.pw_uid, account.pw_gid)
        os.chmod(target, 0o700 if executable else 0o600)
    for item in spec.get("seed_directories", []):
        source = _seed_source(spec, working_root, item["source"], "seed directory source")
        target = _within(state_root, str(item["target"]), "seed directory target")
        _seed_directory(
            source,
            target,
            account,
            optional=bool(item.get("optional", False)),
            overlay=bool(item.get("overlay", False)),
        )
    # Match the existing shared DayZ ACL boundary. Never extend privileged
    # target ownership reconciliation to user-managed installations.
    trusted_dayz = (STATE_DIR / "game-data" / "dayz").resolve()
    managed_dayz = (
        str(spec.get("game_id") or "").strip().lower() == "dayz"
        and working_root.parent == trusted_dayz
    )
    for item in spec.get("bind_paths", []):
        source = _within(state_root, str(item["source"]), "bind source")
        target = _within(working_root, str(item["target"]), "bind target")
        if managed_dayz:
            if Path(str(spec["working_directory"])) != working_root:
                raise RuntimeError("unsafe DayZ managed installation path")
            _prepare_dayz_bind_target(working_root, state_root, item, agent_account, agent_group)
        source.mkdir(parents=True, exist_ok=True)
        if dayz_keyring is not None and source == dayz_keyring:
            # Do not transfer ownership to the game's user or replace the
            # directory inode: the Agent updates keys in place while systemd
            # continues to mount the same directory into the running DayZ.
            os.chown(source, agent_account.pw_uid, agent_group.gr_gid)
            os.chmod(source, 0o755)
        else:
            os.chown(source, account.pw_uid, account.pw_gid)
            os.chmod(source, 0o700)
        if not managed_dayz:
            target.mkdir(parents=True, exist_ok=True)


def _sync_private_minecraft_content(spec: dict[str, Any], config: dict[str, Any]) -> list[str]:
    """Activate Java content as the confined root helper, not as the Controller worker.

    The instance runtime remains mode 0700 for capivara-instance; granting the
    Controller account access to world files would break that isolation.
    """
    if str(spec.get("game_id") or "").lower() != "minecraft" or not str(
        spec.get("environment_id") or ""
    ).lower().startswith("minecraft.java."):
        raise RuntimeError("private content synchronization is Minecraft Java only")
    expected = _instance_storage_root(config, spec.get("storage_pool_id")) / spec["instance_id"]
    state_raw = Path(str(spec.get("instance_state_root") or ""))
    work_raw = Path(str(spec.get("working_directory") or ""))
    if (not state_raw.is_absolute() or state_raw.is_symlink()
            or state_raw.resolve() != expected.resolve()):
        raise RuntimeError("Minecraft state root does not match Agent storage policy")
    if (not work_raw.is_absolute() or work_raw.is_symlink()
            or work_raw.resolve() != (expected / "runtime").resolve()
            or not work_raw.is_dir()):
        raise RuntimeError("Minecraft runtime is outside its private instance root")
    group = grp.getgrnam(_AGENT_GROUP)
    runtime_user = _validate_runtime_user(str(spec.get("user") or _DEFAULT_RUNTIME_USER))
    boundary = state_raw.stat()
    if (boundary.st_uid != runtime_user.pw_uid or boundary.st_gid != group.gr_gid
            or stat.S_IMODE(boundary.st_mode) != 0o710):
        raise RuntimeError("Minecraft instance boundary lacks isolated control access")
    control_user = pwd.getpwnam(
        str(os.environ.get("CAPIVARA_AGENT_RESULT_USER") or "capivara-agent").strip()
    )
    control = state_raw / ".dsm"
    if control.is_symlink() or not control.is_dir():
        raise RuntimeError("Minecraft private control directory is unavailable")
    control_stat = control.stat()
    if (control_stat.st_uid != control_user.pw_uid
            or stat.S_IMODE(control_stat.st_mode) != 0o700):
        raise RuntimeError("Minecraft control directory must be private to the Agent")
    # Keep the previously committed Server Pack immutable until its journal
    # has been durably finalized/archived. This check runs before content writes.
    refuse_content_sync_during_serverpack_transaction(state_raw)
    files = materialize_content_activation(spec)
    for filename in ("content-activation-files.json", "content-activation-overrides.json"):
        manifest = control / filename
        if manifest.is_symlink():
            raise RuntimeError("Minecraft activation manifest cannot be a symlink")
        if manifest.exists():
            if not manifest.is_file():
                raise RuntimeError("Minecraft activation manifest must be a regular file")
            os.chown(manifest, control_user.pw_uid, group.gr_gid)
            os.chmod(manifest, 0o600)
    return files


def _normalize_dayz_dlc_ownership(spec: dict[str, Any]) -> int:
    """Repair DLC ownership during privileged apply for new and existing DayZ.

    Only the registered managed game-data DayZ installation is allowed.
    Preserve file modes and instance/mod private state.
    """
    if str(spec.get("game_id") or "").lower() != "dayz":
        return 0
    from dayz_dlc_ownership import (
        discover_dayz_dlc_paths, verified_dayz_dlc_paths_from_steam_home,
    )
    working = Path(str(spec.get("working_directory") or ""))
    trusted = (STATE_DIR / "game-data" / "dayz").resolve()
    if not working.is_absolute() or working.is_symlink():
        raise RuntimeError("DayZ DLC ownership requires a real installation root")
    resolved = working.resolve(strict=True)
    try:
        relative = resolved.relative_to(trusted)
    except ValueError:
        # User-managed instances outside managed game-data are out of scope.
        return 0
    if len(relative.parts) != 1 or not resolved.is_dir():
        raise RuntimeError("DayZ installation path is not an expected managed root")
    account = _validate_runtime_user(str(spec.get("user") or _DEFAULT_RUNTIME_USER))
    group = grp.getgrnam(_AGENT_GROUP)
    control_user = pwd.getpwnam(
        str(os.environ.get("CAPIVARA_AGENT_RESULT_USER") or "capivara-agent")
    )
    try:
        candidates = verified_dayz_dlc_paths_from_steam_home(
            resolved, Path(control_user.pw_dir), STATE_DIR,
        )
        if not candidates and discover_dayz_dlc_paths(resolved):
            # Never report a successful repair when DLCs are installed but
            # no trusted SteamCMD depot manifests can authorize their files.
            raise RuntimeError(
                "DayZ DLC files found without verified Steam depot manifests; "
                "check Agent Steam/depotcache and .local/share/Steam/depotcache"
            )
    except (OSError, ValueError) as exc:
        raise RuntimeError("unsafe or inconsistent DayZ Steam depot provenance") from exc
    updated = 0
    for path in candidates:
        st = path.lstat()
        if st.st_uid != account.pw_uid or st.st_gid != group.gr_gid:
            os.chown(path, account.pw_uid, group.gr_gid, follow_symlinks=False)
            updated += 1
    # SteamCMD runs under the Agent's control account, not the DayZ runtime
    # user. Preserve its write access for the *next* app_update after chown.
    # rwX grants directory traversal and write, without marking PBOs executable.
    for offset in range(0, len(candidates), 100):
        batch = candidates[offset:offset + 100]
        completed = subprocess.run(
            ["setfacl", "-m", f"u:{control_user.pw_name}:rwX",
             *(str(path) for path in batch)],
            capture_output=True, text=True, check=False, timeout=30,
        )
        if completed.returncode:
            raise RuntimeError("cannot preserve DayZ SteamCMD update access")
    return updated


def _ensure_dayz_runtime_root_acl(spec: dict[str, Any]) -> bool:
    """Allow DayZ's writable-root probe on verified Agent-managed content.

    The DayZ binary checks W_OK in the installation directory before it loads
    scripts/1_Core. Grant runtime access to the root only, not recursively to
    PBOs or game files; keep SteamCMD ownership under the Agent.
    """
    if str(spec.get("game_id") or "").lower() != "dayz":
        return False
    user = str(spec.get("user") or _DEFAULT_RUNTIME_USER)
    if user != _DEFAULT_RUNTIME_USER:
        return False  # Never grant spec-supplied identities shared-content write access.

    working = Path(str(spec.get("working_directory") or ""))
    if not working.is_absolute() or working.is_symlink():
        raise RuntimeError("DayZ managed installation must be an absolute non-symlink directory")
    trusted = (STATE_DIR / "game-data" / "dayz").resolve()
    resolved = working.resolve(strict=True)
    try:
        relative = resolved.relative_to(trusted)
    except ValueError:
        return False  # User-managed DayZ installations are not modified.
    if len(relative.parts) != 1 or not resolved.is_dir():
        raise RuntimeError("DayZ managed installation is not an expected game-data root")

    # The standalone Agent runs SteamCMD as capivara-agent, while the trusted
    # Hybrid materializer unit sets CAPIVARA_AGENT_RESULT_USER to the DSM
    # service account (e.g. capivara). Verify the actual SteamCMD identity
    # instead of rejecting valid Hybrid-owned game-data.
    agent_name = str(os.environ.get("CAPIVARA_AGENT_RESULT_USER") or "capivara-agent").strip()
    agent = pwd.getpwnam(agent_name)
    group = grp.getgrnam(_AGENT_GROUP)
    metadata = resolved.stat()
    # The Agent's primary group and the dedicated runtime-sharing group are
    # both legitimate; other groups are still rejected.
    if metadata.st_uid != agent.pw_uid or metadata.st_gid not in {agent.pw_gid, group.gr_gid}:
        raise RuntimeError("DayZ game-data root is not owned by the SteamCMD Agent")
    _validate_runtime_user(user)
    try:
        result = subprocess.run(
            ["setfacl", "-m", f"u:{user}:rwx", str(resolved)],
            capture_output=True, text=True, check=False, timeout=30,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("ACL tools unavailable: install the acl package on the Agent") from exc
    if result.returncode:
        raise RuntimeError(f"cannot grant DayZ runtime root ACL: {result.stderr.strip()[:300]}")
    return True


def _ensure_runtime_identity(spec: dict[str, Any], config: dict[str, Any]) -> None:
    user = str(spec.get("user") or _DEFAULT_RUNTIME_USER)
    account = _validate_runtime_user(user)
    _prepare_runtime_access(str(spec["working_directory"]), user)
    _validate_runtime_access(str(spec["working_directory"]), user)
    _prepare_private_state(spec, account, _instance_storage_root(config, spec.get("storage_pool_id")))


def _remove_instance_private_state(spec: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Remove only instance-owned storage while preserving shared game-data caches."""
    instance_id = _token(spec["instance_id"])
    storage_root = _instance_storage_root(config, spec.get("storage_pool_id"))
    expected = (storage_root / instance_id).resolve(strict=False)
    configured = Path(str(spec.get("instance_state_root") or expected)).resolve(strict=False)
    if configured != expected:
        raise RuntimeError("instance state root does not match Agent storage pool policy")

    removed: list[str] = []
    directory_targets = (
        (expected, storage_root.resolve(strict=False), "instance private state"),
        (
            (STATE_DIR / "managed-content" / instance_id).resolve(strict=False),
            (STATE_DIR / "managed-content").resolve(strict=False),
            "instance managed content state",
        ),
    )
    for target, allowed_root, label in directory_targets:
        try:
            target.relative_to(allowed_root)
        except ValueError as exc:
            raise RuntimeError(f"{label} escapes its allowed root") from exc
        if not target.exists():
            continue
        if target.is_symlink() or not target.is_dir():
            raise RuntimeError(f"{label} is not a safe directory")
        _reject_symlinks(target, label=label)
        shutil.rmtree(target)
        removed.append(str(target))

    file_targets = (
        (
            (STATE_DIR / "content-activation" / f"{instance_id}.json").resolve(strict=False),
            (STATE_DIR / "content-activation").resolve(strict=False),
            "instance content activation snapshot",
        ),
    )
    for target, allowed_root, label in file_targets:
        try:
            target.relative_to(allowed_root)
        except ValueError as exc:
            raise RuntimeError(f"{label} escapes its allowed root") from exc
        if not target.exists():
            continue
        if target.is_symlink() or not target.is_file():
            raise RuntimeError(f"{label} is not a safe file")
        target.unlink()
        removed.append(str(target))
    return {
        "changed": bool(removed),
        "removed_paths": removed,
        "shared_game_data_preserved": True,
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sync_working_file_copies(spec: dict[str, Any]) -> list[dict[str, Any]]:
    working_root = Path(str(spec["working_directory"])).resolve()
    results: list[dict[str, Any]] = []
    for item in spec.get("working_file_copies", []):
        raw_source = Path(str(item["source"]))
        raw_target = Path(str(item["target"]))
        if raw_source.is_symlink():
            raise RuntimeError(f"working file copy source cannot be a symlink: {raw_source}")
        if raw_target.is_symlink():
            raise RuntimeError(f"working file copy target cannot be a symlink: {raw_target}")
        source = _within(working_root, str(raw_source), "working file copy source")
        target = _within(working_root, str(raw_target), "working file copy target")
        if source == target:
            raise RuntimeError("working file copy source and target must differ")
        if not source.is_file():
            raise RuntimeError(f"working file copy source is unavailable: {source}")
        if target.exists() and not target.is_file():
            raise RuntimeError(f"working file copy target is not a regular file: {target}")
        changed = (
            not target.exists()
            or source.stat().st_size != target.stat().st_size
            or _sha256(source) != _sha256(target)
        )
        if changed:
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_name(f".{target.name}.{os.getpid()}.copy.tmp")
            try:
                shutil.copy2(source, temp)
                source_stat = source.stat()
                os.chown(temp, source_stat.st_uid, source_stat.st_gid)
                os.replace(temp, target)
            except Exception:
                try:
                    temp.unlink()
                except FileNotFoundError:
                    pass
                raise
        results.append({"source": str(source), "target": str(target), "changed": changed})
    return results


def _dayz_projection_inactive(spec: dict[str, Any]) -> bool:
    """No projection mutation while a game or a pending start owns the unit."""
    from adapters.systemd import unit_for_instance

    completed = subprocess.run(
        ["systemctl", "show", unit_for_instance(spec), "--property=LoadState",
         "--property=ActiveState", "--property=MainPID", "--property=Job", "--no-pager"],
        capture_output=True, text=True, timeout=15, check=False,
    )
    props = dict(line.split("=", 1) for line in completed.stdout.splitlines() if "=" in line)
    return (completed.returncode == 0
            and props.get("LoadState") in {"loaded", "not-found"}
            and props.get("ActiveState") in {"inactive", "failed"}
            and props.get("MainPID") == "0"
            and props.get("Job", "0") in {"0", ""})


def _reconcile_dayz_mod_projection(spec: dict[str, Any], config: dict[str, Any], *, remove=False):
    from dayz_mod_projection import is_dayz, prepare_mod_projection, sync_working_aliases, workshop_aliases

    if not is_dayz(spec):
        return []
    aliases = workshop_aliases(spec)
    pool = _instance_storage_root(config, spec.get("storage_pool_id"))
    if Path(str(spec.get("instance_state_root") or "")) != pool / spec["instance_id"]:
        if aliases:
            raise RuntimeError("DayZ Workshop projection requires canonical instance storage")
        return []
    from dayz_mod_projection import projection_root
    projection = projection_root(spec)
    prefix = f"@dsm-{spec['instance_id']}-"
    working = Path(spec["working_directory"])
    legacy_aliases = any(
        item.name.startswith(prefix) and item.name[len(prefix):].isdigit()
        for item in working.iterdir()
    ) if working.is_dir() else False
    if not (aliases or projection.exists() or projection.is_symlink() or legacy_aliases):
        return []
    if not _dayz_projection_inactive(spec):
        raise RuntimeError("DayZ projection changes require an inactive instance")
    if aliases and not remove:
        if spec.get("user") != _DEFAULT_RUNTIME_USER:
            raise RuntimeError("DayZ Workshop projection requires the dedicated runtime identity")
        agent = pwd.getpwnam(os.environ.get("CAPIVARA_AGENT_RESULT_USER") or "capivara-agent")
        prepare_mod_projection(spec, pool, agent.pw_uid)
    return sync_working_aliases(spec, remove=remove)


def _cleanup_dayz_mod_projection(spec: dict[str, Any], config: dict[str, Any], *, remove=False):
    from dayz_mod_projection import is_dayz, projection_root, prune_projection
    from adapters.systemd import unit_for_instance

    if not is_dayz(spec):
        return
    pool = _instance_storage_root(config, spec.get("storage_pool_id"))
    if Path(str(spec.get("instance_state_root") or "")) != pool / spec["instance_id"]:
        return
    root = projection_root(spec)
    if not root.exists() and not root.is_symlink():
        return
    if not remove:
        # Old source generations may still be mounted by a running game.
        result = subprocess.run(
            ["systemctl", "show", unit_for_instance(spec), "--property=ActiveState", "--value"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        if result.returncode or result.stdout.strip() not in {"inactive", "failed"}:
            return
    agent = pwd.getpwnam(os.environ.get("CAPIVARA_AGENT_RESULT_USER") or "capivara-agent")
    prune_projection(spec, pool, agent.pw_uid, remove=remove)


def _verify_tree(source: Path, target: Path) -> tuple[int, int]:
    _reject_symlinks(source)
    _reject_symlinks(target)
    source_files = {p.relative_to(source): p for p in source.rglob("*") if p.is_file()}
    target_files = {p.relative_to(target): p for p in target.rglob("*") if p.is_file()}
    if source_files.keys() != target_files.keys():
        raise RuntimeError("storage migration verification failed: file set differs")
    total = 0
    for relative, src in source_files.items():
        dst = target_files[relative]
        if src.stat().st_size != dst.stat().st_size or _sha256(src) != _sha256(dst):
            raise RuntimeError(f"storage migration verification failed: {relative}")
        total += src.stat().st_size
    return len(source_files), total


def _migrate_storage_copy(
    config: dict[str, Any],
    spec: dict[str, Any],
    *,
    target_storage_pool_id: Any = None,
    migration_id: Any = None,
    target_root_value: Any = None,
) -> dict[str, Any]:
    source_pool_id = str(spec.get("storage_pool_id") or "").strip() or None
    source_root = _instance_storage_root(config, source_pool_id)
    if target_storage_pool_id is not None:
        target_pool_id = _token(target_storage_pool_id, "target_storage_pool_id", 64)
        target_root = _instance_storage_root(config, target_pool_id)
        migration_token = _token(migration_id, "migration_id")
    else:
        target_pool_id = None
        target_root = _storage_root(target_root_value, "target storage root")
        migration_token = "root-migration"

    if source_root == target_root:
        return {
            "changed": False,
            "source_storage_pool_id": source_pool_id,
            "target_storage_pool_id": target_pool_id,
            "source": str(source_root),
            "target": str(target_root),
            "verified_files": 0,
            "verified_bytes": 0,
            "source_preserved": True,
        }

    instance_id = spec["instance_id"]
    source = (source_root / instance_id).resolve(strict=False)
    expected = Path(str(spec.get("instance_state_root") or source)).resolve(strict=False)
    if source != expected:
        raise RuntimeError("instance source state root does not match current Agent storage pool")
    final = (target_root / instance_id).resolve(strict=False)
    final.relative_to(target_root)
    staging = (target_root / f".capivara-migrate-{instance_id}-{migration_token}").resolve(strict=False)
    staging.relative_to(target_root)
    if final.exists():
        raise RuntimeError("target instance state already exists")
    if staging.exists():
        shutil.rmtree(staging)
    target_root.mkdir(parents=True, exist_ok=True)
    os.chmod(target_root, 0o711)

    try:
        if source.exists():
            _reject_symlinks(source)
            shutil.copytree(source, staging, copy_function=shutil.copy2, symlinks=False)
            count, total = _verify_tree(source, staging)
        else:
            staging.mkdir(parents=True, exist_ok=False)
            count, total = 0, 0
        account = _validate_runtime_user(str(spec.get("user") or _DEFAULT_RUNTIME_USER))
        os.chown(staging, account.pw_uid, account.pw_gid)
        os.chmod(staging, 0o700)
        os.replace(staging, final)
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise

    return {
        "changed": True,
        "source_storage_pool_id": source_pool_id,
        "target_storage_pool_id": target_pool_id,
        "source": str(source),
        "target": str(final),
        "verified_files": count,
        "verified_bytes": total,
        "source_preserved": True,
        "atomic_commit": True,
    }


def _grant_customer_files_access(spec: dict[str, Any]) -> None:
    files_root_raw = str(spec.get("files_root") or "").strip()
    if not files_root_raw:
        return
    state_raw = Path(str(spec["instance_state_root"]))
    if state_raw.is_symlink():
        raise RuntimeError("instance state root cannot be a symlink")
    state_root = state_raw.resolve()
    files_root = _within(state_root, files_root_raw, "customer files root")
    if not files_root.is_dir() or files_root.is_symlink():
        return
    try:
        agent_group = grp.getgrnam(_AGENT_GROUP)
    except KeyError as exc:
        raise RuntimeError("Agent control group is unavailable") from exc

    # DayZ must never grant the generic recursive policy to an alternative
    # files_root such as .dsm, even if a malformed request supplies one.
    if str(spec.get("game_id") or "").lower() == "dayz" and files_root != state_root:
        raise RuntimeError("DayZ customer files root must match instance state root")

    # DayZ deliberately exposes the private instance root as a *virtual*
    # customer files root. Do not recursively chmod that physical root: doing
    # so reopens .dsm, lets group members rename .dsm, and undoes 0710.
    if str(spec.get("game_id") or "").lower() == "dayz":
        from dayz_customer_files_policy import (
            DAYZ_CUSTOMER_FILE_DIRS, DAYZ_MANAGED_CONTENT_DIRS,
        )
        runtime_user = _validate_runtime_user(
            str(spec.get("user") or _DEFAULT_RUNTIME_USER)
        )
        root_metadata = state_root.stat()
        if (root_metadata.st_uid != runtime_user.pw_uid
                or root_metadata.st_gid != agent_group.gr_gid):
            raise RuntimeError("DayZ customer files root identity mismatch")
        os.chmod(state_root, 0o710)
        for dirname in DAYZ_CUSTOMER_FILE_DIRS:
            child = state_root / dirname
            if child.is_symlink():
                raise RuntimeError("DayZ customer files entry cannot be a symlink")
            if not child.exists():
                continue
            if not child.is_dir():
                raise RuntimeError("DayZ customer files entry must be a directory")
            if dirname in DAYZ_MANAGED_CONTENT_DIRS:
                # Keep ownership/modes established by the UCP materializer.
                continue
            for current in [child, *child.rglob("*")]:
                if current.is_symlink():
                    raise RuntimeError("DayZ customer files tree contains a symlink")
                metadata = current.stat()
                if metadata.st_uid != runtime_user.pw_uid:
                    raise RuntimeError("DayZ customer files entry owner mismatch")
                if metadata.st_gid != agent_group.gr_gid:
                    os.chown(current, -1, agent_group.gr_gid)
                if current.is_dir():
                    desired_mode = 0o770
                elif current.is_file():
                    desired_mode = 0o770 if metadata.st_mode & 0o111 else 0o660
                else:
                    raise RuntimeError("unsupported DayZ customer files entry type")
                if (metadata.st_mode & 0o7777) != desired_mode:
                    os.chmod(current, desired_mode)
        return

    for current in [files_root, *files_root.rglob("*")]:
        if current.is_symlink():
            raise RuntimeError(f"customer files tree contains a symlink: {current}")
        metadata = current.stat()
        if metadata.st_gid != agent_group.gr_gid:
            os.chown(current, -1, agent_group.gr_gid)
        if current.is_dir():
            desired_mode = 0o770
        elif current.is_file():
            desired_mode = 0o770 if metadata.st_mode & 0o111 else 0o660
        else:
            continue
        if (metadata.st_mode & 0o7777) != desired_mode:
            os.chmod(current, desired_mode)

def _prepare_dayz_customer_read_access(spec: dict[str, Any], config: dict[str, Any], relative_path: str) -> dict[str, Any]:
    """Grant Agent read/traverse only to a requested customer-visible DayZ directory.

    The game can create mission subdirectories with 0700 after the last
    materialization. Never open the private root or recursively chmod game
    data; repair only the requested ancestor chain, without changing owners.
    """
    from dayz_customer_files_policy import DAYZ_CUSTOMER_FILE_DIRS, DAYZ_MANAGED_CONTENT_DIRS

    if str(spec.get("game_id") or "").lower() != "dayz":
        raise PermissionError("DayZ customer read access requires a DayZ instance")
    root_raw = Path(str(spec.get("instance_state_root") or ""))
    files_raw = Path(str(spec.get("files_root") or ""))
    if (not root_raw.is_absolute() or root_raw.is_symlink()
            or not files_raw.is_absolute() or files_raw.is_symlink()
            or files_raw != root_raw):
        raise PermissionError("DayZ customer root is not the declared private instance root")
    expected = (_instance_storage_root(config, spec.get("storage_pool_id")) / spec["instance_id"]).resolve()
    if root_raw.resolve() != expected:
        raise PermissionError("DayZ customer root differs from storage pool policy")
    relative = Path(str(relative_path or "").replace("\\", "/"))
    if (relative.is_absolute() or not relative.parts or ".." in relative.parts
            or relative.parts[0] not in DAYZ_CUSTOMER_FILE_DIRS
            or relative.parts[0] in DAYZ_MANAGED_CONTENT_DIRS):
        raise PermissionError("requested directory is outside DayZ customer read policy")
    agent_group = grp.getgrnam(_AGENT_GROUP)
    runtime_account = _validate_runtime_user(str(spec.get("user") or _DEFAULT_RUNTIME_USER))
    agent_account = pwd.getpwnam(
        str(os.environ.get("CAPIVARA_AGENT_RESULT_USER") or "capivara-agent")
    )
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fds: list[int] = []
    changed = 0
    try:
        root_fd = os.open(root_raw, flags)
        fds.append(root_fd)
        root_stat = os.fstat(root_fd)
        if (not stat.S_ISDIR(root_stat.st_mode) or root_stat.st_uid != runtime_account.pw_uid
                or root_stat.st_gid != agent_group.gr_gid):
            raise PermissionError("DayZ private instance root identity mismatch")
        for component in relative.parts:
            # dir_fd + O_NOFOLLOW prevents the game user from swapping a
            # validated mission directory for a symlink before fchmod/fchown.
            try:
                child_fd = os.open(component, flags, dir_fd=fds[-1])
            except OSError as exc:
                raise PermissionError("DayZ customer directory is inaccessible or unsafe") from exc
            fds.append(child_fd)
            metadata = os.fstat(child_fd)
            if (not stat.S_ISDIR(metadata.st_mode)
                    or metadata.st_uid not in {runtime_account.pw_uid, agent_account.pw_uid}
                    or metadata.st_gid not in {runtime_account.pw_gid, agent_account.pw_gid, agent_group.gr_gid}):
                raise PermissionError("DayZ customer directory owner or type mismatch")
            if metadata.st_gid != agent_group.gr_gid:
                os.fchown(child_fd, -1, agent_group.gr_gid)
                changed += 1
            desired_mode = stat.S_IMODE(metadata.st_mode) | 0o050
            if stat.S_IMODE(metadata.st_mode) != desired_mode:
                os.fchmod(child_fd, desired_mode)
                changed += 1
    finally:
        for fd in reversed(fds):
            os.close(fd)
    return {"action": "prepare-dayz-customer-read-access", "changed": bool(changed), "updated": changed}


def _write_dayz_battleye_runtime(path: Path, record: dict[str, Any], owner) -> None:
    """Atomic owner-preserving private state write, without touching game data."""
    temp=path.with_name(f".{path.name}.{os.getpid()}.bepath.tmp")
    try:
        with temp.open("w",encoding="utf-8") as stream:
            json.dump(record,stream,indent=2,sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp,0o600)
        os.chown(temp,owner.st_uid,owner.st_gid)
        os.replace(temp,path)
        fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:
        try:temp.unlink()
        except FileNotFoundError:pass


def _apply_dayz_battleye_private(spec: dict[str, Any], config: dict[str, Any], materializer) -> dict[str, Any]:
    """Narrow privileged action: no DLC, templates, seeds, game-data or restarts."""
    from dayz_bepath_config import _prepare_battleye_spec
    instance_id = spec["instance_id"]
    if str(spec.get("game_id") or "").lower() != "dayz":
        raise RuntimeError("BattlEye private action requires DayZ")
    unit = f"capivara-instance-{_token(instance_id)}.service"
    state = subprocess.run(
        ["systemctl", "show", unit, "--property=LoadState",
         "--property=ActiveState", "--property=MainPID", "--no-pager"],
        capture_output=True, text=True, timeout=15, check=False)
    fields = dict(line.split("=",1) for line in state.stdout.splitlines() if "=" in line)
    if (state.returncode != 0 or fields.get("LoadState") != "loaded"
            or fields.get("ActiveState") != "inactive"
            or fields.get("MainPID") != "0"):
        raise RuntimeError("BattlEye unit apply requires a stopped, loaded DayZ instance")
    # Trust the canonical persisted Agent spec, not a Controller-submitted
    # path, as the baseline for an exact, constrained RuntimeSpec delta.
    old_path = STATE_DIR / "instances" / f"{instance_id}.json"
    if old_path.is_symlink() or not old_path.is_file():
        raise RuntimeError("BattlEye original RuntimeSpec unavailable")
    old_stat=old_path.stat()
    if old_stat.st_nlink!=1 or old_stat.st_mode & 0o077:
        raise RuntimeError("BattlEye existing RuntimeSpec must be private and single-link")
    old_bytes=old_path.read_bytes()
    old = validate_runtime_spec(json.loads(old_bytes),
                                expected_agent_id=str(config["agent_id"]))
    if old["instance_id"] != instance_id or str(old.get("game_id") or "").lower() != "dayz":
        raise RuntimeError("BattlEye original instance identity mismatch")
    if old.get("desired_state") != "stopped" or spec.get("desired_state") != "stopped":
        raise RuntimeError("BattlEye materialization requires stopped desired state")
    expected = _prepare_battleye_spec(old,spec.get("battleye_directory"))
    if expected != spec:
        raise RuntimeError("BattlEye spec differs from authorized private path projection")
    pool = _instance_storage_root(config, spec.get("storage_pool_id"))
    root = Path(str(spec.get("instance_state_root") or ""))
    if (not root.is_absolute() or root.is_symlink() or not root.is_dir()
            or root.resolve() != (pool / instance_id).resolve()):
        raise RuntimeError("BattlEye directory is not the Agent instance private root")
    before = materializer.inspect(old)
    if not before.get("exists") or not before.get("owned") or not before.get("matches"):
        raise RuntimeError("BattlEye managed unit differs from persisted baseline")
    owner = _validate_runtime_user(str(old["user"]))
    target = root
    new_folders=[]
    for part in Path(spec["battleye_directory"]).parts:
        target = target / part
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise RuntimeError("BattlEye private path is unsafe")
        if target.exists():
            if target.stat().st_uid != owner.pw_uid:
                raise RuntimeError("BattlEye private directory owner mismatch")
        else:
            new_folders.append(target)
    for directory in new_folders:
        directory.mkdir(mode=0o700)
        os.chown(directory,owner.pw_uid,owner.pw_gid)
        os.chmod(directory,0o700)
    if expected["arguments"]==old["arguments"]:
        return {"action":"apply-dayz-battleye","changed":False,"idempotent":True}
    changed_unit=False
    try:
        # Recheck the persisted baseline before any unit/state mutation.
        current_stat=old_path.stat()
        if (current_stat.st_ino!=old_stat.st_ino or
                current_stat.st_mtime_ns!=old_stat.st_mtime_ns or
                old_path.read_bytes()!=old_bytes):
            raise RuntimeError("BattlEye RuntimeSpec baseline changed during apply")
        result=materializer.apply(spec)
        changed_unit=bool(result.get("changed"))
        new_record={**spec,"materialized":True}
        _write_dayz_battleye_runtime(old_path,new_record,old_stat)
    except Exception as exc:
        try:
            # Restore the exact previous configuration and unit, even if a
            # fsync failure occurred after os.replace.
            if old_path.exists() and old_path.read_bytes()!=old_bytes:
                _write_dayz_battleye_runtime(old_path,json.loads(old_bytes),old_stat)
            if changed_unit or not materializer.inspect(old).get("matches"):
                materializer.apply(old)
        except Exception as rollback:
            raise RuntimeError("BattlEye unit/state rollback failed; manual recovery required") from rollback
        raise RuntimeError("BattlEye unit/state apply failed; original configuration restored") from exc
    return {"action":"apply-dayz-battleye","changed":changed_unit,
            "idempotent":False,"runtime_spec_persisted":True}


@fence_privileged_helper_run
def run(instance_id: str) -> dict[str, Any]:
    if os.geteuid() != 0:
        raise RuntimeError("privileged materializer helper must run as root")
    require_privileged_mutation_admission()
    instance_id = _token(instance_id)
    request_path = REQUEST_ROOT / f"{instance_id}.request.json"
    result_path = REQUEST_ROOT / f"{instance_id}.result.json"
    request = json.loads(request_path.read_text(encoding="utf-8"))
    if not isinstance(request, dict) or request.get("kind") != "CapivaraPrivilegedMaterializationRequest":
        raise RuntimeError("invalid privileged materialization request")
    if str(request.get("instance_id") or "") != instance_id:
        raise RuntimeError("privileged materialization instance_id mismatch")
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    local_agent_id = str(config.get("agent_id") or "").strip()
    if not local_agent_id:
        raise RuntimeError("local Agent identity is unavailable")
    if str(request.get("agent_id") or "") != local_agent_id:
        raise PermissionError("privileged materialization request belongs to another Agent")
    spec = validate_runtime_spec(request.get("spec"), expected_agent_id=local_agent_id)
    if spec["instance_id"] != instance_id:
        raise RuntimeError("runtime spec instance_id mismatch")
    action = str(request.get("action") or "").strip().lower()
    materializer = resolve_materializer(spec)
    templates: list[Any] = []
    working_file_copies: list[dict[str, Any]] = []
    dayz_mod_aliases: list[str] = []
    removed_dayz_mod_aliases: list[str] = []
    content_files: list[str] = []
    if (action == "minecraft-serverpack-build-candidate"
            or (action == "minecraft-serverpack-swap-phase"
                and request.get("phase") in {"prepare", "switch", "recover"})):
        _serverpack_require_inactive(instance_id)
    if action == "apply":
        if str(spec.get("game_id") or "").lower() == "dayz" and spec.get("content_dayz_mod_aliases"):
            if not _dayz_projection_inactive(spec):
                raise RuntimeError("DayZ projection materialization deferred until instance stops")
        _ensure_runtime_identity(spec, config)
        _ensure_dayz_runtime_root_acl(spec)
        _normalize_dayz_dlc_ownership(spec)
        working_file_copies = _sync_working_file_copies(spec)
        dayz_mod_aliases = _reconcile_dayz_mod_projection(spec, config)
        templates = materialize_templates(spec)
        templates.extend(materialize_network_properties(spec))
        game_id = str(spec.get("game_id") or "").lower()
        environment_id = str(spec.get("environment_id") or "").lower()
        if game_id == "palworld":
            materialize_admin_password(spec)
        elif game_id == "minecraft" and environment_id.startswith("minecraft.java."):
            materialize_minecraft_rcon_password(spec)
        server_settings = materialize_server_settings(spec)
        server_settings.extend(materialize_dynamic_values(spec))
        if str(spec.get("game_id") or "").lower() == "minecraft" and str(
            spec.get("environment_id") or ""
        ).lower().startswith("minecraft.java."):
            content_files = _sync_private_minecraft_content(spec, config)
        operation = materializer.apply(spec)
        _cleanup_dayz_mod_projection(spec, config)
    elif action == "prepare-dayz-customer-read-access":
        operation = _prepare_dayz_customer_read_access(spec, config, str(request.get("relative_path") or ""))
    elif action == "apply-dayz-battleye":
        operation = _apply_dayz_battleye_private(spec, config, materializer)
    elif action == "repair-dayz-dlc-ownership":
        if str(spec.get("game_id") or "").lower() != "dayz":
            raise RuntimeError("DayZ DLC repair requires a DayZ instance")
        if spec.get("content_dayz_mod_aliases") and not _dayz_projection_inactive(spec):
            raise RuntimeError("DayZ projection repair requires an inactive instance")
        root_acl_checked = _ensure_dayz_runtime_root_acl(spec)
        updated = _normalize_dayz_dlc_ownership(spec)
        dayz_mod_aliases = _reconcile_dayz_mod_projection(spec, config)
        unit_changed = False
        if spec.get("content_dayz_mod_aliases"):
            unit_changed = bool(materializer.apply(spec).get("changed"))
        _cleanup_dayz_mod_projection(spec, config)
        operation = {"action": action, "changed": updated > 0 or unit_changed or bool(dayz_mod_aliases),
                     "updated_paths": updated, "runtime_root_acl_checked": root_acl_checked}
    elif action == "sync-minecraft-content":
        installed = materializer.inspect(spec)
        if not installed.get("exists") or not installed.get("owned"):
            raise RuntimeError("Minecraft content synchronization requires an owned runtime")
        content_files = _sync_private_minecraft_content(spec, config)
        operation = {"action": action, "changed": bool(content_files), "content_files": content_files}
    elif action == "remove":
        operation = materializer.remove(spec)
        removed_dayz_mod_aliases = _reconcile_dayz_mod_projection(spec, config, remove=True)
        _cleanup_dayz_mod_projection(spec, config, remove=True)
        private_state_cleanup = _remove_instance_private_state(spec, config)
        operation = {**operation, "private_state_cleanup": private_state_cleanup}
    elif action == "minecraft-serverpack-prepare-inputs":
        operation = _serverpack_prepare_inputs(spec, config, migration_value=request.get("migration"), selection=request.get("selection"))
    elif action == "minecraft-serverpack-build-candidate":
        operation = _serverpack_build_candidate(
            spec, config,
            loader_seed_value=request.get("loader_seed"),
            target_loader_version=request.get("target_loader_version"),
        )
    elif action == "minecraft-serverpack-swap-phase":
        operation = _serverpack_swap_phase(
            spec, config, phase=request.get("phase"),
            migration_plan_sha256=request.get("migration_plan_sha256"),
            target_loader_version=request.get("target_loader_version"),
            backup=request.get("backup"),
            readiness_evidence=request.get("readiness_evidence"),
            provisioning_id=request.get("provisioning_id"),
        )
    elif action == "migrate-storage-copy":
        operation = _migrate_storage_copy(
            config,
            spec,
            target_storage_pool_id=request.get("target_storage_pool_id"),
            migration_id=request.get("migration_id"),
            target_root_value=request.get("target_root"),
        )
    else:
        raise RuntimeError("unsupported privileged materialization action")
    result = {"status": "completed", "action": action, "instance_id": instance_id,
              "agent_id": local_agent_id, "operation": operation, "templates": templates,
              "server_settings": server_settings if action == "apply" else [],
              "working_file_copies": working_file_copies,
              "dayz_mod_aliases": dayz_mod_aliases,
              "removed_dayz_mod_aliases": removed_dayz_mod_aliases,
              "content_files": content_files}
    if action == "apply":
        _grant_customer_files_access(spec)
    _write_result(result_path, result)
    return result


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: materialize_instance.py INSTANCE_ID", file=sys.stderr)
        return 2
    instance_id = sys.argv[1]
    result_path = REQUEST_ROOT / f"{_token(instance_id)}.result.json"
    try:
        result = run(instance_id)
        print(json.dumps(result, sort_keys=True), flush=True)
        return 0
    except Exception as exc:
        try:
            # ACL fallback is itself a privileged mutation. It must hold
            # the same optional witness for its entire lifetime; a failed
            # shared acquisition may never fall back to unfenced repair.
            with shared_privileged_helper_lock():
                if not privileged_mutation_blocked():
                    request_path = REQUEST_ROOT / f"{_token(instance_id)}.request.json"
                    request = json.loads(request_path.read_text(encoding="utf-8"))
                    if str(request.get("action") or "").strip().lower() == "apply":
                        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                        local_agent_id = str(config.get("agent_id") or "").strip()
                        spec = validate_runtime_spec(request.get("spec"), expected_agent_id=local_agent_id)
                        if spec.get("instance_id") == _token(instance_id):
                            _grant_customer_files_access(spec)
        except Exception:
            pass
        _write_result(result_path, {"status": "failed", "instance_id": instance_id, "error": str(exc)[:2000]})
        print(f"privileged materialization failed: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
