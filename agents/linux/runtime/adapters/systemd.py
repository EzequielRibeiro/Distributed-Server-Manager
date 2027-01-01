#!/usr/bin/env python3
"""Systemd-backed instance lifecycle adapter with strict unit derivation."""

from __future__ import annotations

import re
import json
from pathlib import Path
import subprocess
import time
from typing import Any, Callable

from .base import AdapterError, InstanceRuntimeAdapter
from game_uptime_finalization_flock import tracked_agent_operation
from native_maintenance import NativeMaintenanceError, broadcast as native_broadcast, save as native_save

_INSTANCE_ID = re.compile(r"^[A-Za-z0-9._-]{1,191}$")
Runner = Callable[[list[str], int], tuple[int, str, str]]

# Capivara currently materializes instance units with TimeoutStopSec=60.
# Client-side timeout must exceed that bound, so a stop has time to complete
# before checking whether systemd timed out or signalled the process.
_SYSTEMD_STOP_COMMAND_TIMEOUT_SECONDS = 75
_SYSTEMD_START_SETTLE_SECONDS = 2.0
_SYSTEMD_START_SETTLE_POLL_SECONDS = 0.25


def _default_runner(command: list[str], timeout: int) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return completed.returncode, completed.stdout.strip(), completed.stderr.strip()


def unit_for_instance(instance: dict[str, Any]) -> str:
    instance_id = str(instance.get("instance_id") or "").strip()
    if not _INSTANCE_ID.fullmatch(instance_id):
        raise AdapterError("invalid instance_id for systemd adapter")
    return f"capivara-instance-{instance_id}.service"


