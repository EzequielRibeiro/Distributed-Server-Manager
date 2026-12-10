"""Helper protocol and real protected-store fixtures; never touch /etc/live locks."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
from unittest.mock import Mock
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents/linux/runtime"))
try:
    import dayz_log_policy_helper as helper
    import dayz_log_policy_store as store
finally:
    sys.path.pop(0)

AGENT, INSTANCE = "agent-a", "dayz-a"
BASE = {"schema_version": 1, "agent_id": AGENT, "instance_id": INSTANCE,
        "request_id": "request-a"}


@pytest.fixture
def fixture(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    fd = os.open(private, store._FLAGS)
    events = []

    @contextmanager
    def admission(*, provision):
        assert provision is False
        events.append("locked")
        try:
            yield
        finally:
            events.append("unlocked")

    backend = Mock()
    backend._validate_proposal.side_effect = store._validate_proposal
    backend.proposal_hash.side_effect = store.proposal_hash
    backend.load_policy.side_effect = lambda a,i: store._read_at(fd,a,i,os.geteuid())
    backend.load_audit.side_effect = lambda a,i: store._read_audit_at(fd,a,i,os.geteuid())
    backend.save_policy.side_effect = lambda a,i,p,e,h: store._save_at(fd,a,i,p,e,h,os.geteuid())
    observe = Mock(return_value={"active":False})

    def call(action, **fields):
        return helper.execute(AGENT, INSTANCE, {**BASE,"action":action,**fields},
                              store=backend, admission=admission, observe=observe)
    try:
        yield call, backend, observe, events, private, fd
    finally:
        os.close(fd)


def proposal(holds=()):
    return {"instance_id":INSTANCE,"policy":{k:{"days":d,"count":c}
             for k,(d,c) in store.DEFAULT_RETENTION.items()},
             "investigation_holds":sorted(holds),"administrative_logs_protected":True}


def save_args(value, expected="absent"):
    return {"proposal":value,"proposal_sha256":store.proposal_hash(value),
            "expected":expected,"confirm":INSTANCE}


def test_show_save_cas_and_holds(fixture):
    call, backend, observe, events, private, _ = fixture
    assert call("show")["proposal_sha256"] == "absent"
    assert not list(private.iterdir())
    value=proposal(["held.RPT"])
    saved=call("save",**save_args(value))
    assert saved["execution_authorized"] is False and saved["policy_persisted"] is True
    revision=saved["proposal_sha256"]
    assert events == ["locked","unlocked"]
    path=next(private.iterdir())
    assert path.stat().st_mode & 0o777 == 0o600
    assert call("show")["policy"] == saved["policy"]
    with pytest.raises(ValueError,match="revision changed"):
        call("save",**save_args(value))
    with pytest.raises(ValueError,match="holds cannot be removed"):
        call("save",**save_args(proposal(),revision))
    assert call("show")["proposal_sha256"] == revision
    assert call("audit-show")["audit"] is None


def test_audit_read_no_rewrite(fixture,tmp_path):
    import time
    call,_,_,_,private,fd=fixture
    game=tmp_path/"game"
    (game/"profiles").mkdir(parents=True)
    call("save",**save_args(proposal()))
    record=store._audit_at(fd,AGENT,INSTANCE,game,time.time_ns(),os.geteuid())
    before={p.name:(p.stat().st_ino,p.stat().st_mtime_ns,p.read_bytes()) for p in private.iterdir()}
    receipt=call("audit-show")
    assert receipt["audit_matches_observed_policy"] is True
    assert receipt["audit"]["receipt_sha256"] == record["receipt_sha256"]
    assert before=={p.name:(p.stat().st_ino,p.stat().st_mtime_ns,p.read_bytes()) for p in private.iterdir()}


@pytest.mark.parametrize("change", [
    {"agent_id":"foreign"}, {"instance_id":"foreign"}, {"schema_version":True},
    {"action":"delete"}, {"path":"/etc/passwd"}, {"request_id":"../bad"},
    {"execution_authorized":True}, {"action":[]},
])
def test_reject_unbound_or_unknown_requests(fixture,change):
    call,backend,_,events,private,_=fixture
    request={**BASE,"action":"show",**change}
    with pytest.raises((ValueError,PermissionError)):
        helper.execute(AGENT,INSTANCE,request,store=backend,admission=Mock(),observe=Mock())
    assert not backend.mock_calls and not events and not list(private.iterdir())


@pytest.mark.parametrize("active",[True,None])
def test_save_refuses_hold(fixture,active):
    call,backend,observe,events,private,_=fixture
    observe.return_value={"active":active}
    with pytest.raises(RuntimeError,match="maintenance hold"):
        call("save",**save_args(proposal()))
    backend.save_policy.assert_not_called()
    assert events==["locked","unlocked"] and not list(private.iterdir())


@pytest.mark.parametrize("raw",[b'{"a":1,"a":2}',b'{"x":NaN}',b'{"x":Infinity}',b'\xff',b'x'*131073])
def test_bounded_strict_json(raw):
    with pytest.raises(ValueError):
        helper.parse_request(raw)


def test_live_entrypoint_not_allowed_from_checkout():
    with pytest.raises(PermissionError):
        helper._load_bundle()
