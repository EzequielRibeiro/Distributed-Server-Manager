from __future__ import annotations

import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "agents" / "linux" / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

from materializers.base import MaterializerError
from materializers.systemd import render_unit


def _spec(**overrides):
    spec = {
        "instance_id": "aurora-dayz-002",
        "agent_id": "agent-01",
        "runtime_id": "dayz.stable",
        "user": "capivara-instance",
        "working_directory": "/var/lib/capivara-agent/game-data/dayz/serverfiles",
        "executable": "/var/lib/capivara-agent/game-data/dayz/serverfiles/DayZServer",
        "arguments": ["-config=/var/lib/capivara-instances/aurora-dayz-002/config/serverDZ.cfg"],
        "environment": {"CAPIVARA_INSTANCE_ID": "aurora-dayz-002"},
    }
    spec.update(overrides)
    return spec


def test_working_directory_is_rendered_as_absolute_path_without_quotes():
    unit = render_unit(_spec())

    assert "WorkingDirectory=/var/lib/capivara-agent/game-data/dayz/serverfiles\n" in unit
    assert 'WorkingDirectory="/var/lib/capivara-agent/game-data/dayz/serverfiles"' not in unit
    assert 'ExecStart="/var/lib/capivara-agent/game-data/dayz/serverfiles/DayZServer"' in unit


def test_cpu_quota_uses_systemd_compatible_percent_format():
    unit = render_unit(_spec(cpu_limit_cores=6))
    assert "CPUQuota=600%\n" in unit
    assert "CPUQuota=600.000%" not in unit
    fractional = render_unit(_spec(cpu_limit_cores=1.255))
    assert "CPUQuota=125.5%\n" in fractional
    precise = render_unit(_spec(cpu_limit_cores=1.2345))
    assert "CPUQuota=123.45%\n" in precise


def test_working_directory_rejects_relative_path():
    with pytest.raises(MaterializerError, match="absolute path"):
        render_unit(_spec(working_directory="relative/serverfiles"))


def test_working_directory_rejects_line_breaks():
    with pytest.raises(MaterializerError, match="invalid characters"):
        render_unit(_spec(working_directory="/var/lib/capivara-agent\nInjected=true"))


def test_instance_gets_isolated_writable_home_visible_through_passwd_path():
    unit = render_unit(_spec())

    assert "StateDirectory=capivara-instances/aurora-dayz-002\n" in unit
    assert "StateDirectoryMode=0710\n" in unit
    assert (
        "BindPaths=/var/lib/capivara-instances/aurora-dayz-002:"
        "/var/lib/capivara-agent/runtime-home\n"
        in unit
    )
    assert 'BindPaths="/var/lib/capivara-instances/aurora-dayz-002:' not in unit
    assert 'Environment="HOME=/var/lib/capivara-agent/runtime-home"' in unit
    assert 'Environment="XDG_DATA_HOME=/var/lib/capivara-agent/runtime-home/.local/share"' in unit
    assert 'Environment="XDG_CACHE_HOME=/var/lib/capivara-agent/runtime-home/.cache"' in unit
    assert 'Environment="XDG_CONFIG_HOME=/var/lib/capivara-agent/runtime-home/.config"' in unit
    assert "/nonexistent" not in unit


def test_agent_traversal_mode_applies_to_managed_instance_roots_across_engines():
    for game_id in ("dayz", "minecraft", "palworld"):
        unit = render_unit(_spec(game_id=game_id))
        assert "StateDirectoryMode=0710\n" in unit
        assert "StateDirectoryMode=0750\n" not in unit
        assert "StateDirectoryMode=0770\n" not in unit


def test_custom_instance_state_root_does_not_request_systemd_state_mode_change():
    unit = render_unit(_spec(instance_state_root="/srv/capivara-private/instance"))
    assert "StateDirectory=" not in unit
    assert "StateDirectoryMode=" not in unit


def test_instance_can_bind_private_persistence_over_shared_game_data_mountpoint():
    unit = render_unit(_spec(bind_paths=[{
        "source": "/var/lib/capivara-instances/aurora-dayz-002/storage_1",
        "target": "/var/lib/capivara-agent/game-data/dayz/serverfiles/mpmissions/dayzOffline.chernarusplus/storage_1",
    }]))
    assert (
        "BindPaths=/var/lib/capivara-instances/aurora-dayz-002/storage_1:"
        "/var/lib/capivara-agent/game-data/dayz/serverfiles/mpmissions/dayzOffline.chernarusplus/storage_1"
        in unit
    )
    assert 'BindPaths="/var/lib/capivara-instances/aurora-dayz-002/storage_1:' not in unit


