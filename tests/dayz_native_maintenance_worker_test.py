#!/usr/bin/env python3
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (
    ROOT,
    ROOT / "core",
    ROOT / "database",
    ROOT / "dashboard",
    ROOT / "dashboard" / "workers",
):
    value = str(path)
    if value not in sys.path:
        sys.path.insert(0, value)

import maintenance_worker as worker_module
from maintenance_platform import maintenance_event, normalize_policy
from maintenance_worker import MaintenanceWorker


class FakeRepo:
    def __init__(self, run):
        self.current = run
        self.p = normalize_policy({
            "enabled": True,
            "broadcast_enabled": False,
            "warning_offsets_seconds": [],
            "coalesce_updates": True,
        })
        self.finished = []

    def initialize(self):
        pass

    def candidates(self, now=None):
        return []

    def ensure_run(self, iid, now=None):
        return None

    def active_runs(self):
        if self.current and self.current.get("status") in {"pending", "running"}:
            return [self.current]
        return []

    def run(self, rid):
        return self.current

    def policy(self, iid):
        return self.p

    def instance_context(self, iid):
        return {
            "id": iid,
            "agent_id": self.current["agent_id"],
            "game_id": "dayz",
            "runtime_id": "dayz.stable",
            "status": "running",
        }

    def set_event(self, rid, event):
        self.current["event"] = event
        return self.current

    def update_event(self, rid, event, stage=None):
        self.current["event"] = event
        if stage is not None:
            self.current["stage"] = stage
        return self.current

    def next_due_for_run(self, rid, now=None):
        return datetime(2026, 9, 17, 15, 0, tzinfo=timezone.utc)

    def finish(
        self,
        rid,
        *,
        success,
        error_code=None,
        error_detail=None,
        now=None,
        next_due_override=None,
    ):
        self.finished.append({
            "success": success,
            "error_code": error_code,
            "error_detail": error_detail,
        })
        self.current["status"] = "completed" if success else "failed"
        return self.current


class FakeAutomation:
    def initialize(self):
        pass

    def create_broadcast(self, *args, **kwargs):
        raise AssertionError("DayZ native countdown must not use generic broadcast")


class FakeLifecycle:
    def __init__(self):
        self.enqueued = []
        self.states = {}

    def initialize(self):
        pass

    def enqueue(self, **kwargs):
        self.enqueued.append(kwargs)
        cid = f"cmd-{len(self.enqueued)}"
        self.states[cid] = {
            "command_id": cid,
            "status": "queued",
            "requested_by": kwargs.get("requested_by"),
        }
        return self.states[cid]

    def snapshot(self, cid):
        return self.states[cid]


class FakeNativeRestart:
    def __init__(self, current):
        self.current = current

    def for_instance_due(self, instance_id, due_at):
        return dict(self.current)

    def snapshot(self, command_id):
        return dict(self.current)

    def enqueue(self, **kwargs):
        raise AssertionError(
            "test should not prepare the next native restart at this stage"
        )


def complete(lifecycle, cid, observed_state):
    lifecycle.states[cid] = {
        "command_id": cid,
        "status": "completed",
        "requested_by": "maintenance-worker",
        "result": {
            "status": "completed",
            "result": {
                "observed_state": observed_state,
            },
        },
    }


def run_state():
    caps = {
        "scheduled_restart": True,
        "broadcast": False,
        "save": False,
        "graceful_shutdown": True,
        "native_countdown": True,
    }
    return {
        "run_id": "r1",
        "instance_id": "dayz-001",
        "agent_id": "agent-001",
        "due_at": "2026-09-16T15:00:00Z",
        "status": "running",
        "stage": "preflight",
        "event": maintenance_event(
            {
                "enabled": True,
                "broadcast_enabled": False,
                "warning_offsets_seconds": [],
                "coalesce_updates": True,
            },
            caps,
        ),
        "warnings_sent": [],
        "preflight_command_id": "pre",
        "save_command_id": None,
        "stop_command_id": None,
        "start_command_id": None,
        "readiness_command_id": None,
    }


