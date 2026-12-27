"""Administrative policy bridge; real store in a fixture, no live root helper."""
from contextlib import contextmanager
from datetime import datetime,timezone,timedelta
from pathlib import Path
import os,sys,re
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
CAP={"dayz_log_policy_contract":1}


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



def test_sql_policy_queue(fixture):
    import sqlite3
    sys.path[:0]=[str(ROOT/"database"),str(ROOT)]
    try:
        from dayz_management_repository import DayZManagementRepository,DayZOperationConflict
        from dayz_management_schema import dayz_management_ddl
    finally:
        del sys.path[:2]
    db=sqlite3.connect(":memory:");db.row_factory=sqlite3.Row
    db.executescript("CREATE TABLE agents(id TEXT PRIMARY KEY,status TEXT);"
                     "CREATE TABLE instances(id TEXT PRIMARY KEY,agent_id TEXT,game_id TEXT);"
                     "INSERT INTO agents VALUES ('agent-a','active'),('agent-b','active');"
                     "INSERT INTO instances VALUES ('fixture','agent-a','dayz');"
                     "CREATE TABLE agent_runtime_inventory(agent_id TEXT PRIMARY KEY,capabilities_json TEXT);"
                     +dayz_management_ddl("sqlite"))
    db.commit()
    class Backend:
        name="sqlite"
        @contextmanager
        def connect(self):yield db
        @contextmanager
        def transaction(self):
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
    repo,_,record,_,send,_=fixture
    ops=DayZManagementRepository(Backend())
    try:
        show={"action":"show","instance_id":ID}
        import json
        with pytest.raises(ValueError,match="contract v1"):
            queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=show)
        for bad in ({}, {"dayz_log_policy_contract":True}, {"dayz_log_policy_contract":"1"}, {"dayz_log_policy_contract":2}):
            db.execute("INSERT OR REPLACE INTO agent_runtime_inventory VALUES (?,?)",(AGENT,json.dumps(bad)));db.commit()
            with pytest.raises(ValueError,match="contract v1"):
                queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=show)
        db.executemany("INSERT OR REPLACE INTO agent_runtime_inventory VALUES (?,?)",
                       [(a,json.dumps(CAP)) for a in (AGENT,"agent-b")]);db.commit()
        oid=queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=show)["operation_id"]
        assert queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=show)["operation_id"]==oid
        assert ops.list_for_instance(ID)==[]
        assert ops.command_for_agent("agent-b") is None
        normal=ops.enqueue(agent_id=AGENT,instance_id=ID,action="discover_missions")
        assert ops.command_for_agent(AGENT)["operation_id"]==normal["operation_id"]
        ops.apply_result(AGENT,{"operation_id":normal["operation_id"],"instance_id":ID,"status":"completed","action":"discover_missions"})
        # Current heartbeat capability, not cached inventory, controls delivery.
        for cap in (None,{},{"dayz_log_policy_contract":True},{"dayz_log_policy_contract":"1"},{"dayz_log_policy_contract":2}):
            assert ops.command_for_agent(AGENT,capabilities=cap) is None
            assert ops.snapshot(oid)["status"]=="queued"
        command=ops.command_for_agent(AGENT,capabilities=CAP)
        assert command["operation_id"]==oid
        report={"operation_id":oid,"instance_id":ID,"action":command["action"],"status":"completed",
                "result":handle_policy({"agent_id":AGENT},record,ID,command,send=send)}
        with pytest.raises(PermissionError):ops.apply_result("agent-b",report)
        with pytest.raises(ValueError):ops.apply_result(AGENT,{**report,"action":"wipe"})
        ops.apply_result(AGENT,report)
        result=policy_status(user=ADMIN,repo=repo,operations=ops,instance_id=ID,action="show")
        assert result["proposal_sha256"]=="absent"
        assert len(ops.list_for_instance(ID))==1
        checked=prepare_proposal(user=ADMIN,repo=repo,instance_id=ID)
        payload={k:checked["proposal"][k] for k in ("instance_id","policy","investigation_holds")}
        save={**payload,"action":"save","expected":"absent","confirm":ID,"proposal_sha256":checked["proposal_sha256"]}
        sid=queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=save)["operation_id"]
        ops.mark_delivered(sid)
        db.execute("UPDATE dayz_operations SET created_at=? WHERE operation_id=?",("2020-01-01T00:00:00Z",sid));db.commit()
        assert ops.command_for_agent(AGENT) is None
        assert ops.snapshot(sid)["status"]=="delivered"
        assert ops.command_for_agent(AGENT,capabilities=CAP)["operation_id"]==sid
        assert ops.snapshot(sid)["status"]=="delivered"
        assert queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=save)["operation_id"]==sid
        with pytest.raises(DayZOperationConflict):
            queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload={**save,"expected":"b"*64})

        # A read-only operation on an offline Agent can expire and be requested
        # again. Polling must never expire an unconfirmed save.
        audit={"action":"audit-show","instance_id":ID}
        aid=queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=audit)["operation_id"]
        ops.mark_delivered(aid)
        db.execute("UPDATE dayz_operations SET created_at=? WHERE operation_id=?",("2020-01-01T00:00:00Z",aid));db.commit()
        assert policy_status(user=ADMIN,repo=repo,operations=ops,instance_id=ID,action="audit-show",operation_id=aid)["status"]=="failed"
        assert ops.snapshot(aid)["last_error"]=="policy_read_expired"
        assert ops.snapshot(sid)["status"]=="delivered"
        aid2=queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=audit)["operation_id"]
        assert aid2!=aid
        # Reassignment invalidates old reads and suppresses further delivery
        # of old saves; do not report an uncertain write as a failed write.
        ops.mark_delivered(aid2)
        db.execute("UPDATE instances SET agent_id='agent-b' WHERE id=?",(ID,));db.commit()
        record["agent_id"]="agent-b"
        assert ops.command_for_agent(AGENT) is None
        assert ops.snapshot(aid2)["last_error"]=="policy_read_reassigned"
        assert ops.snapshot(sid)["status"]=="delivered"
        aid3=queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=audit)["operation_id"]
        assert aid3!=aid2
        assert ops.command_for_agent("agent-b",capabilities=CAP)["operation_id"]==aid3
        with pytest.raises(DayZOperationConflict,match="reconciliation"):
            queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=save)
        with pytest.raises(PermissionError):
            policy_status(user=ADMIN,repo=repo,operations=ops,instance_id=ID,action="save",operation_id=sid)
        # A late old read receipt cannot resurrect a retired operation.
        ops.apply_result(AGENT,{"operation_id":aid2,"instance_id":ID,
              "action":"log_policy_audit_show","status":"completed"})
        assert ops.snapshot(aid2)["status"]=="failed"
    finally:db.close()


