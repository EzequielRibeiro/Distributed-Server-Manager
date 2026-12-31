#!/usr/bin/env python3
"""DayZ runtime profile.

The profile consumes already-provisioned content and reserved ports while keeping
mutable instance configuration and persistence outside the shared Steam content.
It never allocates ports and never executes shell commands.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .base import GameRuntimeProfile, ProfileError, port_bindings, require_absolute, require_port, require_text, require_within
try:
    from dayz_dlc_policy import inaccessible_dlc_paths
except ModuleNotFoundError as exc:
    if exc.name != "dayz_dlc_policy":
        raise
    from ..dayz_dlc_policy import inaccessible_dlc_paths

_MISSION = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_PROFILE_OWNED_ARGUMENTS = ("-config=", "-port=", "-profiles=", "-bepath=")
_BEPATH_SUBDIRECTORY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9_-]{0,63}){0,2}$")
_LEGACY_GAME_AUX_OFFSET = 2
_BATTLEYE_OFFSET = 4
_STEAM_QUERY_OFFSET = 3


class DayZRuntimeProfile(GameRuntimeProfile):
    game_ids = ("dayz", "dayz.stable")
    profile_version = 15

    def automatic_start_hold_reason(self, state_dir: Path, record: dict[str, Any]) -> str | None:
        from dayz_interval_reconcile_fence import is_held, REASON
        return REASON if is_held(state_dir, record) else None

    def systemd_prestart_hook(self, record: dict[str, Any]) -> tuple[str, tuple[str, ...]] | None:
        from dayz_prestart_installation import SOCKET_UNIT, installed_client
        client = installed_client()
        if client is None:
            return None
        return SOCKET_UNIT, ("/usr/bin/python3", "-I", str(client), str(record["instance_id"]))

    def migration_context(self, record: dict[str, Any]) -> dict[str, Any]:
        """Reconstruct a modern context from a pre-private-state DayZ RuntimeSpec."""
        install_path = str(record.get("working_directory") or record.get("path") or "").strip()
        if not install_path:
            raise ProfileError("legacy DayZ runtime is missing install_path")
        ports = dict(record.get("ports") or {})
        arguments = []
        for item in record.get("arguments") or []:
            text = str(item)
            if any(text.lower().startswith(prefix) for prefix in _PROFILE_OWNED_ARGUMENTS):
                continue
            arguments.append(text)
        network_properties = [dict(item) for item in (record.get("catalog_network_properties") or []) if isinstance(item, dict)]
        required_network_properties = (
            {"path": "serverDZ.cfg", "key": "clientPort", "value": "{{PORT_GAME_AUX}}", "syntax": "semicolon"},
            {"path": "serverDZ.cfg", "key": "steamQueryPort", "value": "{{PORT_STEAM_QUERY}}", "syntax": "semicolon"},
        )
        for required in required_network_properties:
            network_properties = [item for item in network_properties if (item.get("path"), item.get("key")) != (required["path"], required["key"])]
            network_properties.append(required)
        return {
            "install_path": install_path,
            "content_root": install_path,
            "working_directory": install_path,
            "executable": str(record.get("executable") or Path(install_path) / "DayZServer"),
            "ports": ports,
            "environment": dict(record.get("environment") or {}),
            "arguments": arguments,
            "user": str(record.get("user") or "capivara-instance"),
            "instance_state_root": str(record.get("instance_state_root") or f"/var/lib/capivara-instances/{record['instance_id']}"),
            "battleye_directory": str(record.get("battleye_directory") or "battleye"),
            "catalog_runtime_policy": {
                "runtime_id": record.get("runtime_id"),
                "arguments": [],
                "environment": {},
                "templates": [],
                "network_properties": network_properties,
            },
        }

    def upgrade_migration_context(
        self,
        record: dict[str, Any],
        context: dict[str, Any],
        stored_version: int,
    ) -> dict[str, Any]:
        """Repair legacy DayZ port roles while preserving instance-owned state inputs."""
        upgraded = dict(context)
        policy = dict(upgraded.get("catalog_runtime_policy") or {})
        properties = [dict(item) for item in (policy.get("network_properties") or []) if isinstance(item, dict)]
        for required in (
            {"path": "serverDZ.cfg", "key": "clientPort", "value": "{{PORT_GAME_AUX}}", "syntax": "semicolon"},
            {"path": "serverDZ.cfg", "key": "steamQueryPort", "value": "{{PORT_STEAM_QUERY}}", "syntax": "semicolon"},
        ):
            properties = [item for item in properties if (item.get("path"), item.get("key")) != (required["path"], required["key"])]
            properties.append(required)
        policy["network_properties"] = properties
        upgraded["catalog_runtime_policy"] = policy
        ports = dict(upgraded.get("ports") or {})
        normalized = port_bindings({"ports": ports})
        game = normalized.get("game")
        game_aux = normalized.get("game_aux")
        battleye = normalized.get("battleye")
        steam_query = normalized.get("steam_query")
        if not game or not game_aux:
            return upgraded

        game_port = int(game["port"])
        aux_port = int(game_aux["port"])
        if aux_port != game_port + _LEGACY_GAME_AUX_OFFSET:
            if steam_query and int(steam_query["port"]) == aux_port:
                raise ProfileError("legacy DayZ port topology cannot be repaired safely")
            return upgraded

        changed_ports = False
        if battleye is None:
            battleye_port = game_port + _BATTLEYE_OFFSET
            if battleye_port > 65535:
                raise ProfileError("legacy DayZ BattlEye port is outside valid range")
            ports["battleye"] = {"port": battleye_port, "protocol": "udp"}
            changed_ports = True

        if steam_query is None or int(steam_query["port"]) == aux_port:
            query_port = game_port + _STEAM_QUERY_OFFSET
            if query_port > 65535:
                raise ProfileError("legacy DayZ steam query port is outside valid range")
            ports["steam_query"] = {"port": query_port, "protocol": "udp"}
            changed_ports = True

        if changed_ports:
            upgraded["ports"] = ports
        return upgraded

    def build_runtime_spec(self, instance: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        instance_id = require_text(instance.get("instance_id") or instance.get("id"), "instance_id")
        agent_id = require_text(instance.get("agent_id"), "agent_id")
        install_path = require_absolute(context.get("install_path") or context.get("content_root") or instance.get("path"), "install_path")
        working_directory = require_within(install_path, context.get("working_directory") or install_path, "working_directory")
        executable = require_within(install_path, context.get("executable") or str(Path(install_path) / "DayZServer"), "executable")

        instance_state_root = require_absolute(
            context.get("instance_state_root") or f"/var/lib/capivara-instances/{instance_id}",
            "instance_state_root",
        )
        default_config = str(Path(instance_state_root) / "config" / "serverDZ.cfg")
        config_path = require_within(instance_state_root, context.get("config_path") or default_config, "config_path")
        configuration_root = str(Path(config_path).parent)
        profile_path = str(Path(instance_state_root) / "profiles")
        # Only an instance-private relative subdirectory is configurable. Never
        # allow absolute paths, traversal or a shared Steam game-data target.
        battleye_relative = context.get("battleye_directory", "battleye")
        if not isinstance(battleye_relative, str) or not _BEPATH_SUBDIRECTORY.fullmatch(battleye_relative):
            raise ProfileError("invalid DayZ BattlEye directory")
        battleye_path = require_within(
            instance_state_root, str(Path(instance_state_root) / battleye_relative), "battleye_directory"
        )

        mission = str(context.get("mission") or context.get("dayz_mission") or "dayzOffline.chernarusplus").strip()
        if not _MISSION.fullmatch(mission):
            raise ProfileError("invalid DayZ mission")
        mission_source = str(Path(install_path) / "mpmissions" / mission)
        mission_private = str(Path(instance_state_root) / "mpmissions" / mission)

        game_port = require_port(context, "game", protocol="udp")
        game_aux_port = require_port(context, "game_aux", protocol="udp")
        battleye_port = require_port(context, "battleye", protocol="udp")
        steam_query_port = require_port(context, "steam_query", protocol="udp")
        if len({game_port, game_aux_port, battleye_port, steam_query_port}) != 4:
            raise ProfileError("DayZ reserved port roles must use distinct ports")

        extra_arguments = context.get("arguments", [])
        if not isinstance(extra_arguments, list):
            raise ProfileError("invalid DayZ arguments")
        arguments = [f"-config={config_path}", f"-port={game_port}", f"-profiles={profile_path}", f"-BEpath={battleye_path}"]
        for value in extra_arguments:
            text = str(value)
            if not text.startswith("-") or "\x00" in text or "\n" in text or "\r" in text or re.match(r"(?i)^-bepath(?:$|[=\s])", text) is not None:
                # BattlEye path is owned by the profile, not arbitrary user flags.
                raise ProfileError("invalid DayZ runtime argument")
            arguments.append(text)
        # Generated by DSM, never by a systemd ExecStart override.
        if not any(value.lower() == "-adminlog" for value in arguments):
            arguments.append("-adminlog")

        raw_environment = context.get("environment") or {}
        if not isinstance(raw_environment, dict):
            raise ProfileError("invalid DayZ environment")
        environment = dict(raw_environment)
        environment.update({
            "CAPIVARA_INSTANCE_ID": instance_id,
            "CAPIVARA_GAME_ID": "dayz",
            "CAPIVARA_GAME_PORT": str(game_port),
            "CAPIVARA_STEAM_QUERY_PORT": str(steam_query_port),
            "CAPIVARA_BATTLEYE_PORT": str(battleye_port),
        })
        hidden_content = inaccessible_dlc_paths(install_path, mission)
        return {
            "instance_id": instance_id,
            "agent_id": agent_id,
            "game_id": "dayz",
            "environment_id": str(instance.get("environment_id") or "dayz.stable"),
            "runtime_id": str(instance.get("runtime_id") or instance_id),
            "adapter": "systemd",
            "working_directory": working_directory,
            "executable": executable,
            "arguments": arguments,
            "environment": environment,
            "user": str(context.get("user") or "capivara-instance"),
            "desired_state": str(instance.get("desired_state") or context.get("desired_state") or "stopped"),
            "profile": "dayz",
            "profile_version": self.profile_version,
            "success_exit_statuses": [255],
            "stop_signal": "SIGINT",
            "stop_timeout_seconds": 300,
            "private_shared_memory": True,
            "inaccessible_content_paths": hidden_content,
            "ports": {
                "game": {"port": game_port, "protocol": "udp"},
                "game_aux": {"port": game_aux_port, "protocol": "udp"},
                "battleye": {"port": battleye_port, "protocol": "udp"},
                "steam_query": {"port": steam_query_port, "protocol": "udp"},
            },
            "instance_state_root": instance_state_root,
            "battleye_directory": battleye_relative,
            "files_root": instance_state_root,
            "configuration_root": configuration_root,
            "config_path": config_path,
            "seed_files": [{
                "source": str(Path(install_path) / "serverDZ.cfg"),
                "target": config_path,
            }],
            "seed_directories": [{
                "source": mission_source,
                "target": mission_private,
            }],
            "writable_directories": [profile_path, battleye_path],
            "bind_paths": [{
                "source": mission_private,
                "target": mission_source,
            }],
        }


__all__ = ["DayZRuntimeProfile"]
