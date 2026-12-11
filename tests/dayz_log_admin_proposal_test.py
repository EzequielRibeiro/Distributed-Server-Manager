"""Controller proposal validation and Agent digest parity, no real host operations."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "dashboard"), str(ROOT / "agents/linux/runtime")]
try:
    from admin_dayz_log_policy import prepare_proposal
    from dayz_log_policy_store import _validate_proposal, proposal_hash
finally:
    del sys.path[:2]


def fixture():
    return Mock(instance_context=Mock(return_value={"game_id": "dayz", "agent_id": "agent-a"}))


def test_proposal_parity_and_shell_quoting():
    repo = fixture()
    user = {"role": "admin"}
    defaults = prepare_proposal(user=user, repo=repo, instance_id="fixture")
    assert defaults["mode"] == "proposal_only"
    proposal = defaults["proposal"]
    payload = {k: proposal[k] for k in ("instance_id", "policy", "investigation_holds")}
    payload["policy"]["rpt"]["days"] = 14
    payload["investigation_holds"] = ["-x", "quote';echo no", "á.log", "-x"]
    result = prepare_proposal(user=user, repo=repo, instance_id="fixture", payload=payload)
    validated = _validate_proposal(result["proposal"], "fixture")
    assert result["proposal_sha256"] == proposal_hash(validated)
    assert all(result[key] is False for key in ("inventory_available", "policy_persisted",
                    "remote_execution_available", "execution_authorized", "closure_proven"))
    import shlex
    args = shlex.split(result["local_preview_command"])
    assert args[:6] == ["sudo", "cap", "agent", "instance", "log-retention-preview", "fixture"]
    assert "--hold=quote';echo no" in args and "--hold=-x" in args
    assert "--hold=á.log" in args


@pytest.mark.parametrize("role", [None, "customer", "controller", "operator"])
def test_non_admin_rejected_before_lookup(role):
    repo = fixture()
    with pytest.raises(PermissionError):
        prepare_proposal(user={"role": role}, repo=repo, instance_id="fixture")
    repo.instance_context.assert_not_called()


@pytest.mark.parametrize("change", [
    {"execution_authorized": True}, {"instance_id": "foreign"},
    {"investigation_holds": ["../secret"]}, {"investigation_holds": [False]},
    {"policy": {"adm": {"days": 30, "count": 1}}},
])
def test_invalid_proposal(change):
    repo = fixture()
    user = {"role": "admin"}
    original = prepare_proposal(user=user, repo=repo, instance_id="fixture")["proposal"]
    body = {k: original[k] for k in ("instance_id", "policy", "investigation_holds")}
    body.update(change)
    with pytest.raises(ValueError):
        prepare_proposal(user=user, repo=repo, instance_id="fixture", payload=body)


def test_wrong_game_and_invalid_identity():
    repo = fixture()
    repo.instance_context.return_value = {"game_id": "minecraft", "agent_id": "agent-a"}
    with pytest.raises(ValueError):
        prepare_proposal(user={"role": "admin"}, repo=repo, instance_id="fixture")
    repo.reset_mock()
    with pytest.raises(ValueError):
        prepare_proposal(user={"role": "admin"}, repo=repo, instance_id="../fixture")
    repo.instance_context.assert_not_called()


def test_controller_only_surface_and_cookie_boundary():
    controller = (ROOT / "dashboard/web/controller-instance.html").read_text()
    customer = (ROOT / "dashboard/web/customer-instance.html").read_text()
    assert 'id="log-policy-panel"' in controller and 'id="log-policy-panel"' not in customer
    source = (ROOT / "dashboard/customer_instance_workspace_http.py").read_text()
    handler = source[source.index("    def log_policy_proposal("):source.index("    def get(self):")]
    assert 'session_user_from_headers(self.headers, area="controller")' in handler
    assert 'user.get("role") != "admin"' in handler
    assert "authenticate(" not in handler