def test_policy_controls_and_customer_boundary():
    html=(ROOT/"dashboard/web/controller-instance.html").read_text()
    routes=(ROOT/"dashboard/server_part14.py").read_text()
    asset=re.search(r'"/controller-instance-core\.js": legacy\.WEB_DIR / "([^"]+)"',routes).group(1)
    js=(ROOT/"dashboard/web"/asset).read_text()
    customer=(ROOT/"dashboard/customer_dayz_http.py").read_text()
    assert 'id="log-store-save" type="button" class="btn primary" disabled' in html
    assert 'storeShowVerified=false' in js and 'window.confirm(' in js
    assert 'current.get("action") in {"log_policy_show","log_policy_save","log_policy_audit_show"}' in customer


def test_heartbeat_negotiates_live_contract_and_accepts_old_receipt(monkeypatch):
    import sys
    monkeypatch.syspath_prepend(str(ROOT/"database"))
    monkeypatch.syspath_prepend(str(ROOT/"dashboard"))
    import agent_heartbeat_api as heartbeat
    ops=Mock()
    ops.command_for_agent.return_value=None
    ops.apply_result.return_value={"status":"completed"}
    monkeypatch.setattr(heartbeat,"DayZManagementRepository",lambda backend:ops)
    report={"operation_id":OID,"status":"completed"}
    assert heartbeat._dayz_operation_exchange(AGENT,{"dayz_operation_result":report},backend=None)==(None,{"status":"completed"})
    ops.apply_result.assert_called_once_with(AGENT,report)
    ops.command_for_agent.assert_called_once_with(AGENT,capabilities=None)
    ops.reset_mock()
    ops.command_for_agent.return_value={"operation_id":OID}
    assert heartbeat._dayz_operation_exchange(AGENT,{"capabilities":CAP},backend=None)[0]=={"operation_id":OID}
    ops.command_for_agent.assert_called_once_with(AGENT,capabilities=CAP)
    ops.mark_delivered.assert_called_once_with(OID)
    ops.reset_mock()
    heartbeat._dayz_operation_exchange(AGENT,{"capabilities":CAP,"dayz_operation_result":report},backend=None,deliver_commands=False)
    ops.command_for_agent.assert_not_called()
    ops.apply_result.assert_called_once_with(AGENT,report)