class DayZNativeMaintenanceWorkerTest(unittest.TestCase):

    def make_worker(self, run):
        repo = FakeRepo(run)
        life = FakeLifecycle()
        worker = MaintenanceWorker(
            None,
            repository=repo,
            automation=FakeAutomation(),
            lifecycle=life,
            capability_resolver=lambda _iid: {
                "scheduled_restart": True,
                "broadcast": False,
                "save": False,
                "graceful_shutdown": True,
                "native_countdown": True,
            },
            content_coordinator=None,
            game_coordinator=None,
        )
        worker.native_restart = FakeNativeRestart({
            "command_id": "dayz-maint-current",
            "instance_id": "dayz-001",
            "due_at": "2026-09-16T15:00:00Z",
            "status": "completed",
        })
        return repo, life, worker

    def test_interval_worker_issues_exact_policy_and_rejects_wrong_receipt(self):
        run = run_state()
        repo, life, worker = self.make_worker(run)
        repo.p.update(schedule_mode="interval", interval_seconds=28800, revision=7)
        issued = []
        worker.native_restart.for_instance_due = lambda iid, due: None
        def enqueue(**kwargs):
            issued.append(kwargs)
            return {"command_id": "next", "status": "queued", "requested_by": kwargs["requested_by"]}
        worker.native_restart.enqueue = enqueue
        now = datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc)
        event, ready = worker._prepare_next_native_restart(run, run["event"], now, {"native_restart_prepared": 0})
        self.assertFalse(ready)
        self.assertEqual(issued[0]["interval_seconds"], 28800)
        self.assertEqual(issued[0]["policy_revision"], 7)
        self.assertEqual(issued[0]["requested_by"], "interval-maintenance:r1")
        worker.native_restart.current = {"command_id": "next", "status": "completed",
            "requested_by": issued[0]["requested_by"], "result": {"result": {
                "kind": "CapivaraDayZNativeRestartPrepared", "materialized": True,
                "due_at": issued[0]["due_at"].isoformat(), "deadline_minutes": 125,
                "interval_policy": {"schedule_mode": "interval", "interval_seconds": 28800, "policy_revision": 7}}}}
        event, ready = worker._prepare_next_native_restart(run, event, now, {})
        self.assertTrue(ready)
        self.assertIn("work_error", event)
        self.assertNotEqual(event["native_restart"]["status"], "completed")

    def test_interval_worker_rejects_legacy_or_unbound_preparation(self):
        run = run_state()
        repo, life, worker = self.make_worker(run)
        repo.p.update(schedule_mode="interval", interval_seconds=28800, revision=7)
        self.assertIsNone(worker._native_command_for_current_due(run, run["event"]))
        worker.native_restart.current["payload"] = {"schedule_mode":"interval", "interval_seconds":28800,"policy_revision":7}
        self.assertIsNone(worker._native_command_for_current_due(run, run["event"]))
        worker.native_restart.current["result"] = {"controller_interval_binding": {
            "preparation_command_id":"dayz-maint-current","instance_id":run["instance_id"],
            "agent_id":run["agent_id"],"policy_revision":7,"interval_seconds":28800,
            "effective_due_at":run["due_at"],"main_pid":1069,"invocation_id":"a"*32}}
        self.assertIsNotNone(worker._native_command_for_current_due(run, run["event"]))
        complete(life, "pre", "running")
        life.states["pre"]["result"]["result"]["adapter_state"] = {"main_pid":999,"invocation_id":"b"*32}
        worker.tick(now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(repo.finished[-1]["error_code"], "native_restart_unarmed")
        self.assertEqual(life.enqueued, [])

    def test_interval_worker_reboot_blocks_automatic_lifecycle(self):
        run=run_state()
        repo,life,worker=self.make_worker(run)
        repo.p.update(schedule_mode="interval",interval_seconds=28800,revision=7)
        worker.native_restart.current.update(payload={"schedule_mode":"interval","interval_seconds":28800,"policy_revision":7},
            result={"controller_interval_binding":{
                "preparation_command_id":"dayz-maint-current","instance_id":run["instance_id"],
                "agent_id":run["agent_id"],"policy_revision":7,"interval_seconds":28800,
                "effective_due_at":run["due_at"],"main_pid":1069,"invocation_id":"a"*32,
                "boot_id":"b"*32,"main_start_monotonic_us":5000000}})
        complete(life,"pre","running")
        life.states["pre"]["result"]["result"]["adapter_state"]={
            "available":True,"active_state":"active","main_pid":1069,"exec_main_pid":1069,
            "invocation_id":"a"*32,"boot_id":"c"*32,"main_start_monotonic_us":5000000}
        worker.tick(now=datetime(2026,9,16,15,0,5,tzinfo=timezone.utc))
        self.assertEqual(repo.finished[-1]["error_code"],"native_interval_boot_changed")
        self.assertEqual(life.enqueued,[])

    def test_interval_worker_accepts_bound_stopped_process_without_invocation_id(self):
        run=run_state()
        repo,life,worker=self.make_worker(run)
        repo.p.update(schedule_mode="interval",interval_seconds=28800,revision=7)
        start=5000000; end=start+28800*1000000
        worker.native_restart.current.update(payload={"schedule_mode":"interval","interval_seconds":28800,"policy_revision":7},
            result={"controller_interval_binding":{
                "preparation_command_id":"dayz-maint-current","instance_id":run["instance_id"],
                "agent_id":run["agent_id"],"policy_revision":7,"interval_seconds":28800,
                "effective_due_at":run["due_at"],"main_pid":1069,"invocation_id":"a"*32,
                "boot_id":"b"*32,"main_start_monotonic_us":start}})
        complete(life,"pre","stopped")
        payload=life.states["pre"]["result"]["result"]
        payload["desired_state"]="running"
        payload["adapter_state"]={
            "available":True,"active_state":"inactive","main_pid":None,"exec_main_pid":1069,
            "invocation_id":None,"boot_id":"b"*32,"main_start_monotonic_us":start,
            "main_exit_monotonic_us":end,"observed_monotonic_us":end+5000000,
            "result":"success","exec_main_code":"1","exec_main_status":"0"}
        worker.tick(now=datetime(2026,9,16,15,0,5,tzinfo=timezone.utc))
        # Still requires a separate fresh offline status before any work/start.
        self.assertEqual([c["action"] for c in life.enqueued],["status"])
        self.assertEqual(repo.finished,[])

    def test_armed_native_restart_never_enqueues_generic_stop(self):
        run = run_state()
        repo, life, worker = self.make_worker(run)

        complete(life, "pre", "running")

        report = worker.tick(
            now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc)
        )

        actions = [item["action"] for item in life.enqueued]

        self.assertEqual(actions, ["status"])
        self.assertNotIn("stop", actions)
        self.assertEqual(report["stops"], 0)
        self.assertEqual(report["native_shutdown_checks"], 1)
        self.assertEqual(repo.current["stage"], "awaiting-native-shutdown")

    def test_native_enabled_without_due_preparation_fails_closed(self):
        for native in (None, {"command_id": "pending", "status": "queued"},
                       {"command_id": "delivered", "status": "delivered"}):
            with self.subTest(native=native):
                run = run_state()
                repo, life, worker = self.make_worker(run)
                complete(life, "pre", "running")
                worker.native_restart.for_instance_due = lambda iid, due: native
                report = worker.tick(now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc))
                self.assertEqual(report["failed"], 1)
                self.assertEqual(repo.finished[-1]["error_code"], "native_restart_unarmed")
                self.assertIn("systemd stop and start blocked", repo.finished[-1]["error_detail"])
                self.assertNotIn("stop", [c["action"] for c in life.enqueued])
                self.assertNotIn("start", [c["action"] for c in life.enqueued])

    def test_pending_native_preflight_expires_without_mutation(self):
        run = run_state()
        repo, life, worker = self.make_worker(run)
        life.states["pre"] = {"status": "delivered"}
        report = worker.tick(now=datetime(2026, 9, 16, 16, 0, tzinfo=timezone.utc))
        self.assertEqual(report["failed"], 1)
        self.assertEqual(repo.finished[-1]["error_code"], "native_preflight_timeout")
        self.assertFalse(life.enqueued)

    def test_native_readiness_requires_live_systemd_process(self):
        from maintenance_worker import _native_doctor_ready

        instance = {
            "adapter": "systemd",
            "observed_state": "stopped",
            "adapter_state": {"active_state": "inactive"},
        }
        result = {"result": {"result": {"ready": True, "instance": instance}}}
        self.assertFalse(_native_doctor_ready(result))
        instance.update(observed_state="running", adapter_state={"active_state": "active", "main_pid": 12})
        self.assertTrue(_native_doctor_ready(result))
        instance.update(adapter="windows_service", adapter_state={"active_state": "active"})
        self.assertTrue(_native_doctor_ready(result))

    def test_native_restart_does_not_report_unknown_preflight_as_success(self):
        run = run_state()
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "unknown")
        report = worker.tick(now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(report["failed"], 1)
        self.assertEqual(repo.finished[-1]["error_code"], "native_preflight_state_unverified")
        self.assertFalse(life.enqueued)

    def test_unarmed_native_stopped_server_does_not_restart(self):
        run = run_state()
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "stopped")
        worker.native_restart.for_instance_due = lambda iid, due: None
        report = worker.tick(now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(report["skipped"], 1)
        self.assertFalse(any(c["action"] in {"stop", "start"} for c in life.enqueued))

    def test_unarmed_offline_scheduler_prepares_next_due_without_lifecycle_change(self):
        run = run_state()
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "stopped")
        life.states["pre"]["result"]["result"]["desired_state"] = "running"
        worker.native_restart.for_instance_due = lambda iid, due: None
        issued = []

        def enqueue(**kwargs):
            issued.append(kwargs)
            return {"command_id": "next", "status": "queued"}

        worker.native_restart.enqueue = enqueue
        now = datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc)
        self.assertEqual(worker.tick(now=now)["native_restart_prepared"], 1)
        self.assertEqual(issued[0]["due_at"], repo.next_due_for_run("r1"))
        worker.native_restart.current = {
            "command_id": "next", "status": "completed",
            "result": {"result": {
                "kind": "CapivaraDayZNativeRestartPrepared", "materialized": True,
                "due_at": issued[0]["due_at"].isoformat(),
            }},
        }
        worker.tick(now=now)
        self.assertEqual(len(issued), 1)
        self.assertEqual(repo.finished[-1]["error_code"], "native_restart_prepared_offline")
        self.assertEqual(life.enqueued, [])

    def test_offline_only_preparation_does_not_arm_running_instance(self):
        run = run_state()
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "running")
        worker.native_restart.current["requested_by"] = worker_module.OFFLINE_PREPARATION_OWNER
        worker.tick(now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(repo.finished[-1]["error_code"], "native_restart_unarmed")
        self.assertEqual(life.enqueued, [])

    def test_generic_stop_remains_available_if_native_countdown_disabled(self):
        run = run_state()
        run["event"]["capabilities"]["native_countdown"] = False
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "running")
        worker.native_restart.for_instance_due = lambda iid, due: None
        repo.mark_stop = lambda run_id, command_id: repo.current
        report = worker.tick(now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(report["stops"], 1)
        self.assertEqual(repo.finished, [])
        self.assertEqual([c["action"] for c in life.enqueued], ["stop"])

    def test_native_shutdown_timeout_is_fail_closed(self):
        run = run_state()
        run["event"]["native_shutdown"] = {
            "started_at": "2026-09-16T14:55:00Z",
            "status": "waiting",
        }

        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "running")

        original_timeout = worker_module.NATIVE_SHUTDOWN_TIMEOUT_SECONDS
        worker_module.NATIVE_SHUTDOWN_TIMEOUT_SECONDS = 180

        try:
            report = worker.tick(
                now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc)
            )
        finally:
            worker_module.NATIVE_SHUTDOWN_TIMEOUT_SECONDS = original_timeout

        actions = [item["action"] for item in life.enqueued]

        self.assertNotIn("stop", actions)
        self.assertNotIn("start", actions)

        self.assertEqual(report["native_shutdown_timeouts"], 0)
        self.assertEqual(report["failed"], 0)

        self.assertEqual(len(repo.finished), 0)
        self.assertEqual(actions.count("systemd_lifecycle_evidence"), 1)
        self.assertEqual(repo.current["stage"], "checking-native-shutdown-history")

    def test_native_timeout_reports_upstream_suspicion_without_forcing_stop(self):
        run = run_state()
        run["event"]["native_shutdown"] = {
            "started_at": "2026-09-16T14:55:00Z",
            "status": "waiting",
        }
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "running")
        worker.native_restart.current["result"] = {
            "generated_at": "2026-09-16T14:50:00Z",
            "result": {
                "deadline_minutes": 5,
                "compatibility_warning": {
                    "code": "dayz_linux_130_messages_xml_suspected",
                    "version": "1.30.164289.70",
                    "upstream_issue": "DZG-2653",
                },
            },
        }
        worker._native_timeout_history = (
            lambda run, event, started, now: (event, "native-shutdown-timeout")
        )
        report = worker.tick(
            now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc)
        )
        self.assertEqual(report["native_shutdown_timeouts"], 1)
        self.assertEqual(repo.finished[-1]["error_code"], "native_shutdown_timeout")
        self.assertIn("DZG-2653", repo.finished[-1]["error_detail"])
        self.assertIn("not proof of cause", repo.finished[-1]["error_detail"])
        self.assertFalse(any(cmd["action"] in {"stop", "start"} for cmd in life.enqueued))

    def test_completed_stop_probe_before_timeout_is_accepted(self):
        run = run_state()
        run["event"]["native_shutdown"] = {
            "started_at": "2026-09-16T14:59:00Z",
            "command_id": "native-probe",
            "status": "checking",
        }
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "running")
        complete(life, "native-probe", "stopped")
        worker._prepare_next_native_restart = (
            lambda run, event, now, result: (event, False)
        )
        report = worker.tick(
            now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc)
        )
        self.assertEqual(report["native_shutdown_timeouts"], 0)
        self.assertEqual(report["native_shutdowns"], 1)
        self.assertEqual(repo.current["event"]["native_shutdown"]["status"], "completed")
        self.assertEqual([item["action"] for item in life.enqueued], ["status"])

    def test_running_with_replaced_pid_requires_proven_native_transition(self):
        run = run_state()
        run["event"]["native_shutdown"] = {
            "started_at": "2026-09-16T14:59:00Z",
            "command_id": "native-probe",
            "status": "checking",
            "initial_pid": 3738932,
        }
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "running")
        complete(life, "native-probe", "running")
        life.states["native-probe"]["result"]["result"]["adapter_state"] = {
            "main_pid": 224240, "active_state": "active"
        }
        report = worker.tick(
            now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc)
        )
        self.assertEqual(report["native_shutdowns"], 0)
        self.assertEqual(report["starts"], 0)
        self.assertIn(repo.current["event"]["native_shutdown"]["status"], {"waiting", "checking"})
        self.assertTrue(all(item["action"] == "status" for item in life.enqueued))

    def test_delayed_pending_probe_does_not_trigger_duplicate_commands(self):
        run = run_state()
        run["event"]["native_shutdown"] = {
            "started_at": "2026-09-16T14:59:00Z",
            "command_id": "native-probe",
            "status": "checking",
        }
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "running")
        life.states["native-probe"] = {
            "command_id": "native-probe", "status": "delivered"
        }
        report = worker.tick(
            now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc)
        )
        self.assertEqual(report["native_shutdown_checks"], 0)
        self.assertEqual(report["native_shutdowns"], 0)
        self.assertEqual(life.enqueued, [])
        self.assertEqual(repo.current["status"], "running")

    def test_untrusted_claim_cannot_override_native_shutdown_timeout(self):
        # Production-like timeline: previous PID stopped at 12:36:11Z,
        # replacement started at 12:36:19Z, next probe saw only 'running'.
        # 'verified_transition' must eventually be populated from trusted
        # lifecycle evidence; an arbitrary PID change is not sufficient.
        run = run_state()
        run["event"]["native_shutdown"] = {
            "started_at": "2026-10-14T12:33:10Z",
            "expected_shutdown_at": "2026-10-14T12:33:10Z",
            "command_id": "native-probe",
            "initial_pid": 3738932,
            "verified_transition": {
                "old_pid": 3738932,
                "new_pid": 224240,
                "stopped_at": "2026-10-14T12:36:11Z",
                "restarted_at": "2026-10-14T12:36:19Z",
                "source": "trusted-systemd-lifecycle",
            },
        }
        repo, life, worker = self.make_worker(run)
        complete(life, "pre", "running")
        complete(life, "native-probe", "running")
        life.states["native-probe"]["result"]["result"]["adapter_state"] = {
            "main_pid": 224240, "active_state": "active"
        }
        report = worker.tick(
            now=datetime(2026, 10, 14, 12, 37, 15, tzinfo=timezone.utc)
        )
        self.assertEqual(report["native_shutdown_timeouts"], 0)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(repo.current["stage"], "checking-native-shutdown-history")
        self.assertNotIn("stop", [item["action"] for item in life.enqueued])

    def test_already_stopped_native_instance_does_not_enqueue_stop(self):
        run = run_state()
        repo, life, worker = self.make_worker(run)

        complete(life, "pre", "stopped")

        # Prevent this test from entering preparation of the next cycle;
        # the assertion concerns recognition of native self-shutdown.
        worker._prepare_next_native_restart = (
            lambda run, event, now, result: (event, False)
        )

        report = worker.tick(
            now=datetime(2026, 9, 16, 15, 0, 5, tzinfo=timezone.utc)
        )

        actions = [item["action"] for item in life.enqueued]

        self.assertNotIn("stop", actions)
        self.assertEqual(report["skipped"], 0)
        self.assertEqual(repo.current["status"], "running")


if __name__ == "__main__":
    unittest.main()
