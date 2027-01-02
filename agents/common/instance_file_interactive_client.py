"""Shared, transport-neutral interactive file exchange for Linux and Windows.

Call from the sole file executor under the existing Agent operation admission.
The caller owns authenticated HTTPS transport and mixed-version negotiation.
A lost response leaves the canonical outbox/history intact for the next poll.
"""
from __future__ import annotations

READ_ACTIONS = frozenset({"list", "read_text"})
FINAL = frozenset({"completed", "failed"})


def _response(value):
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        raise ValueError("unsupported interactive file exchange version")
    return value


def _ack(response, report, clear_result):
    receipt = response.get("ack")
    if (
        isinstance(receipt, dict)
        and receipt.get("command_id") == report.get("command_id")
        and receipt.get("status") == report.get("status")
        and receipt.get("status") in FINAL
    ):
        clear_result(report["command_id"])
        return
    raise ValueError("interactive file acknowledgement mismatch")


def exchange_once(*, config, post, handle_command, read_result, clear_result):
    """Execute at most one read, then persist its result at the Controller.

    No arbitrary commands are accepted. If the canonical outbox contains a
    noninteractive result, leave it for the ordinary heartbeat to acknowledge.
    The caller MUST NOT run another file executor concurrently.
    """
    pending = read_result()
    if pending is not None:
        if not isinstance(pending, dict):
            raise ValueError("invalid pending file result")
        if not isinstance(pending.get("action"), str) or pending["action"] not in READ_ACTIONS:
            return "noninteractive_result_pending"
        if pending.get("status") not in FINAL or not pending.get("command_id"):
            raise ValueError("invalid pending interactive result")
    request = {"version": 1, "accept_command": True}
    if pending is not None:
        request["report"] = pending
    response = _response(post(request))
    if pending is not None:
        _ack(response, pending, clear_result)
    command = response.get("command")
    if command is None:
        return "idle"
    if (
        not isinstance(command, dict)
        or not isinstance(command.get("action"), str)
        or command["action"] not in READ_ACTIONS
        or not isinstance(command.get("command_id"), str)
        or not command["command_id"]
    ):
        raise ValueError("invalid interactive file command")
    report = handle_command(config, command)
    if (
        not isinstance(report, dict)
        or report.get("command_id") != command["command_id"]
        or report.get("instance_id") != command.get("instance_id")
        or report.get("action") != command["action"]
        or report.get("status") not in FINAL
    ):
        raise ValueError("invalid interactive file result")
    response = _response(post({"version": 1, "accept_command": False, "report": report}))
    if response.get("command") is not None:
        raise ValueError("unexpected command in result-only response")
    _ack(response, report, clear_result)
    return report["status"]