def test_hybrid_negotiates_embedded_contract_without_helper(monkeypatch):
    import sys
    from types import ModuleType
    monkeypatch.syspath_prepend(str(ROOT/"database"))
    monkeypatch.syspath_prepend(str(ROOT/"dashboard"))
    monkeypatch.syspath_prepend(str(ROOT/"dashboard/workers"))
    import hybrid_agent_worker as worker
    import dayz_operation_client
    monkeypatch.setattr(dayz_operation_client,"read_result",lambda **kwargs:None)
    ops=Mock()
    ops.command_for_agent.return_value=None
    monkeypatch.setattr(worker,"DayZManagementRepository",lambda backend:ops)
    assert worker.process_hybrid_dayz_operation_cycle(None,ROOT,AGENT)=={"status":"idle"}
    ops.command_for_agent.assert_called_once_with(AGENT,capabilities=CAP)
    ops.mark_delivered.assert_not_called()
    ops.reset_mock()
    # A legacy embedded runtime has no protocol marker.
    monkeypatch.setitem(sys.modules,"dayz_log_policy_remote",ModuleType("dayz_log_policy_remote"))
    assert worker.process_hybrid_dayz_operation_cycle(None,ROOT,AGENT)=={"status":"idle"}
    ops.command_for_agent.assert_called_once_with(AGENT,capabilities={})
    ops.mark_delivered.assert_not_called()


