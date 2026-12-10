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


def run(config, record, uid):
    stdout, stderr = StringIO(), StringIO()
    with patch.object(local_cli, "_read_config", return_value=config), \
         patch.object(local_cli.os, "geteuid", return_value=uid), \
         patch.object(instance_runtime, "get_instance", return_value=record), \
         redirect_stdout(stdout), redirect_stderr(stderr):
        code = local_cli.main(["instance", "log-diagnostics", "fixture01", "--json"])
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
