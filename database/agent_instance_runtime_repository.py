#!/usr/bin/env python3
"""Controller-side queue for game-agnostic Agent instance operations."""

from __future__ import annotations

from contextlib import contextmanager
import json
from typing import Any, Iterator
import uuid

from alert_repository import AlertSession, dialect_for_backend
from backend import DatabaseBackend
from core.agent_health import utc_timestamp
from instance_evidence_parameters import normalize_command_parameters

VALID_ACTIONS = {"status", "doctor", "save", "start", "stop", "restart", "remove", "systemd_lifecycle_evidence"}
LIFECYCLE_ACTIONS = {"start", "stop", "restart"}
SERIALIZED_ACTIONS = {"save", *LIFECYCLE_ACTIONS}
ACTIVE_STATES = {"queued", "delivered"}
FINAL_STATES = {"completed", "failed"}


class InstanceLifecycleCommandConflict(RuntimeError):
    """A different serialized runtime command is already active for an instance."""

    def __init__(self, *, instance_id: str, requested_action: str, active_action: str, command_id: str):
        self.instance_id = str(instance_id)
        self.requested_action = str(requested_action)
        self.active_action = str(active_action)
        self.command_id = str(command_id)
        super().__init__(f"Instance {self.instance_id} already has active runtime command {self.active_action} ({self.command_id})")

    def as_dict(self) -> dict[str, str]:
        return {"error":"lifecycle_operation_in_progress","message":str(self),"instance_id":self.instance_id,"requested_action":self.requested_action,"active_action":self.active_action,"command_id":self.command_id}