@pytest.mark.parametrize("receipt_mode",["lost","failed","malformed","late_valid"])
def test_uncertain_save_reconciliation(fixture,monkeypatch,receipt_mode):
    import json,sqlite3
    monkeypatch.syspath_prepend(str(ROOT/"database"))
    monkeypatch.syspath_prepend(str(ROOT))
    from dayz_management_repository import DayZManagementRepository,DayZOperationConflict
    from dayz_management_schema import dayz_management_ddl
    db=sqlite3.connect(":memory:");db.row_factory=sqlite3.Row
    db.executescript("CREATE TABLE agents(id TEXT PRIMARY KEY,status TEXT);"
                     "CREATE TABLE instances(id TEXT PRIMARY KEY,agent_id TEXT,game_id TEXT);"
                     "CREATE TABLE agent_runtime_inventory(agent_id TEXT PRIMARY KEY,capabilities_json TEXT);"
                     "INSERT INTO agents VALUES ('agent-a','active'),('agent-b','active');"
                     "INSERT INTO instances VALUES ('fixture','agent-a','dayz');"+dayz_management_ddl("sqlite"))
    db.executemany("INSERT INTO agent_runtime_inventory VALUES (?,?)",[(a,json.dumps(CAP)) for a in (AGENT,"agent-b")]);db.commit()
    class Backend:
        name="sqlite"
        @contextmanager
        def connect(self):yield db
        @contextmanager
        def transaction(self):
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
    repo,_,record,_,send,_=fixture
    ops=DayZManagementRepository(Backend())
    def enqueue(body):return queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=body)["operation_id"]
    def status(action,oid):return policy_status(user=ADMIN,repo=repo,operations=ops,instance_id=ID,action=action,operation_id=oid)
    def report(command,body):return {"operation_id":command["operation_id"],"instance_id":ID,"action":command["action"],"status":"completed","result":body}
    def show():
        oid=enqueue({"action":"show","instance_id":ID})
        cmd=ops.command_for_agent(AGENT,capabilities=CAP)
        assert cmd["operation_id"]==oid
        ops.mark_delivered(oid)
        ops.apply_result(AGENT,report(cmd,handle_policy({"agent_id":AGENT},record,ID,cmd,send=send)))
        return oid
    def reconcile(oid,confirm=ID,user=ADMIN):
        return queue_policy(user=user,repo=repo,operations=ops,instance_id=ID,payload={"action":"reconcile","instance_id":ID,"save_operation_id":sid,"show_operation_id":oid,"confirm":confirm})
    try:
        checked=prepare_proposal(user=ADMIN,repo=repo,instance_id=ID)
        proposal=checked["proposal"]
        save={k:proposal[k] for k in ("instance_id","policy","investigation_holds")}
        save.update(action="save",expected="absent",confirm=ID,proposal_sha256=checked["proposal_sha256"])
        sid=enqueue(save)
        cmd=ops.command_for_agent(AGENT,capabilities=CAP)
        assert cmd["operation_id"]==sid
        ops.mark_delivered(sid)
        # Simulate persistence followed by lost/failed/malformed transport receipt.
        actual=report(cmd,handle_policy({"agent_id":AGENT},record,ID,cmd,send=send))
        if receipt_mode!="lost":
            bad={**actual,"status":"failed","error":"simulated lost response"} if receipt_mode in {"failed","late_valid"} else {**actual,"result":{**actual["result"],"request_id":"foreign"}}
            ack=ops.apply_result(AGENT,bad)
            assert ack["receipt_acknowledged"] is True and ack["status"]=="failed"
            assert ops.snapshot(sid)["status"]=="delivered"
            assert status("save",sid)["reconciliation_required"] is True
            assert ops.command_for_agent(AGENT,capabilities=CAP) is None
        if receipt_mode=="late_valid":
            ops.apply_result(AGENT,actual)
            assert status("save",sid)["status"]=="completed"
            return
        early=show()
        with pytest.raises((ValueError,DayZOperationConflict)):reconcile(early)
        # Advance only the disposable database's scheduled timestamp; no host clock changes.
        old=(datetime.now(timezone.utc)-timedelta(seconds=400)).isoformat()
        db.execute("UPDATE dayz_operations SET scheduled_at=? WHERE operation_id=?",(old,sid))
        db.execute("UPDATE dayz_operations SET created_at=? WHERE operation_id=?",(old,early));db.commit()
        assert status("save",sid)["reconciliation_required"] is True
        assert ops.command_for_agent(AGENT,capabilities=CAP) is None
        with pytest.raises(DayZOperationConflict):enqueue({**save,"expected":"b"*64})
        with pytest.raises(ValueError):reconcile(early)
        fresh=show()
        with pytest.raises(PermissionError):reconcile(fresh,user={"role":"customer"})
        with pytest.raises(ValueError):reconcile(fresh,confirm="another")
        # A valid read of a different policy cannot authorize reconciliation.
        other=prepare_proposal(user=ADMIN,repo=repo,instance_id=ID,payload={"instance_id":ID,"policy":{**proposal["policy"],"log":{"days":8,"count":100}},"investigation_holds":[]})
        alternate=other["proposal_sha256"]
        row=ops.snapshot(fresh);body=row["result"]
        body["result"]["proposal_sha256"]=alternate
        body["result"]["policy"]["proposal_sha256"]=alternate
        body["result"]["policy"]["proposal"]=other["proposal"]
        db.execute("UPDATE dayz_operations SET result_json=? WHERE operation_id=?",(json.dumps(body),fresh));db.commit()
        with pytest.raises(DayZOperationConflict,match="desired revision"):reconcile(fresh)
        assert ops.snapshot(sid)["status"]=="delivered"
        # A prior Agent observation cannot clear a pending write after reassignment.
        db.execute("UPDATE instances SET agent_id='agent-b' WHERE id=?",(ID,));db.commit();record["agent_id"]="agent-b"
        with pytest.raises(PermissionError):reconcile(fresh)
        db.execute("UPDATE instances SET agent_id=? WHERE id=?",(AGENT,ID));db.commit();record["agent_id"]=AGENT
        fresh=show()
        evidence=reconcile(fresh)
        assert evidence["status"]=="reconciled" and evidence["original_save_confirmed"] is False
        assert evidence["observed_proposal_sha256"]==save["proposal_sha256"]
        assert evidence["execution_authorized"] is False
        assert ops.snapshot(sid)["status"]=="reconciled"
        assert status("save",sid)["status"]=="reconciled"
        assert reconcile(fresh)==evidence
        # Late original success acknowledges transport without rewriting history.
        assert ops.apply_result(AGENT,actual)["persisted_status"]=="reconciled"
        assert ops.snapshot(sid)["result"]==evidence
        assert enqueue({**save,"expected":save["proposal_sha256"]})!=sid
    finally:db.close()


