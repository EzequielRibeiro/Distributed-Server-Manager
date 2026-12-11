#!/usr/bin/env python3
"""Controller-side DayZ map discovery/change and wipe operation queue."""
from __future__ import annotations
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
import json,uuid
from typing import Any,Iterator
from alert_repository import AlertSession,dialect_for_backend
from backend import DatabaseBackend
from core.agent_health import utc_timestamp

ADMIN_PREVIEW_ACTION="log_retention_preview"
ADMIN_POLICY_ACTIONS={"log_policy_show","log_policy_save","log_policy_audit_show"}
ADMIN_ACTIONS=ADMIN_POLICY_ACTIONS|{ADMIN_PREVIEW_ACTION}
PREVIEW_TTL_SECONDS=300
POLICY_READ_ACTIONS={"log_policy_show","log_policy_audit_show"}
_POLICY_READ_SQL="('log_policy_show','log_policy_audit_show')"
_CURRENT_ASSIGNMENT_SQL="EXISTS (SELECT 1 FROM instances i WHERE i.id=dayz_operations.instance_id AND i.agent_id=dayz_operations.agent_id AND LOWER(i.game_id)='dayz')"


def supports_policy_contract(capabilities):
    return (isinstance(capabilities,dict)
            and type(capabilities.get("dayz_log_policy_contract")) is int
            and capabilities["dayz_log_policy_contract"] == 1)


def _preview_cutoff():
    return (datetime.now(timezone.utc)-timedelta(seconds=PREVIEW_TTL_SECONDS)).isoformat().replace("+00:00","Z")
VALID_ACTIONS={"discover_missions","change_mission","wipe","apply_battleye_directory"}|ADMIN_ACTIONS
ACTIVE_STATES={"queued","delivered"}
FINAL_STATES={"completed","failed","canceled"}
MUTATING_ACTIONS={"change_mission","wipe","apply_battleye_directory"}

def _stamp(value: Any|None=None)->str:
    if value in {None,""}:dt=datetime.now(timezone.utc)
    elif isinstance(value,datetime):dt=value
    else:dt=datetime.fromisoformat(str(value).replace("Z","+00:00"))
    if dt.tzinfo is None:raise ValueError("scheduled_at must be timezone-aware")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00","Z")

class DayZOperationConflict(RuntimeError):pass

