"""Correlate a live or exited systemd process to a bound interval.

A clean exit near the countdown deadline is not evidence of the game's
shutdown-message cause. No new boot or replacement invocation can inherit an
old countdown. If systemd has discarded its retained process fields, fail
closed rather than guessing from unit name, PID alone or wall-clock time.
"""
import re


def valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-fA-F]{32}", value)) and value != "0" * 32


def interval_process_identity(binding, state, observed, *, late_grace_seconds=240):
    if not isinstance(binding, dict) or not isinstance(state, dict):
        return "unverified"
    boot = binding.get("boot_id")
    actual_boot = state.get("boot_id")
    if not valid_id(boot) or not valid_id(actual_boot):
        return "unverified"
    if boot != actual_boot:
        return "boot-changed"
    pid = binding.get("main_pid")
    start = binding.get("main_start_monotonic_us")
    invocation = binding.get("invocation_id")
    if (
        state.get("available") is not True
        or type(pid) is not int or pid <= 0
        or type(start) is not int or start <= 0
        or not valid_id(invocation)
        or state.get("exec_main_pid") != pid
        or state.get("main_start_monotonic_us") != start
    ):
        return "unverified"
    actual_invocation = state.get("invocation_id")
    if observed == "running":
        if (state.get("active_state") == "active"
            and state.get("main_pid") == pid and actual_invocation == invocation
            and state.get("main_exit_monotonic_us") in (None, 0)):
            return "same-running"
        return "unverified"
    if observed != "stopped" or state.get("active_state") != "inactive" or state.get("main_pid") not in (None, 0):
        return "unverified"
    # InvocationID can be cleared when the service becomes inactive. Accept
    # that only when the retained ExecMainPID + monotonic start and exit
    # timestamps establish the same process on the same boot.
    if actual_invocation not in (None, "", "0" * 32, invocation):
        return "unverified"
    exited = state.get("main_exit_monotonic_us")
    sampled = state.get("observed_monotonic_us")
    seconds = binding.get("interval_seconds")
    if (
        type(exited) is not int or type(sampled) is not int
        or not start < exited <= sampled
        or type(seconds) is not int or not 3600 <= seconds <= 604800
    ):
        return "unverified"
    if (state.get("result") != "success"
            or str(state.get("exec_main_code")) not in {"1", "exited"}
            or str(state.get("exec_main_status")) != "0"
            or state.get("stop_failure")):
        return "unclean-exit"
    elapsed = (exited - start) / 1_000_000
    if not seconds - 5 <= elapsed <= seconds + late_grace_seconds:
        return "exit-outside-window"
    return "same-exited"