def test_policy_delivery_revalidates_assignment_and_deadline(fixture,monkeypatch):
    import json,sqlite3
    monkeypatch.syspath_prepend(str(ROOT/"database"))
    monkeypatch.syspath_prepend(str(ROOT))
    from dayz_management_repository import DayZManagementRepository
    from dayz_management_schema import dayz_management_ddl
    db=sqlite3.connect(":memory:");db.row_factory=sqlite3.Row
    db.executescript("CREATE TABLE agents(id TEXT PRIMARY KEY,status TEXT);"
                     "CREATE TABLE instances(id TEXT PRIMARY KEY,agent_id TEXT,game_id TEXT);"
                     "CREATE TABLE agent_runtime_inventory(agent_id TEXT PRIMARY KEY,capabilities_json TEXT);"
                     "INSERT INTO agents VALUES ('agent-a','active'),('agent-b','active');"
                     "INSERT INTO instances VALUES ('fixture','agent-a','dayz');"+dayz_management_ddl("sqlite"))
    db.execute("INSERT INTO agent_runtime_inventory VALUES (?,?)",(AGENT,json.dumps(CAP)));db.commit()
    class Backend:
        name="sqlite"
        @contextmanager
        def connect(self):yield db
        @contextmanager
        def transaction(self):
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
    repo,_,record,_,send,_=fixture
    ops=DayZManagementRepository(Backend())
    try:
        show=queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload={"action":"show","instance_id":ID})["operation_id"]
        assert ops.command_for_agent(AGENT,capabilities=CAP)["operation_id"]==show
        db.execute("UPDATE instances SET agent_id='agent-b' WHERE id=?",(ID,));db.commit()
        assert ops.mark_delivered(show) is None
        assert ops.snapshot(show)["status"]=="queued"
        db.execute("UPDATE instances SET agent_id=? WHERE id=?",(AGENT,ID));db.commit()
        db.execute("UPDATE dayz_operations SET created_at='2020-01-01T00:00:00Z' WHERE operation_id=?",(show,));db.commit()
        assert ops.mark_delivered(show) is None
        checked=prepare_proposal(user=ADMIN,repo=repo,instance_id=ID)
        payload={k:checked["proposal"][k] for k in ("instance_id","policy","investigation_holds")}
        sid=queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload={**payload,"action":"save","expected":"absent","confirm":ID,"proposal_sha256":checked["proposal_sha256"]})["operation_id"]
        assert ops.command_for_agent(AGENT,capabilities=CAP)["operation_id"]==sid
        db.execute("UPDATE dayz_operations SET scheduled_at='2020-01-01T00:00:00Z' WHERE operation_id=?",(sid,));db.commit()
        assert ops.mark_delivered(sid) is None
        assert ops.snapshot(sid)["status"]=="queued"
    finally:db.close()