class DayZManagementRepository:
    def __init__(self,backend:DatabaseBackend):self.backend=backend;self.dialect=dialect_for_backend(backend)
    def initialize(self):return self.backend.initialize()
    @contextmanager
    def session(self,transaction:bool=False)->Iterator[AlertSession]:
        ctx=self.backend.transaction() if transaction else self.backend.connect()
        with ctx as connection:
            s=AlertSession(self.backend,connection)
            try:yield s
            finally:s.close()
    def _retire_policy_reads(self,s,*,scope_column,scope_value):
        # Read-only receipts may expire safely; never infer a failed write.
        if scope_column not in {"instance_id","agent_id"}:raise ValueError("invalid policy read scope")
        ph=self.dialect.placeholder;now=utc_timestamp()
        base=f" WHERE {scope_column}={ph} AND action IN {_POLICY_READ_SQL} AND status IN ('queued','delivered')"
        s.execute(f"UPDATE dayz_operations SET status='failed',last_error='policy_read_reassigned',completed_at={ph},updated_at={ph}"+base+" AND NOT "+_CURRENT_ASSIGNMENT_SQL,(now,now,scope_value))
        s.execute(f"UPDATE dayz_operations SET status='failed',last_error='policy_read_expired',completed_at={ph},updated_at={ph}"+base+f" AND created_at<={ph}",(now,now,scope_value,_preview_cutoff()))

    def _advertised_policy_contract(self,s,agent_id):
        ph=self.dialect.placeholder
        row=s.execute(f"SELECT capabilities_json FROM agent_runtime_inventory WHERE agent_id={ph}",(agent_id,)).fetchone()
        if row is None:return False
        raw=row["capabilities_json"]
        try:capabilities=raw if isinstance(raw,dict) else json.loads(raw or "{}")
        except (TypeError,ValueError):return False
        return supports_policy_contract(capabilities)

    def refresh_admin_policy_reads(self,instance_id):
        with self.session(transaction=True) as s:
            self._retire_policy_reads(s,scope_column="instance_id",scope_value=instance_id)

    def enqueue(self,*,agent_id:str,instance_id:str,action:str,payload:dict[str,Any]|None=None,scheduled_at:Any|None=None,requested_by:str|None=None)->dict[str,Any]:
        agent_id=str(agent_id or "").strip();instance_id=str(instance_id or "").strip();action=str(action or "").strip().lower()
        if not agent_id or not instance_id:raise ValueError("agent_id and instance_id are required")
        if action not in VALID_ACTIONS:raise ValueError("invalid DayZ operation")
        due=_stamp(scheduled_at);body=dict(payload or {});ph=self.dialect.placeholder
        with self.session(transaction=True) as s:
            agent=s.execute(f"SELECT status FROM agents WHERE id={ph}",(agent_id,)).fetchone()
            if agent is None or str(agent["status"] or "").lower()!="active":raise ValueError("Agent must be active")
            # SQLiteBackend transactions already acquire BEGIN IMMEDIATE.
            # On server databases lock the identity before checking or enqueuing previews.
            lock_suffix=" FOR UPDATE" if action in ADMIN_ACTIONS and self.dialect.name!="sqlite" else ""
            instance=s.execute(f"SELECT agent_id,game_id FROM instances WHERE id={ph}"+lock_suffix,(instance_id,)).fetchone()
            if instance is None:raise KeyError(instance_id)
            if str(instance["agent_id"] or "")!=agent_id:raise PermissionError("Instance belongs to another Agent")
            if str(instance["game_id"] or "").lower()!="dayz":raise ValueError("DayZ operation requires a DayZ instance")
            if action in ADMIN_POLICY_ACTIONS:
                self._retire_policy_reads(s,scope_column="instance_id",scope_value=instance_id)
                # Never expire a potentially committed write as a proven failure.
                pending=s.execute(f"SELECT * FROM dayz_operations WHERE instance_id={ph} AND action={ph} AND status IN ('queued','delivered') LIMIT 1"+lock_suffix,(instance_id,action)).fetchone()
                if pending is not None:
                    existing=dict(pending)
                    if existing["agent_id"]==agent_id and json.loads(existing["payload_json"])==body:
                        return {"operation_id":existing["operation_id"],"status":existing["status"]}
                    if existing["agent_id"]!=agent_id and action=="log_policy_save":
                        raise DayZOperationConflict("previous Agent policy save is unconfirmed; administrative reconciliation required")
                    raise DayZOperationConflict("a different policy operation is already pending")
                if not self._advertised_policy_contract(s,agent_id):
                    raise ValueError("Agent does not advertise DayZ log policy contract v1")
            if action == ADMIN_PREVIEW_ACTION:
                # Expire only read-only previews, never lifecycle operations.
                now=utc_timestamp()
                s.execute(f"UPDATE dayz_operations SET status='failed',last_error='preview_expired',completed_at={ph},updated_at={ph} WHERE instance_id={ph} AND action={ph} AND status IN ('queued','delivered') AND created_at<={ph}",(now,now,instance_id,action,_preview_cutoff()))
                pending=s.execute(f"SELECT * FROM dayz_operations WHERE instance_id={ph} AND action={ph} AND status IN ('queued','delivered') LIMIT 1"+lock_suffix,(instance_id,action)).fetchone()
                if pending is not None:
                    existing=dict(pending)
                    # Lost POST response can be retried without creating another command.
                    if existing["agent_id"]==agent_id and json.loads(existing["payload_json"])==body:
                        return {"operation_id":existing["operation_id"],"status":existing["status"]}
                    raise DayZOperationConflict("a different log preview is already pending")
            if action in MUTATING_ACTIONS:
                now=utc_timestamp();future=_stamp(due)>_stamp(now)
                timing="(status='delivered' OR (status='queued' AND scheduled_at<={0}))".format(ph)
                params:list[Any]=[instance_id,now]
                if future:
                    timing="status IN ('queued','delivered')"
                    params=[instance_id]
                active=s.execute("SELECT operation_id,action FROM dayz_operations "+f"WHERE instance_id={ph} AND action IN ('change_mission','wipe','apply_battleye_directory') AND {timing} ORDER BY scheduled_at,created_at LIMIT 1",tuple(params)).fetchone()
                if active is not None:raise DayZOperationConflict(f"DayZ operation already active: {active['action']} ({active['operation_id']})")
            operation_id="dayz-op-"+uuid.uuid4().hex;now=utc_timestamp()
            s.execute("INSERT INTO dayz_operations(operation_id,agent_id,instance_id,action,status,requested_by,scheduled_at,payload_json,created_at,updated_at) "+f"VALUES ({self.dialect.parameters(10)})",(operation_id,agent_id,instance_id,action,"queued",str(requested_by or "").strip() or None,due,json.dumps(body,separators=(",",":"),sort_keys=True),now,now))
        return self.snapshot(operation_id)
    def snapshot(self,operation_id:str)->dict[str,Any]:
        ph=self.dialect.placeholder
        with self.session() as s:row=s.execute(f"SELECT * FROM dayz_operations WHERE operation_id={ph}",(str(operation_id),)).fetchone()
        if row is None:raise KeyError(operation_id)
        value=dict(row)
        for source,target in (("payload_json","payload"),("result_json","result")):
            raw=value.pop(source,None)
            try:value[target]=json.loads(raw) if raw else None
            except (TypeError,ValueError):value[target]=None
        return value
    def command_for_agent(self,agent_id:str,*,capabilities=None)->dict[str,Any]|None:
        ph=self.dialect.placeholder;now=utc_timestamp()
        with self.session(transaction=True) as s:
            s.execute(f"UPDATE dayz_operations SET status='failed',last_error='preview_expired',completed_at={ph},updated_at={ph} WHERE agent_id={ph} AND action={ph} AND status IN ('queued','delivered') AND created_at<={ph}",(now,now,str(agent_id),ADMIN_PREVIEW_ACTION,_preview_cutoff()))
            self._retire_policy_reads(s,scope_column="agent_id",scope_value=str(agent_id))
            # A live transport must affirm the exact protocol; stored inventory
            # alone is insufficient after downgrade or a mixed-version restart.
            policy_filter="" if supports_policy_contract(capabilities) else " AND action NOT IN ('log_policy_show','log_policy_save','log_policy_audit_show')"
            row=s.execute("SELECT operation_id FROM dayz_operations "+f"WHERE agent_id={ph} AND status IN ('queued','delivered') AND scheduled_at<={ph} AND (action NOT IN ('log_policy_show','log_policy_save','log_policy_audit_show') OR {_CURRENT_ASSIGNMENT_SQL}){policy_filter} ORDER BY CASE WHEN action='log_retention_preview' THEN 1 ELSE 0 END,CASE WHEN action IN ('log_policy_show','log_policy_save','log_policy_audit_show') THEN 1 ELSE 0 END,scheduled_at,created_at LIMIT 1",(str(agent_id),now)).fetchone()
        if row is None:return None
        state=self.snapshot(str(row["operation_id"]))
        return {k:state.get(k) for k in ("operation_id","agent_id","instance_id","action","scheduled_at","payload")}
    def latest_admin_preview(self,agent_id:str,instance_id:str):
        ph=self.dialect.placeholder
        with self.session() as s:
            row=s.execute(f"SELECT operation_id FROM dayz_operations WHERE agent_id={ph} AND instance_id={ph} AND action={ph} ORDER BY created_at DESC,operation_id DESC LIMIT 1",(agent_id,instance_id,ADMIN_PREVIEW_ACTION)).fetchone()
        return self.snapshot(row["operation_id"]) if row is not None else None

    def latest_admin_policy(self,agent_id:str,instance_id:str,action:str):
        if action not in ADMIN_POLICY_ACTIONS:raise ValueError("invalid policy action")
        ph=self.dialect.placeholder
        with self.session() as s:
            row=s.execute(f"SELECT operation_id FROM dayz_operations WHERE agent_id={ph} AND instance_id={ph} AND action={ph} ORDER BY created_at DESC,operation_id DESC LIMIT 1",(agent_id,instance_id,action)).fetchone()
        return self.snapshot(row["operation_id"]) if row is not None else None

    def mark_delivered(self,operation_id:str)->dict[str,Any]:
        ph=self.dialect.placeholder;now=utc_timestamp()
        with self.session(transaction=True) as s:s.execute("UPDATE dayz_operations SET status=CASE WHEN status='queued' THEN 'delivered' ELSE status END,"+f"delivered_at=COALESCE(delivered_at,{ph}),updated_at={ph} WHERE operation_id={ph} AND status IN ('queued','delivered')",(now,now,operation_id))
        return self.snapshot(operation_id)
    def apply_result(self,agent_id:str,result:dict[str,Any]|None)->dict[str,Any]|None:
        if not isinstance(result,dict):return None
        oid=str(result.get("operation_id") or "").strip()
        if not oid:return None
        current=self.snapshot(oid)
        if str(current.get("agent_id") or "")!=str(agent_id):raise PermissionError("DayZ operation belongs to another Agent")
        if str(result.get("instance_id") or "")!=str(current.get("instance_id") or ""):raise ValueError("DayZ operation instance mismatch")
        if current.get("action") in ADMIN_ACTIONS and result.get("action")!=current.get("action"):raise ValueError("preview action mismatch")
        status=str(result.get("status") or "").lower()
        if status not in {"completed","failed"}:raise ValueError("invalid DayZ operation result status")
        now=utc_timestamp();ph=self.dialect.placeholder;error=str(result.get("error") or "").strip()[:2000] or None
        with self.session(transaction=True) as s:
            if current["action"]==ADMIN_PREVIEW_ACTION:
                s.execute(f"UPDATE dayz_operations SET status='failed',last_error='preview_expired',completed_at={ph},updated_at={ph} WHERE operation_id={ph} AND status IN ('queued','delivered') AND created_at<={ph}",(now,now,oid,_preview_cutoff()))
            s.execute("UPDATE dayz_operations SET "+f"status={ph},result_json={ph},last_error={ph},completed_at={ph},updated_at={ph} WHERE operation_id={ph} AND status IN ('queued','delivered')",(status,json.dumps(result,separators=(",",":"),sort_keys=True),error,now,now,oid))
        return self.snapshot(oid)
    def cancel(self,operation_id:str)->dict[str,Any]:
        current=self.snapshot(operation_id)
        if str(current.get("status") or "")!="queued":raise RuntimeError("only queued DayZ operations can be canceled")
        ph=self.dialect.placeholder;now=utc_timestamp()
        with self.session(transaction=True) as s:s.execute(f"UPDATE dayz_operations SET status='canceled',canceled_at={ph},updated_at={ph} WHERE operation_id={ph} AND status='queued'",(now,now,operation_id))
        return self.snapshot(operation_id)
    def list_for_instance(self,instance_id:str,limit:int=25)->list[dict[str,Any]]:
        ph=self.dialect.placeholder
        with self.session() as s:rows=s.execute(f"SELECT operation_id FROM dayz_operations WHERE instance_id={ph} AND action<>'log_retention_preview' AND action NOT IN ('log_policy_show','log_policy_save','log_policy_audit_show') ORDER BY created_at DESC LIMIT {max(1,min(int(limit),100))}",(str(instance_id),)).fetchall()
        return [self.snapshot(str(row["operation_id"])) for row in rows]

__all__=["DayZManagementRepository","DayZOperationConflict","VALID_ACTIONS"]
