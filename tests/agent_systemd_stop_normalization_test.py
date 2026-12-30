#!/usr/bin/env python3

from __future__ import annotations

import sys
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "agents" / "linux" / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import instance_runtime
from adapters.base import AdapterError
from adapters.systemd import SystemdAdapter


INSTANCE = {"instance_id": "example-one"}
VERIFIED_INSTANCE = {**INSTANCE, "stop_signal": "SIGINT"}
CLEAN_STOP = {"ActiveState": "inactive", "Result": "success",
              "MainPID": "0", "ExecMainCode": "1", "ExecMainStatus": "0"}
NEVER_STARTED = {**CLEAN_STOP, "ExecMainCode": "0"}


def failed_exit(result, code, status, *, active="failed"):
    return {"ActiveState": active, "Result": result, "MainPID": "0",
            "ExecMainCode": str(code), "ExecMainStatus": str(status)}


class FakeRunner:
    def __init__(self, shows):
        self.shows = list(shows)
        self.commands = []

    def __call__(self, command, timeout):
        self.commands.append(list(command))
        if command[:2] == ["systemctl", "show"]:
            state = self.shows.pop(0)
            if isinstance(state, str):
                state = {"ActiveState": state, "SubState": state}
            return 0, "LoadState=loaded\n" + "".join(
                f"{k}={v}\n" for k, v in state.items()
            ), ""
        if command[:2] in (["systemctl", "stop"], ["systemctl", "start"],
                          ["systemctl", "restart"], ["systemctl", "reset-failed"]):
            return 0, "", ""
        raise AssertionError(command)