def test_heartbeat_does_not_send_retired_policy(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT/"database"))
    monkeypatch.syspath_prepend(str(ROOT/"dashboard"))
    import agent_heartbeat_api as heartbeat
    ops=Mock()
    ops.command_for_agent.return_value={"operation_id":OID,"action":"log_policy_save"}
    ops.mark_delivered.return_value=None
    monkeypatch.setattr(heartbeat,"DayZManagementRepository",lambda backend:ops)
    assert heartbeat._dayz_operation_exchange(AGENT,{"capabilities":CAP},backend=None)==(None,None)


def test_hybrid_flushes_policy_receipt_without_redispatch(monkeypatch,tmp_path):
    monkeypatch.syspath_prepend(str(ROOT/"database"))
    monkeypatch.syspath_prepend(str(ROOT/"dashboard"))
    monkeypatch.syspath_prepend(str(ROOT/"dashboard/workers"))
    import hybrid_agent_worker as worker
    import dayz_operation_client as client
    monkeypatch.setattr(client,"RESULT_DIR",tmp_path/"outbox")
    monkeypatch.setattr(client,"HISTORY_DIR",tmp_path/"history")
    report={"operation_id":OID,"instance_id":ID,"action":"log_policy_save","status":"completed","result":{}}
    client._write(client._result(OID),report)
    client._write(client._history(OID),report)
    ops=Mock()
    ops.command_for_agent.return_value=None
    ops.apply_result.return_value={"status":"completed"}
    monkeypatch.setattr(worker,"DayZManagementRepository",lambda backend:ops)
    monkeypatch.setattr(client,"handle_command",Mock(side_effect=AssertionError("must not redispatch")))
    assert worker.process_hybrid_dayz_operation_cycle(None,ROOT,AGENT)=={"status":"idle"}
    ops.apply_result.assert_called_once_with(AGENT,report)
    assert not client._result(OID).exists() and client._history(OID).exists()
    client.handle_command.assert_not_called()