class AgentInstanceRuntimeRepository:
    def __init__(self, backend: DatabaseBackend):
        self.backend = backend
        self.dialect = dialect_for_backend(backend)

    def initialize(self):
        return self.backend.initialize()

    @contextmanager
    def session(self, *, transaction: bool = False) -> Iterator[AlertSession]:
        context = self.backend.transaction() if transaction else self.backend.connect()
        with context as connection:
            session = AlertSession(self.backend, connection)
            try: yield session
            finally: session.close()

    def enqueue(self, *, agent_id: str, instance_id: str, action: str, requested_by: str | None = None, parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        agent_id=str(agent_id or "").strip();instance_id=str(instance_id or "").strip();action=str(action or "").strip().lower()
        if not agent_id or not instance_id: raise ValueError("agent_id and instance_id are required")
        if action not in VALID_ACTIONS: raise ValueError("invalid instance runtime action")
        normalized_parameters=normalize_command_parameters(action,parameters)
        ph=self.dialect.placeholder;existing_command_id=None
        with self.session(transaction=True) as session:
            agent=session.execute(f"SELECT status FROM agents WHERE id={ph}",(agent_id,)).fetchone()
            if agent is None or str(agent["status"] or "").lower()!="active":raise ValueError("Agent must be active")
            instance_query=f"SELECT agent_id FROM instances WHERE id={ph}"
            if str(getattr(self.backend,"name","")).strip().lower()!="sqlite":instance_query+=" FOR UPDATE"
            instance=session.execute(instance_query,(instance_id,)).fetchone()
            if instance is None:raise ValueError("Instance not found")
            if str(instance["agent_id"] or "")!=agent_id:raise PermissionError("Instance belongs to another Agent")
            if action in SERIALIZED_ACTIONS:
                existing=session.execute("SELECT command_id,action FROM agent_instance_commands "+f"WHERE instance_id={ph} AND action IN ('save','start','stop','restart') AND status IN ('queued','delivered') ORDER BY created_at ASC LIMIT 1",(instance_id,)).fetchone()
                if existing is not None:
                    command_id=str(existing["command_id"]);active_action=str(existing["action"] or "").strip().lower()
                    if active_action==action:existing_command_id=command_id
                    else:raise InstanceLifecycleCommandConflict(instance_id=instance_id,requested_action=action,active_action=active_action,command_id=command_id)
            if action=="remove" and existing_command_id is None:
                existing=session.execute("SELECT command_id FROM agent_instance_commands "+f"WHERE instance_id={ph} AND action={ph} AND status IN ('queued','delivered') ORDER BY created_at ASC LIMIT 1",(instance_id,action)).fetchone()
                if existing is not None:existing_command_id=str(existing["command_id"])
            if existing_command_id is None:
                command_id="instance-cmd-"+uuid.uuid4().hex;now=utc_timestamp();session.execute("INSERT INTO agent_instance_commands(command_id,agent_id,instance_id,action,status,requested_by,created_at,updated_at,parameters_json) "+f"VALUES ({self.dialect.parameters(9)})",(command_id,agent_id,instance_id,action,"queued",str(requested_by or "").strip() or None,now,now,json.dumps(normalized_parameters,separators=(",",":"),sort_keys=True) if normalized_parameters is not None else None))
            else:command_id=existing_command_id
        return self.snapshot(command_id)

    def snapshot(self, command_id: str) -> dict[str, Any]:
        ph=self.dialect.placeholder
        with self.session() as session:row=session.execute(f"SELECT * FROM agent_instance_commands WHERE command_id={ph}",(command_id,)).fetchone()
        if row is None:raise KeyError(command_id)
        result=dict(row);raw=result.pop("result_json",None)
        params_raw=result.pop("parameters_json",None)
        try:result["parameters"]=json.loads(params_raw) if params_raw else None
        except (TypeError,ValueError):raise ValueError("invalid stored command parameters") from None
        try:result["result"]=json.loads(raw) if raw else None
        except (TypeError,ValueError):result["result"]=None
        return result

    def command_for_agent(self, agent_id: str) -> dict[str, Any] | None:
        ph=self.dialect.placeholder
        with self.session() as session:
            rows=session.execute(
                "SELECT command_id FROM agent_instance_commands "
                + f"WHERE agent_id={ph} AND status IN ('queued','delivered') ORDER BY created_at ASC",
                (agent_id,),
            ).fetchall()
        from native_restart_start_bootstrap import authorize_dispatch
        for row in rows:
            state=self.snapshot(str(row["command_id"]))
            if str(state.get("status") or "") not in {"queued","delivered"}:continue
            # A user start may await its own DayZ preparation. Do not starve
            # unrelated queued instance commands on the same Agent.
            if not authorize_dispatch(self,state):continue
            command={key:state[key] for key in ("command_id","agent_id","instance_id","action")}
            if state.get("native_bootstrap") is not None:
                command["native_bootstrap"] = dict(state["native_bootstrap"])
            if state["action"]=="systemd_lifecycle_evidence":
                params=normalize_command_parameters(state["action"],state.get("parameters"))
                command.update(params)
            return command
        return None

    def mark_delivered(self, command_id: str) -> dict[str, Any]:
        ph=self.dialect.placeholder;now=utc_timestamp()
        with self.session(transaction=True) as session:session.execute("UPDATE agent_instance_commands SET status=CASE WHEN status='queued' THEN 'delivered' ELSE status END,"+f"delivered_at=CASE WHEN delivered_at IS NULL THEN {ph} ELSE delivered_at END,updated_at={ph} WHERE command_id={ph} AND status IN ('queued','delivered')",(now,now,command_id))
        return self.snapshot(command_id)

    def apply_result(self, agent_id: str, result: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(result,dict):return None
        command_id=str(result.get("command_id") or "").strip()
        if not command_id:return None
        current=self.snapshot(command_id)
        if str(current.get("agent_id"))!=str(agent_id):raise PermissionError("instance command belongs to another Agent")
        reported_instance_id=str(result.get("instance_id") or "").strip()
        if reported_instance_id!=str(current.get("instance_id") or ""):raise ValueError("instance command result instance_id mismatch")
        reported_action=str(result.get("action") or "").strip().lower()
        if reported_action!=str(current.get("action") or "").strip().lower():raise ValueError("instance command result action mismatch")
        status=str(result.get("status") or "").strip().lower()
        if status not in FINAL_STATES:raise ValueError("invalid instance command result status")
        now=utc_timestamp();payload=json.dumps(result,separators=(",",":"),sort_keys=True);error=str(result.get("error") or "").strip()[:2000] or None;ph=self.dialect.placeholder;contract_id=None
        if reported_action=="remove":
            with self.session() as session:link=session.execute(f"SELECT contract_id FROM instance_contracts WHERE instance_id={ph}",(reported_instance_id,)).fetchone()
            if link is not None:contract_id=str(link["contract_id"])
        with self.session(transaction=True) as session:
            if reported_action=="start":
                from dayz_interval_dispatch import _lock_instance, bind_interval_start_result
                _lock_instance(self, session, reported_instance_id)
                stored=session.execute(f"SELECT status,parameters_json FROM agent_instance_commands WHERE command_id={ph}",(command_id,)).fetchone()
                if stored and stored["status"] not in FINAL_STATES:
                    params=json.loads(stored["parameters_json"]) if stored["parameters_json"] else None
                    if isinstance(params,dict) and "native_interval_authorization" in params:
                        # Controller metadata cannot be supplied by the Agent.
                        result={k:v for k,v in result.items() if k not in {"controller_interval_binding","controller_interval_binding_error"}}
                        binding=bind_interval_start_result(self,session,{**current,"parameters":params},result,now)
                        if binding is not None:
                            result["controller_interval_binding"]=binding
                        else:
                            result["controller_interval_binding_error"]="DayZ interval startup not verified; schedule not re-armed"
                        payload=json.dumps(result,separators=(",",":"),sort_keys=True)
            session.execute("UPDATE agent_instance_commands SET "+f"status={ph},result_json={ph},last_error={ph},completed_at={ph},updated_at={ph} WHERE command_id={ph} AND status NOT IN ('completed','failed')",(status,payload,error,now,now,command_id))
        completed=self.snapshot(command_id)
        if reported_action in LIFECYCLE_ACTIONS:
            should_project=True
            with self.session() as session:
                ownership=session.execute(
                    f"SELECT customer_id FROM instances WHERE id={ph}",
                    (reported_instance_id,),
                ).fetchone()
                if ownership is not None and ownership["customer_id"] is not None:
                    link=session.execute(
                        f"SELECT 1 FROM instance_contracts WHERE instance_id={ph}",
                        (reported_instance_id,),
                    ).fetchone()
                    should_project=link is not None
            if should_project:
                from dashboard_repository import DashboardRepository
                observed=""
                nested=result.get("result")
                if isinstance(nested,dict):
                    observed=str(nested.get("observed_state") or "").strip().lower()
                if status=="failed" and reported_action in {"start","restart"}:
                    controller_status="failed"
                elif observed in {"failed","unavailable"}:
                    controller_status="failed"
                elif observed=="running":
                    controller_status="online"
                elif observed=="stopped":
                    controller_status="stopped"
                elif status=="completed":
                    controller_status="stopped" if reported_action=="stop" else "online"
                else:
                    controller_status=None
                if controller_status is not None:
                    DashboardRepository(self.backend).reconcile_instance_status(
                        reported_instance_id,
                        controller_status,
                    )
        if reported_action=="remove" and status=="completed":
            from admin_management_repository import AdminManagementRepository
            from dashboard_repository import DashboardRepository
            DashboardRepository(self.backend).delete_instance(reported_instance_id);AdminManagementRepository(self.backend).finalize_contract_if_empty(contract_id)
        return completed


__all__=["ACTIVE_STATES","AgentInstanceRuntimeRepository","FINAL_STATES","InstanceLifecycleCommandConflict","LIFECYCLE_ACTIONS","SERIALIZED_ACTIONS","VALID_ACTIONS"]
