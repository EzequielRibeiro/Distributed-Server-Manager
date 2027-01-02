"""Transport-neutral v1 exchange for authenticated interactive file reads.

Not a public HTTP route. The eventual dispatcher must authenticate the Agent,
admit the Controller maintenance fence, negotiate the v1 channel, and use the
serialized queue primitive on both delivery paths.
"""
from __future__ import annotations

from instance_file_repository import InstanceFileRepository


def exchange(backend, *, authenticated_agent_id: str, payload: dict) -> dict:
    if not isinstance(authenticated_agent_id, str) or not authenticated_agent_id.strip():
        raise PermissionError("authenticated Agent required")
    if (
        not isinstance(payload, dict)
        or type(payload.get("version")) is not int
        or payload["version"] != 1
        or set(payload) - {"version", "report", "accept_command"}
        or type(payload.get("accept_command", True)) is not bool
        or ("report" in payload and not isinstance(payload["report"], dict))
    ):
        raise ValueError("invalid interactive file exchange")
    repository = InstanceFileRepository(backend)
    ack = None
    if "report" in payload:
        state = repository.apply_interactive_result(authenticated_agent_id, payload["report"])
        if state is None:
            raise ValueError("interactive file result missing")
        ack = {"command_id": state["command_id"], "status": state["status"]}
    command = None
    if payload.get("accept_command", True):
        command = repository.command_for_interactive_agent(authenticated_agent_id)
    return {"version": 1, "ack": ack, "command": command}