@pytest.mark.parametrize("transport",["standalone","hybrid"])
def test_policy_integration_full_queue_and_outbox(transport,fixture,monkeypatch,tmp_path):
    import json,sqlite3
    monkeypatch.syspath_prepend(str(ROOT/"database"))
    monkeypatch.syspath_prepend(str(ROOT/"dashboard"))
    monkeypatch.syspath_prepend(str(ROOT/"dashboard/workers"))
    from dayz_management_repository import DayZManagementRepository
    from dayz_management_schema import dayz_management_ddl
    import dayz_operation_client as client
    import dayz_log_policy_remote as remote
    import agent_heartbeat_api as heartbeat
    import hybrid_agent_worker as worker
    db=sqlite3.connect(":memory:");db.row_factory=sqlite3.Row
    db.executescript("CREATE TABLE agents(id TEXT PRIMARY KEY,status TEXT);"
                     "CREATE TABLE instances(id TEXT PRIMARY KEY,agent_id TEXT,game_id TEXT);"
                     "CREATE TABLE agent_runtime_inventory(agent_id TEXT PRIMARY KEY,capabilities_json TEXT);"
                     "INSERT INTO agents VALUES ('agent-a','active');"
                     "INSERT INTO instances VALUES ('fixture','agent-a','dayz');"+dayz_management_ddl("sqlite"))
    db.execute("INSERT INTO agent_runtime_inventory VALUES (?,?)",(AGENT,json.dumps(CAP)));db.commit()
    class Backend:
        name="sqlite"
        def initialize(self):pass
        @contextmanager
        def connect(self):yield db
        @contextmanager
        def transaction(self):
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
    backend=Backend();ops=DayZManagementRepository(backend)
    repo,_,record,_,send,_=fixture
    monkeypatch.setattr(client,"RESULT_DIR",tmp_path/"outbox")
    monkeypatch.setattr(client,"HISTORY_DIR",tmp_path/"history")
    monkeypatch.setattr(client,"get_instance",lambda iid:record)
    monkeypatch.setattr(remote,"request_policy",send)
    monkeypatch.setattr(worker,"_hybrid_agent_config",lambda *a,**k:{"agent_id":AGENT})
    def enqueue(body):return queue_policy(user=ADMIN,repo=repo,operations=ops,instance_id=ID,payload=body)["operation_id"]
    def cycle(oid):
        if transport=="hybrid":
            result=worker.process_hybrid_dayz_operation_cycle(backend,ROOT,AGENT)
            assert result["operation_id"]==oid and result["status"]=="completed"
        else:
            command,_=heartbeat._dayz_operation_exchange(AGENT,{"capabilities":CAP},backend=backend)
            assert command["operation_id"]==oid
            result=client.handle_command({"agent_id":AGENT},command)
            assert result["status"]=="completed"
            _,ack=heartbeat._dayz_operation_exchange(AGENT,{"dayz_operation_result":client.read_result()},backend=backend,deliver_commands=False)
            assert ack["status"]=="completed"
            client.clear_result(oid)
        assert client._history(oid).exists() and not client._result(oid).exists()
        assert ops.snapshot(oid)["status"]=="completed"
    try:
        oid=enqueue({"action":"show","instance_id":ID});cycle(oid)
        assert policy_status(user=ADMIN,repo=repo,operations=ops,instance_id=ID,action="show",operation_id=oid)["proposal_sha256"]=="absent"
        proposal=prepare_proposal(user=ADMIN,repo=repo,instance_id=ID)
        body={k:proposal["proposal"][k] for k in ("instance_id","policy","investigation_holds")}
        sid=enqueue({**body,"action":"save","expected":"absent","confirm":ID,"proposal_sha256":proposal["proposal_sha256"]})
        # Simulate a crash or failed acknowledgement after the actual handler
        # persisted its receipt, then advance the delivery deadline in SQLite.
        command=ops.command_for_agent(AGENT,capabilities=CAP);assert command["operation_id"]==sid
        ops.mark_delivered(sid)
        assert client.handle_command({"agent_id":AGENT},command)["status"]=="completed"
        db.execute("UPDATE dayz_operations SET scheduled_at='2020-01-01T00:00:00Z' WHERE operation_id=?",(sid,));db.commit()
        assert ops.command_for_agent(AGENT,capabilities=CAP) is None
        if transport=="hybrid":
            assert worker.process_hybrid_dayz_operation_cycle(backend,ROOT,AGENT)=={"status":"idle"}
        else:
            _,ack=heartbeat._dayz_operation_exchange(AGENT,{"dayz_operation_result":client.read_result()},backend=backend,deliver_commands=False)
            assert ack["status"]=="completed"
            client.clear_result(sid)
        assert ops.snapshot(sid)["status"]=="completed"
        assert not client._result(sid).exists() and client._history(sid).exists()
        saved=policy_status(user=ADMIN,repo=repo,operations=ops,instance_id=ID,action="save",operation_id=sid)
        assert saved["proposal_sha256"]==proposal["proposal_sha256"] and saved["execution_authorized"] is False
        aid=enqueue({"action":"audit-show","instance_id":ID});cycle(aid)
        assert policy_status(user=ADMIN,repo=repo,operations=ops,instance_id=ID,action="audit-show",operation_id=aid)["audit"] is None
    finally:db.close()