def test_bind_paths_reject_unsupported_pair_characters():
    with pytest.raises(MaterializerError, match="unsupported characters"):
        render_unit(_spec(bind_paths=[{
            "source": "/var/lib/capivara-instances/aurora-dayz-002/storage 1",
            "target": "/var/lib/capivara-agent/game-data/dayz/storage_1",
        }]))


def test_instance_state_directory_rejects_path_injection():
    with pytest.raises(MaterializerError, match="instance state directory"):
        render_unit(_spec(instance_id="../../escape"))


def test_minecraft_java_uses_native_console_supervisor():
    unit = render_unit(_spec(
        instance_id="minecraft-001",
        game_id="minecraft",
        environment_id="minecraft.java.youer",
        runtime_id="minecraft.java.youer",
        executable="/usr/bin/java",
        arguments=["-jar", "/srv/minecraft/youer.jar"],
    ))

    assert (
        "RuntimeDirectory=capivara-instance-console-minecraft-001\n"
        in unit
    )
    assert (
        "--socket"
        in unit
    )
    assert (
        "/run/capivara-instance-console-minecraft-001/console.sock"
        in unit
    )
    assert (
        '"/usr/bin/java" "-jar" "/srv/minecraft/youer.jar"'
        in unit
    )


def test_non_minecraft_runtime_does_not_use_console_supervisor():
    unit = render_unit(_spec())

    assert "console_supervisor.py" not in unit
    assert "capivara-instance-console-" not in unit


def test_profile_specified_shutdown_grace_period_is_bounded():
    assert "TimeoutStopSec=300\n" in render_unit(_spec(stop_timeout_seconds=300))
    assert "TimeoutStopSec=60\n" in render_unit(_spec())
    with pytest.raises(MaterializerError, match="invalid systemd stop timeout"):
        render_unit(_spec(stop_timeout_seconds=601))


def test_agent_waits_beyond_profiled_shutdown_deadline(monkeypatch):
    from adapters.systemd import SystemdAdapter

    for grace, expected_timeout in ((300, 330), (None, 75)):
        seen = []
        adapter = SystemdAdapter(runner=lambda argv, timeout: (seen.append(timeout), (0, "", ""))[1])
        states = iter((
            {"available": True, "running": True, "unit": "capivara-instance-aurora-dayz-002.service", "active_state": "active"},
            {"available": True, "running": False, "unit": "capivara-instance-aurora-dayz-002.service", "active_state": "inactive", "result": "success"},
        ))
        monkeypatch.setattr(adapter, "_show", lambda _instance: next(states))
        record = {"instance_id": "aurora-dayz-002"}
        if grace is not None:
            record["stop_timeout_seconds"] = grace
        result = adapter.stop(record)
        assert result["state"]["running"] is False
        assert seen == [expected_timeout]


def test_dayz_prestart_hook_is_opt_in_and_never_privileged(monkeypatch):
    import dayz_prestart_installation
    monkeypatch.setattr(dayz_prestart_installation,"installed_client",lambda:None)
    assert "capivara-dayz-prestart.socket" not in render_unit(_spec(game_id="dayz"))
    path=Path("/usr/lib/capivara-agent/dayz-prestart/client.py")
    monkeypatch.setattr(dayz_prestart_installation,"installed_client",lambda:path)
    unit=render_unit(_spec(game_id="dayz"))
    assert "Wants=capivara-dayz-prestart.socket" in unit
    assert "After=capivara-dayz-prestart.socket" in unit
    expected='ExecStartPre=-"/usr/bin/python3" "-I" "'+str(path)+'" "aurora-dayz-002"'
    assert expected in unit
    assert unit.index(expected)<unit.index("ExecStart=")
    assert "ExecStartPre=+" not in unit
    assert "capivara-dayz-prestart.socket" not in render_unit(_spec(game_id="palworld"))

    # Neither an environment alias nor a user-provided spec hook may select an installed hook.
    for spec in (_spec(game_id="palworld", environment_id="dayz.stable"),
                 _spec(game_id="unknown", environment_id="dayz.stable"),
                 _spec(game_id="palworld", systemd_prestart_hook=("evil.socket", ("/bin/false",)))):
        rendered=render_unit(spec)
        assert "capivara-dayz-prestart.socket" not in rendered
        assert "evil.socket" not in rendered
    assert expected in render_unit(_spec(game_id="dayz", environment_id="palworld"))
