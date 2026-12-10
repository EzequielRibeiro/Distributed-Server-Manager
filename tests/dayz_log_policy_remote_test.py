"""Administrative policy bridge; real store in a fixture, no live root helper."""
from contextlib import contextmanager
from datetime import datetime,timezone,timedelta
from pathlib import Path
import os,sys
from unittest.mock import Mock
import pytest
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"dashboard"),str(ROOT/"agents/linux/runtime")]
try:
    from admin_dayz_log_policy import prepare_proposal,queue_policy,policy_status
    from dayz_log_policy_remote import handle_policy
    import dayz_log_policy_helper as helper
    import dayz_log_policy_store as store
finally:
    del sys.path[:2]
ID="fixture";AGENT="agent-a";OID="dayz-op-"+"a"*32;ADMIN={"role":"admin","username":"tester"}


@pytest.fixture
def fixture(tmp_path):
    root=tmp_path/"store";root.mkdir(mode=0o700);fd=os.open(root,store._FLAGS)
    record={"instance_id":ID,"agent_id":AGENT,"game_id":"dayz"}
    repo=Mock(instance_context=Mock(return_value=record))
    ops=Mock(enqueue=Mock(return_value={"operation_id":OID,"status":"queued"}))
    backend=Mock()
    backend.load_policy.side_effect=lambda a,i:store._read_at(fd,a,i,os.geteuid())
    backend.load_audit.return_value=None
    backend._validate_proposal.side_effect=store._validate_proposal
    backend.proposal_hash.side_effect=store.proposal_hash
    backend.save_policy.side_effect=lambda a,i,p,e,h:store._save_at(fd,a,i,p,e,h,os.geteuid())
    @contextmanager
    def admission(*,provision):
        assert provision is False
        yield
    def send(req):
        return helper.execute(AGENT,ID,req,store=backend,admission=admission,observe=lambda:{"active":False})
    def roundtrip(payload):
        queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=payload)
        command={**ops.enqueue.call_args.kwargs,"operation_id":OID,"scheduled_at":datetime.now(timezone.utc).isoformat()}
        report=handle_policy({"agent_id":AGENT},record,ID,command,send=send)
        ops.snapshot.return_value={**command,"status":"completed","result":{"operation_id":OID,
              "instance_id":ID,"action":command["action"],"result":report}}
        return policy_status(user=ADMIN,repo=repo,operations=ops,instance_id=ID,action=payload["action"],operation_id=OID)
    try:yield repo,ops,record,backend,send,roundtrip
    finally:os.close(fd)


def test_show_save_audit_roundtrip(fixture):
    repo,ops,record,backend,send,roundtrip=fixture
    assert roundtrip({"action":"show","instance_id":ID})["proposal_sha256"]=="absent"
    checked=prepare_proposal(user=ADMIN,repo=repo,instance_id=ID)
    payload={k:checked["proposal"][k] for k in ("instance_id","policy","investigation_holds")}
    saved=roundtrip({**payload,"action":"save","expected":"absent","confirm":ID,
                     "proposal_sha256":checked["proposal_sha256"]})
    assert saved["policy_persisted"] is True and saved["execution_authorized"] is False
    assert roundtrip({"action":"show","instance_id":ID})["policy"]==saved["policy"]
    assert roundtrip({"action":"audit-show","instance_id":ID})["audit"] is None


@pytest.mark.parametrize("role",["customer","controller",None])
def test_admin_boundary(fixture,role):
    repo,ops,*_=fixture
    with pytest.raises(PermissionError):
        queue_policy(user={"role":role},repo=repo,operations=ops,instance_id=ID,payload={"action":"show","instance_id":ID})
    with pytest.raises(PermissionError):
        policy_status(user={"role":role},repo=repo,operations=ops,instance_id=ID,action="show")
    ops.enqueue.assert_not_called()
    ops.snapshot.assert_not_called()


def test_expired_save_not_sent(fixture):
    repo,ops,record,backend,send,_=fixture
    checked=prepare_proposal(user=ADMIN,repo=repo,instance_id=ID)
    payload={k:checked["proposal"][k] for k in ("instance_id","policy","investigation_holds")}
    queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload={**payload,"action":"save",
        "expected":"absent","confirm":ID,"proposal_sha256":checked["proposal_sha256"]})
    command={**ops.enqueue.call_args.kwargs,"operation_id":OID,
             "scheduled_at":(datetime.now(timezone.utc)-timedelta(seconds=301)).isoformat()}
    sender=Mock()
    with pytest.raises(ValueError,match="expired"):
        handle_policy({"agent_id":AGENT},record,ID,command,send=sender)
    sender.assert_not_called()


def test_tampered_receipt_rejected(fixture):
    repo,ops,_,_,_,roundtrip=fixture
    roundtrip({"action":"show","instance_id":ID})
    ops.snapshot.return_value["result"]["result"]["request_id"]="foreign"
    with pytest.raises(ValueError,match="uncorrelated"):
        policy_status(user=ADMIN,repo=repo,operations=ops,instance_id=ID,action="show",operation_id=OID)
