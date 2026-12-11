"""Real socketpair request/response and enrollment fixtures; no live root transport."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import sys
import threading
from unittest.mock import Mock
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"agents/linux/runtime"))
try:
    import dayz_log_policy_helper as helper
    import dayz_log_policy_transport as client
    import dayz_log_policy_store as store
finally:
    sys.path.pop(0)

AGENT, INSTANCE = "agent-a", "dayz-a"
REQUEST = {"schema_version":1,"agent_id":AGENT,"instance_id":INSTANCE,
           "request_id":"req-a","action":"show"}


def enrollment(uid, actions=("show",)):
    return {"schema_version":1,"peers":{str(uid):{"agent_id":AGENT,
            "instances":{INSTANCE:list(actions)}}}}


def exchange(request, config, backend, *, observe=lambda:{"active":False}):
    @contextmanager
    def admission(*,provision):
        assert provision is False
        yield
    a,b=socket.socketpair()
    errors=[]
    def serve():
        with b:
            try:
                helper.serve_peer(b,enrollment=config,store=backend,admission=admission,observe=observe)
            except Exception as exc:
                errors.append(exc)
    thread=threading.Thread(target=serve)
    thread.start()
    try:
        with a:
            result=client._exchange(a,request)
        return result,errors
    finally:
        thread.join(6)
        assert not thread.is_alive()


def test_real_peercred_roundtrip(tmp_path):
    assert os.geteuid()!=0
    backend=Mock()
    backend.load_policy.return_value=None
    result,errors=exchange(REQUEST,enrollment(os.geteuid()),backend)
    assert not errors and result["proposal_sha256"]=="absent"
    backend.load_policy.assert_called_once_with(AGENT,INSTANCE)


@pytest.mark.parametrize("change,actions",[
    ({"agent_id":"other"},("show",)), ({"instance_id":"other"},("show",)),
    ({"action":"delete"},("show",)), ({"action":"save"},("show",)),
    ({"path":"/etc/passwd"},("show",)),
])
def test_peer_cannot_extend_scope(change,actions):
    backend=Mock()
    with pytest.raises(RuntimeError,match="refused"):
        exchange({**REQUEST,**change},enrollment(os.geteuid(),actions),backend)
    assert not backend.mock_calls


def test_wrong_uid_refused():
    backend=Mock()
    with pytest.raises(RuntimeError,match="refused"):
        exchange(REQUEST,enrollment(os.geteuid()+1),backend)
    assert not backend.mock_calls


def test_real_store_save_roundtrip(tmp_path):
    private=tmp_path/"store";private.mkdir(mode=0o700)
    fd=os.open(private,store._FLAGS)
    backend=Mock()
    backend._validate_proposal.side_effect=store._validate_proposal
    backend.proposal_hash.side_effect=store.proposal_hash
    backend.save_policy.side_effect=lambda a,i,p,e,h:store._save_at(fd,a,i,p,e,h,os.geteuid())
    value={"instance_id":INSTANCE,"policy":{k:{"days":d,"count":c}
           for k,(d,c) in store.DEFAULT_RETENTION.items()},
           "investigation_holds":["held.RPT"],"administrative_logs_protected":True}
    req={**REQUEST,"action":"save","proposal":value,"proposal_sha256":store.proposal_hash(value),
         "expected":"absent","confirm":INSTANCE}
    try:
        result,errors=exchange(req,enrollment(os.geteuid(),("save",)),backend)
        assert not errors and result["policy_persisted"] is True
        assert result["execution_authorized"] is False
        assert store._read_at(fd,AGENT,INSTANCE,os.geteuid())["proposal"]==value
    finally:
        os.close(fd)


def test_unbound_response_rejected():
    a,b=socket.socketpair()
    def fake():
        with b:
            while b.recv(4096):pass
            b.sendall(b'{"schema_version":1,"mode":"dry_run","execution_authorized":false,"request_id":"foreign"}')
    thread=threading.Thread(target=fake);thread.start()
    try:
        with a,pytest.raises(ValueError,match="uncorrelated"):
            client._exchange(a,REQUEST)
    finally:
        thread.join(6)
