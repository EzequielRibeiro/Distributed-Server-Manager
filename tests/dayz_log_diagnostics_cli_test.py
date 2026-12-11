"""Read-only administrator CLI for the owned private DayZ instance."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / "agents/linux/runtime"
sys.path.insert(0, str(RUNTIME))
try:
    import local_cli
    import instance_runtime
finally:
    sys.path.pop(0)


def run(config, record, uid, arguments=None):
    stdout, stderr = StringIO(), StringIO()
    with patch.object(local_cli, "_read_config", return_value=config), \
         patch.object(local_cli.os, "geteuid", return_value=uid), \
         patch.object(instance_runtime, "get_instance", return_value=record), \
         redirect_stdout(stdout), redirect_stderr(stderr):
        code = local_cli.main(arguments if arguments is not None else ["instance", "log-diagnostics", "fixture01", "--json"])
    return code, stdout.getvalue(), stderr.getvalue()


def test_owned_root_diagnostics(tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    log = profiles / "DayZServer_2026-01-01_01-00-00.ADM"
    log.write_bytes(b"unchanged")
    record = {"agent_id": "local", "game_id": "dayz", "instance_state_root": str(tmp_path),
              "files_root": str(tmp_path), "arguments": ["-adminlog", "-password=secret"]}
    code, output, error = run({"agent_id": "local"}, record, 0)
    assert code == 0, error
    report = json.loads(output)
    assert report["diagnostics"]["observed_log_flags"] == ["-adminlog"]
    assert report["diagnostics"]["flags_source"] == "configured_instance_record"
    assert report["retention"]["candidate_count"] == 0
    assert report["execution_authorized"] is False
    assert "secret" not in output
    assert log.read_bytes() == b"unchanged"


@pytest.mark.parametrize("uid,agent,game,root_match,expected", [
    (1000, "local", "dayz", True, 3),
    (0, "foreign", "dayz", True, 3),
    (0, "local", "minecraft", True, 2),
    (0, "local", "dayz", False, 2),
])
def test_diagnostics_rejects_unauthorized_or_wrong_root(tmp_path, uid, agent, game, root_match, expected):
    record = {"agent_id": agent, "game_id": game, "instance_state_root": str(tmp_path),
              "files_root": str(tmp_path if root_match else tmp_path / "other")}
    code, output, error = run({"agent_id": "local"}, record, uid)
    assert code == expected, error
    assert not output


def test_retention_proposal_holds_and_policy_are_read_only(tmp_path):
    import os
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    held = "DayZServer_2026-01-01_01-00-00.RPT"
    names = [held, "DayZServer_2026-01-01_02-00-00.RPT",
             "DayZServer_2026-01-01_01-00-00.ADM", "server.cfg"]
    for name in names:
        (profiles / name).write_bytes(b"unchanged")
    def snapshot():
        return {p.name: (p.read_bytes(), p.stat().st_ino, p.stat().st_mode,
                         p.stat().st_uid, p.stat().st_gid, p.stat().st_mtime_ns,
                         p.stat().st_ctime_ns, os.listxattr(p))
                for p in profiles.iterdir()}
    before = snapshot()
    record = {"agent_id": "local", "game_id": "dayz", "instance_state_root": str(tmp_path),
              "files_root": str(tmp_path)}
    args = ["instance", "log-retention-preview", "fixture01", "--json",
            "--rpt-days", "14", "--rpt-count", "25", "--hold", held, "--hold", held]
    code, output, error = run({"agent_id": "local"}, record, 0, args)
    assert code == 0, error
    result = json.loads(output)
    assert result["policy"]["rpt"] == {"days": 14, "count": 25}
    assert result["policy"]["adm"]["count"] is None
    assert result["investigation_holds"] == [held]
    assert result["administrative_logs_protected"] is True
    assert result["execution_authorized"] is False
    assert result["closure_proven"] is False
    assert result["policy_persisted"] is False
    assert result["retention"]["candidate_count"] == 0
    reasons = result["retention"]["protected_by_reason"]
    assert reasons["investigation_hold"]["count"] == 1
    assert reasons["closure_unproven"]["count"] == 1
    assert reasons["administrative_log_protected"]["count"] == 1
    code, output, error = run({"agent_id": "local"}, record, 0, args)
    assert code == 0, error
    assert json.loads(output)["proposal_sha256"] == result["proposal_sha256"]
    assert snapshot() == before


@pytest.mark.parametrize("extra", [
    ["--rpt-days", "0"], ["--log-count", "50001"],
    ["--hold", "../private"], ["--hold", "a\\b"], ["--hold", "."],
])
def test_retention_proposal_rejects_invalid_inputs(tmp_path, extra):
    record = {"agent_id": "local", "game_id": "dayz", "instance_state_root": str(tmp_path),
              "files_root": str(tmp_path)}
    code, output, error = run({"agent_id": "local"}, record, 0,
        ["instance", "log-retention-preview", "fixture01", "--json", *extra])
    assert code == 2, error
    assert not output


@pytest.mark.parametrize("uid,agent", [(1000, "local"), (0, "foreign")])
def test_retention_proposal_rejects_unauthorized_request(tmp_path, uid, agent):
    record = {"agent_id": agent, "game_id": "dayz", "instance_state_root": str(tmp_path),
              "files_root": str(tmp_path)}
    code, output, error = run({"agent_id": "local"}, record, uid,
        ["instance", "log-retention-preview", "fixture01", "--json"])
    assert code == 3, error
    assert not output



@pytest.mark.parametrize("active", [True, None, False])
def test_scheduled_audit_fences_maintenance(tmp_path, active):
    from contextlib import contextmanager
    import game_uptime_privileged_flock
    import game_uptime_maintenance_hold
    import dayz_log_policy_store

    record = {"agent_id": "local", "game_id": "dayz", "instance_state_root": str(tmp_path),
              "files_root": str(tmp_path)}
    events = []

    @contextmanager
    def admission(*, provision):
        assert provision is False
        events.append("lock")
        try:
            yield
        finally:
            events.append("unlock")

    with patch.object(game_uptime_privileged_flock, "exclusive_update_admission", admission), \
         patch.object(game_uptime_maintenance_hold, "observe", return_value={"active": active}), \
         patch.object(dayz_log_policy_store, "audit_policy", return_value={"status": "recorded"}) as audit:
        code, output, error = run({"agent_id": "local"}, record, 0,
            ["instance", "log-retention-audit", "fixture01", "--json"])
    assert events == ["lock", "unlock"]
    if active is False:
        assert code == 0, error
        assert json.loads(output)["status"] == "recorded"
        audit.assert_called_once()
    else:
        assert code == 2, error
        assert "maintenance hold" in error
        audit.assert_not_called()


def test_scheduled_audit_lock_unavailable(tmp_path):
    import game_uptime_privileged_flock
    import dayz_log_policy_store
    record = {"agent_id": "local", "game_id": "dayz", "instance_state_root": str(tmp_path),
              "files_root": str(tmp_path)}
    with patch.object(game_uptime_privileged_flock, "exclusive_update_admission",
                      side_effect=game_uptime_privileged_flock.PrivilegedHelperFenceUnavailable("lock_busy")), \
         patch.object(dayz_log_policy_store, "audit_policy") as audit:
        code, output, error = run({"agent_id": "local"}, record, 0,
            ["instance", "log-retention-audit", "fixture01", "--json"])
    assert code == 2 and "lock_busy" in error
    assert not output
    audit.assert_not_called()