class SystemdStopNormalizationTest(unittest.TestCase):
    def test_hold_refuses_mutations_and_leaves_status_available(self):
        runner = FakeRunner(["active"])
        adapter = SystemdAdapter(runner=runner)
        with patch("game_uptime_maintenance_hold.observe", return_value={"active": True}):
            for action in (adapter.start, adapter.stop, adapter.restart):
                with self.assertRaisesRegex(AdapterError, "local maintenance"):
                    action(INSTANCE)
            self.assertTrue(adapter.status(INSTANCE)["running"])
        self.assertEqual([command[1] for command in runner.commands], ["show"])

    def test_split_restart_keeps_one_guard_across_both_actions(self):
        events = []

        @contextmanager
        def guard():
            events.append("acquire")
            try:
                yield True
            finally:
                events.append("release")

        def lifecycle(action, instance):
            events.append(action)
            return {}

        adapter = SystemdAdapter(runner=FakeRunner([]))
        with patch("adapters.systemd.tracked_agent_operation", guard), \
                patch.object(adapter, "_lifecycle", side_effect=lifecycle):
            adapter.restart({**INSTANCE, "stop_signal": "SIGINT"})
        self.assertEqual(events, ["acquire", "stop", "start", "release"])

    def test_successful_stop_clears_residual_failed_state(self):
        runner = FakeRunner(["active", "failed", "inactive"])
        result = SystemdAdapter(runner=runner).stop(INSTANCE)
        self.assertEqual(result["state"]["active_state"], "inactive")
        self.assertFalse(result["state"]["running"])
        self.assertIn(
            ["systemctl", "reset-failed", "capivara-instance-example-one.service", "--no-pager"],
            runner.commands,
        )

    def test_already_failed_stop_normalizes_without_masking_running_crashes(self):
        runner = FakeRunner(["failed", "inactive"])
        result = SystemdAdapter(runner=runner).stop(INSTANCE)
        self.assertEqual(result["state"]["active_state"], "inactive")
        self.assertTrue(result["idempotent"])
        self.assertNotIn(
            ["systemctl", "stop", "capivara-instance-example-one.service", "--no-pager"],
            runner.commands,
        )


    def test_stop_timeout_is_not_hidden_by_reset_failed(self):
        runner = FakeRunner(["active", {"ActiveState": "failed", "Result": "timeout"}])
        with self.assertRaisesRegex(AdapterError, "timed out in systemd"):
            SystemdAdapter(runner=runner).stop(INSTANCE)
        self.assertFalse(any(cmd[1] == "reset-failed" for cmd in runner.commands))

    def test_inactive_unit_with_timeout_is_not_graceful(self):
        runner = FakeRunner(["active", {"ActiveState": "inactive", "Result": "timeout"}])
        with self.assertRaisesRegex(AdapterError, "world save not confirmed"):
            SystemdAdapter(runner=runner).stop(INSTANCE)

    def test_sigkill_exit_is_not_graceful_even_if_result_changed(self):
        runner = FakeRunner(["active", {"ActiveState": "inactive", "Result": "success",
                                        "ExecMainCode": "2", "ExecMainStatus": "9"}])
        with self.assertRaisesRegex(AdapterError, "SIGKILL"):
            SystemdAdapter(runner=runner).stop(INSTANCE)

    def test_dayz_restart_does_not_start_after_timeout(self):
        runner = FakeRunner(["active", {"ActiveState": "failed", "Result": "timeout"}])
        with self.assertRaisesRegex(AdapterError, "timed out in systemd"):
            SystemdAdapter(runner=runner).restart({**INSTANCE, "stop_signal": "SIGINT"})
        actions = [cmd[1] for cmd in runner.commands]
        self.assertEqual(actions.count("stop"), 1)
        self.assertNotIn("start", actions)
        self.assertNotIn("restart", actions)
        self.assertNotIn("reset-failed", actions)

    def test_dayz_restart_stops_before_start(self):
        runner = FakeRunner(["active", CLEAN_STOP, CLEAN_STOP, "active"])
        with patch("adapters.systemd._SYSTEMD_START_SETTLE_SECONDS", 0.0):
            result = SystemdAdapter(runner=runner).restart({**INSTANCE, "stop_signal": "SIGINT"})
        actions = [cmd[1] for cmd in runner.commands]
        self.assertEqual(actions.count("stop"), 1)
        self.assertEqual(actions.count("start"), 1)
        self.assertNotIn("restart", actions)
        self.assertLess(actions.index("stop"), actions.index("start"))
        self.assertEqual(result["action"], "restart")
        self.assertEqual(result["state"]["active_state"], "active")

    def test_non_dayz_keeps_systemctl_restart(self):
        runner = FakeRunner(["active", "active"])
        with patch("adapters.systemd._SYSTEMD_START_SETTLE_SECONDS", 0.0):
            result = SystemdAdapter(runner=runner).restart({**INSTANCE, "stop_signal": "SIGTERM"})
        self.assertEqual(result["action"], "restart")
        self.assertIn(["systemctl", "restart", "capivara-instance-example-one.service", "--no-pager"], runner.commands)

    def test_status_exposes_process_identity_and_restart_count(self):
        def runner(command, timeout):
            if command[:2] != ["systemctl", "show"]:
                raise AssertionError(command)
            return 0, (
                "LoadState=loaded\n"
                "ActiveState=active\n"
                "SubState=running\n"
                "MainPID=4321\n"
                "NRestarts=2\n"
                "Result=success\n"
            ), ""

        state = SystemdAdapter(runner=runner).status(INSTANCE)
        self.assertEqual(state["main_pid"], 4321)
        self.assertEqual(state["restart_count"], 2)
        self.assertEqual(state["result"], "success")

    def test_status_does_not_clear_failed_state(self):
        runner = FakeRunner(["failed"])
        state = SystemdAdapter(runner=runner).status(INSTANCE)
        self.assertEqual(state["active_state"], "failed")
        self.assertFalse(any(command[:2] == ["systemctl", "reset-failed"] for command in runner.commands))

    def test_new_abnormal_exit_never_normalizes_or_restarts(self):
        cases = [
            failed_exit("core-dump", 3, 11),
            failed_exit("signal", 2, 11),
            failed_exit("success", 2, 11, active="inactive"),
            failed_exit("exit-code", 1, 255),
            failed_exit("success", 1, 255, active="inactive"),
            failed_exit("success", 2, 2, active="inactive"),
            {"ActiveState": "inactive", "Result": "success", "MainPID": "0"},
            NEVER_STARTED,
        ]
        for state in cases:
            with self.subTest(state=state):
                runner = FakeRunner(["active", state])
                with self.assertRaisesRegex(AdapterError, "world save not confirmed|graceful stop not confirmed"):
                    SystemdAdapter(runner=runner).restart(VERIFIED_INSTANCE)
                self.assertEqual([cmd[1] for cmd in runner.commands], ["show", "stop", "show"])

    def test_residual_abnormal_exit_is_not_erased_by_idempotent_stop(self):
        cases = [
            failed_exit("timeout", 2, 9),
            failed_exit("success", 2, 9, active="inactive"),
            failed_exit("core-dump", 3, 11),
            failed_exit("exit-code", 1, 255),
            failed_exit("success", 1, 255, active="inactive"),
            {"ActiveState": "deactivating", "Result": "success", "MainPID": "123"},
            {"ActiveState": "inactive", "Result": "success", "MainPID": "123", "ExecMainCode": "1", "ExecMainStatus": "0"},
        ]
        for state in cases:
            with self.subTest(state=state):
                runner = FakeRunner([state])
                with self.assertRaises(AdapterError):
                    SystemdAdapter(runner=runner).restart(VERIFIED_INSTANCE)
                self.assertEqual([cmd[1] for cmd in runner.commands], ["show"])

    def test_clean_or_never_started_inactive_stop_remains_idempotent(self):
        for state in (CLEAN_STOP, NEVER_STARTED):
            with self.subTest(state=state):
                runner = FakeRunner([state])
                result = SystemdAdapter(runner=runner).stop(VERIFIED_INSTANCE)
                self.assertTrue(result["idempotent"])
                self.assertEqual([cmd[1] for cmd in runner.commands], ["show"])

    def test_generic_nonzero_exit_normalization_remains_compatible(self):
        runner = FakeRunner(["active", failed_exit("exit-code", 1, 255), "inactive"])
        result = SystemdAdapter(runner=runner).stop(INSTANCE)
        self.assertEqual(result["state"]["active_state"], "inactive")
        self.assertIn("reset-failed", [cmd[1] for cmd in runner.commands])

    def test_generic_crash_and_residual_timeout_preserve_failure(self):
        for state in (failed_exit("core-dump", 3, 11), failed_exit("timeout", 2, 9)):
            with self.subTest(state=state):
                runner = FakeRunner([state])
                with self.assertRaises(AdapterError):
                    SystemdAdapter(runner=runner).stop(INSTANCE)
                self.assertEqual([cmd[1] for cmd in runner.commands], ["show"])

    def test_native_status_never_labels_abnormal_or_pending_shutdown_stopped(self):
        cases = [
            (failed_exit("success", 1, 255, active="inactive"), "failed"),
            (failed_exit("core-dump", 3, 11, active="inactive"), "failed"),
            ({"ActiveState": "deactivating", "Result": "success", "MainPID": "123"}, "unknown"),
            (CLEAN_STOP, "stopped"),
        ]
        for state, expected in cases:
            with self.subTest(state=state):
                runner = FakeRunner([state])
                status = SystemdAdapter(runner=runner).status(VERIFIED_INSTANCE)
                self.assertEqual(instance_runtime._observed_state(status, "running"), expected)
                self.assertEqual([cmd[1] for cmd in runner.commands], ["show"])

    def test_projected_restart_revalidates_residual_failure_before_repair_or_start(self):
        state = failed_exit("core-dump", 3, 11)
        runner = FakeRunner([state, state])
        adapter = SystemdAdapter(runner=runner)
        record = {**VERIFIED_INSTANCE, "game_id": "dayz",
                  "content_dayz_mod_aliases": ["fixture"]}
        repair = Mock()
        modules = {
            "runtime_limits": SimpleNamespace(runtime_limits=lambda _: SimpleNamespace(lock_timeout_seconds=1)),
            "runtime_metrics": SimpleNamespace(increment=Mock()),
            "runtime_operations": SimpleNamespace(runtime_operation=lambda *a, **kw: nullcontext()),
            "privileged_materialization": SimpleNamespace(repair_dayz_dlc_ownership=repair),
        }
        with patch.dict(sys.modules, modules), \
                patch.object(instance_runtime, "_owned", return_value=record), \
                patch.object(instance_runtime, "resolve_adapter", return_value=adapter), \
                patch.object(instance_runtime, "register_instance") as register:
            with self.assertRaisesRegex(AdapterError, "crashed"):
                instance_runtime.lifecycle({}, INSTANCE["instance_id"], "restart")
        repair.assert_not_called()
        register.assert_not_called()
        self.assertEqual([cmd[1] for cmd in runner.commands], ["show", "show"])


if __name__ == "__main__":
    unittest.main()