class SystemdAdapter(InstanceRuntimeAdapter):
    name = "systemd"

    def __init__(self, runner: Runner | None = None, *, timeout: int = 30):
        self.runner = runner or _default_runner
        self.timeout = max(1, min(int(timeout), 120))
        self.stop_command_timeout = max(
            self.timeout,
            _SYSTEMD_STOP_COMMAND_TIMEOUT_SECONDS,
        )

    def _show(self, instance: dict[str, Any]) -> dict[str, Any]:
        unit = unit_for_instance(instance)
        code, stdout, stderr = self.runner(
            [
                "systemctl",
                "show",
                unit,
                "--property=LoadState",
                "--property=ActiveState",
                "--property=SubState",
                "--property=MainPID",
                "--property=NRestarts",
                "--property=Result",
                "--property=ExecMainCode",
                "--property=ExecMainStatus",
                "--property=InvocationID",
                "--property=ActiveEnterTimestamp",
                "--property=ExecMainStartTimestampMonotonic",
                "--property=ExecMainExitTimestampMonotonic",
                "--property=ExecMainPID",
                "--property=InactiveExitTimestamp",
                "--no-pager",
            ],
            10,
        )
        values: dict[str, str] = {}
        for line in stdout.splitlines():
            key, separator, value = line.partition("=")
            if separator:
                values[key.strip()] = value.strip()
        load_state = values.get("LoadState", "unknown")
        active_state = values.get("ActiveState", "unknown")
        sub_state = values.get("SubState", "unknown")
        try:
            main_pid = int(values.get("MainPID") or 0)
        except (TypeError, ValueError):
            main_pid = 0
        try:
            restart_count = int(values.get("NRestarts") or 0)
        except (TypeError, ValueError):
            restart_count = 0
        try:
            main_start_monotonic_us = int(values.get("ExecMainStartTimestampMonotonic") or 0)
        except (TypeError, ValueError):
            main_start_monotonic_us = 0
        def positive_int(key):
            try:
                value = int(values.get(key) or 0)
                return value if value > 0 else None
            except (TypeError, ValueError):
                return None
        try:
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip().lower().replace("-", "")
            if not re.fullmatch(r"[0-9a-f]{32}", boot_id) or boot_id == "0" * 32:
                boot_id = None
        except (OSError, UnicodeError):
            boot_id = None
        return {
            "adapter": self.name,
            "unit": unit,
            "available": code == 0 and load_state not in {"not-found", "error"},
            "load_state": load_state,
            "active_state": active_state,
            "sub_state": sub_state,
            "running": active_state == "active",
            "main_pid": main_pid or None,
            "exec_main_pid": positive_int("ExecMainPID"),
            "main_exit_monotonic_us": positive_int("ExecMainExitTimestampMonotonic"),
            "observed_monotonic_us": time.monotonic_ns() // 1000,
            "boot_id": boot_id,
            "main_start_monotonic_us": main_start_monotonic_us if main_start_monotonic_us > 0 else None,
            "restart_count": max(0, restart_count),
            "invocation_id": values.get("InvocationID") or None,
            "active_enter_timestamp": values.get("ActiveEnterTimestamp") or None,
            "inactive_exit_timestamp": values.get("InactiveExitTimestamp") or None,
            "result": values.get("Result", "unknown"),
            "exec_main_code": values.get("ExecMainCode") or None,
            "exec_main_status": values.get("ExecMainStatus") or None,
            "error": stderr[:2000] or None,
        }

    def status(self, instance: dict[str, Any]) -> dict[str, Any]:
        state = self._show(instance)
        if (self._requires_verified_stop(instance)
                and state.get("active_state") in {"inactive", "failed", "deactivating"}):
            state["stop_failure"] = self._unsafe_stop_reason(instance, state)
        return state

    def _clear_failed_after_stop(self, unit: str, instance: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Clear a residual failed state only after an explicit successful stop.

        Some game servers exit non-zero after SIGTERM even though systemd completed
        the requested stop and no process remains.  Keeping that residual failed
        state makes desired=stopped impossible to reconcile.  This normalization is
        intentionally scoped to the explicit stop path so crashes while a runtime is
        expected to be running remain visible as failures.
        """
        if state.get("active_state") != "failed":
            return state
        code, stdout, stderr = self.runner(["systemctl", "reset-failed", unit, "--no-pager"], 10)
        if code != 0:
            detail = (stderr or stdout or "systemctl reset-failed failed")[:2000]
            raise AdapterError(detail)
        return self._show(instance)

    @staticmethod
    def _forced_stop_reason(state: dict[str, Any]) -> str | None:
        """Never reinterpret systemd timeout, SIGKILL or a crash as a graceful stop.

        A successful `systemctl stop` return code alone cannot prove that the
        game had time to persist its world. Preserve systemd's failure evidence
        rather than clearing it with reset-failed.
        """
        if str(state.get("result") or "").lower() == "timeout":
            return "instance stop timed out in systemd; world save not confirmed"
        code = str(state.get("exec_main_code") or "").lower()
        status = str(state.get("exec_main_status") or "")
        if code in {"2", "3", "killed", "dumped"} and status == "9":
            return "instance process received SIGKILL; world save not confirmed"
        if (str(state.get("result") or "").lower() == "core-dump"
                or code in {"3", "dumped"}
                or (code in {"2", "killed"} and status == "11")):
            return "instance process crashed during shutdown; world save not confirmed"
        return None

    @staticmethod
    def _requires_verified_stop(instance: dict[str, Any]) -> bool:
        return str(instance.get("stop_signal") or "SIGTERM").strip().upper() == "SIGINT"

    @classmethod
    def _unsafe_stop_reason(cls, instance: dict[str, Any], state: dict[str, Any],
                            *, require_exit: bool = False) -> str | None:
        unsafe = cls._forced_stop_reason(state)
        if unsafe or not cls._requires_verified_stop(instance):
            return unsafe
        if (state.get("active_state") != "inactive"
                or state.get("main_pid")):
            return "instance graceful stop not confirmed; unit is not inactive"
        if str(state.get("result") or "").lower() != "success":
            return "instance shutdown has an unsuccessful or unknown systemd result; world save not confirmed"
        code = str(state.get("exec_main_code") or "").lower()
        status = str(state.get("exec_main_status") or "")
        if code in {"1", "exited"} and status == "0":
            return None
        # An already inactive, never-started unit can be idempotently stopped.
        # A new stop must instead have an explicit successful process exit.
        if not require_exit and code == "0" and status == "0":
            return None
        return "instance shutdown lacks a clean process exit; world save not confirmed"

    @staticmethod
    def _verify_committed_neoforge_launcher(instance: dict[str, Any]) -> None:
        """Refuse stale launcher args after a committed Server Pack migration."""
        if str(instance.get("environment_id") or "").lower() != "minecraft.java.neoforge":
            return
        # Runtime specs can omit instance_state_root; the committed journal
        # belongs to the instance parent of the working runtime directory.
        state = str(instance.get("instance_state_root") or "").strip()
        working = str(instance.get("working_directory") or "").strip()
        if state:
            root = Path(state)
        elif working and Path(working).name == "runtime":
            root = Path(working).parent
        else:
            return
        journal = root / ".dsm" / "minecraft-serverpack-migration.json"
        if not journal.exists():
            return
        if journal.is_symlink() or not journal.is_file():
            raise AdapterError("unsafe Minecraft migration journal")
        try:
            record = json.loads(journal.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AdapterError("unreadable Minecraft migration journal") from exc
        if not isinstance(record, dict) or record.get("phase") != "committed":
            return
        version = str(record.get("target_loader_version") or "")
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}(?:[-+][A-Za-z0-9.-]+)?", version):
            raise AdapterError("invalid committed NeoForge loader version")
        runtime = Path(str(instance.get("working_directory") or root / "runtime"))
        args = runtime / "capivara-launch.args"
        canonical = runtime / "libraries" / "net" / "neoforged" / "neoforge" / version / "unix_args.txt"
        if (args.is_symlink() or canonical.is_symlink() or not args.is_file()
                or not canonical.is_file() or args.stat().st_size > 32768
                or canonical.stat().st_size > 32768
                or args.read_bytes() != canonical.read_bytes()):
            raise AdapterError(f"NeoForge launcher does not match committed Server Pack loader {version}")

    def _lifecycle(self, action: str, instance: dict[str, Any]) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise AdapterError("unsupported systemd lifecycle action")
        if action in {"start", "restart"}:
            self._verify_committed_neoforge_launcher(instance)
        before = self._show(instance)
        if not before["available"]:
            raise AdapterError(f"instance systemd unit is unavailable: {before['unit']}")
        if action == "start" and before["running"]:
            return {"action": action, "changed": False, "idempotent": True, "state": before}
        if action == "stop" and not before["running"]:
            unsafe = self._unsafe_stop_reason(instance, before)
            if unsafe:
                raise AdapterError(unsafe)
            if before.get("active_state") == "failed":
                normalized = self._clear_failed_after_stop(str(before["unit"]), instance, before)
                return {"action": action, "changed": True, "idempotent": True, "state": normalized}
            return {"action": action, "changed": False, "idempotent": True, "state": before}
        unit = str(before["unit"])
        # Allow runtime profiles to declare a longer graceful-stop deadline.
        # Keep the command alive long enough to inspect systemd's result,
        # rather than interpreting a client timeout as a successful save.
        grace = instance.get("stop_timeout_seconds")
        try:
            stop_grace = int(grace) if grace is not None else 0
        except (TypeError, ValueError) as exc:
            raise AdapterError("invalid instance stop timeout") from exc
        if stop_grace and not 30 <= stop_grace <= 600:
            raise AdapterError("invalid instance stop timeout")
        command_timeout = (
            max(self.stop_command_timeout, stop_grace + 30)
            if action in {"stop", "restart"}
            else self.timeout
        )
        code, stdout, stderr = self.runner(
            ["systemctl", action, unit, "--no-pager"],
            command_timeout,
        )
        if code != 0:
            detail = (stderr or stdout or f"systemctl {action} failed")[:2000]
            raise AdapterError(detail)
        after = self._show(instance)
        if action == "stop":
            unsafe = self._unsafe_stop_reason(instance, after, require_exit=True)
            if unsafe:
                raise AdapterError(unsafe)
            after = self._clear_failed_after_stop(unit, instance, after)
        expected_running = action != "stop"
        if not after["available"]:
            raise AdapterError("instance systemd unit became unavailable after lifecycle action")
        if bool(after["running"]) != expected_running:
            raise AdapterError(f"instance did not reach expected state after {action}")
        if action == "stop" and after.get("active_state") == "failed":
            raise AdapterError("instance remained failed after stop normalization")
        if expected_running:
            deadline = time.monotonic() + _SYSTEMD_START_SETTLE_SECONDS
            while time.monotonic() < deadline:
                time.sleep(_SYSTEMD_START_SETTLE_POLL_SECONDS)
                after = self._show(instance)
                if not after["available"]:
                    raise AdapterError("instance systemd unit became unavailable during startup")
                if not after["running"]:
                    detail = after.get("active_state") or after.get("sub_state") or "not-running"
                    raise AdapterError(f"instance failed during startup settle window: {detail}")
        return {"action": action, "changed": True, "idempotent": False, "state": after}

    def start(self, instance: dict[str, Any]) -> dict[str, Any]:
        return self._mutate("start", instance)

    def stop(self, instance: dict[str, Any]) -> dict[str, Any]:
        return self._mutate("stop", instance)

    def restart(self, instance: dict[str, Any]) -> dict[str, Any]:
        return self._mutate("restart", instance)

    def _mutate(self, action: str, instance: dict[str, Any]) -> dict[str, Any]:
        with tracked_agent_operation() as admitted:
            if not admitted:
                raise AdapterError("systemd lifecycle blocked by local maintenance")
            if action == "restart" and self._requires_verified_stop(instance):
                # Retain admission across both halves, including the stop
                # checks and the startup settle window.
                self._lifecycle("stop", instance)
                started = self._lifecycle("start", instance)
                return {**started, "action": "restart", "idempotent": False}
            return self._lifecycle(action, instance)

    def broadcast(
        self,
        instance: dict[str, Any],
        message: str,
        *,
        priority: str = "normal",
    ) -> dict[str, Any]:
        try:
            return native_broadcast(
                instance,
                message,
                priority=priority,
            )
        except NativeMaintenanceError as exc:
            raise AdapterError(str(exc)) from exc

    def save(self, instance: dict[str, Any]) -> dict[str, Any]:
        try:
            return native_save(instance)
        except NativeMaintenanceError as exc:
            raise AdapterError(str(exc)) from exc

    def doctor(self, instance: dict[str, Any]) -> dict[str, Any]:
        state = self._show(instance)
        findings: list[dict[str, str]] = []
        if not state["available"]:
            findings.append({
                "code": "systemd_unit_unavailable",
                "severity": "critical",
                "message": "The instance systemd unit is not available.",
            })
        elif state["active_state"] == "failed":
            findings.append({
                "code": "systemd_unit_failed",
                "severity": "critical",
                "message": "The instance systemd unit is in failed state.",
            })
        severities = {item["severity"] for item in findings}
        status = "critical" if "critical" in severities else "healthy"
        return {
            "adapter": self.name,
            "status": status,
            "ready": status != "critical",
            "state": state,
            "findings": findings,
        }


__all__ = ["SystemdAdapter", "unit_for_instance"]
