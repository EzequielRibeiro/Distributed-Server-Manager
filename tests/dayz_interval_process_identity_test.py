"""Process identity regressions independent of a live systemd host."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "database"))
from dayz_interval_process_identity import interval_process_identity


class DayZIntervalProcessIdentityTest(unittest.TestCase):
    boot = "b" * 32
    invocation = "a" * 32
    start = 5_000_000
    pid = 1069
    interval = 28800

    def setUp(self):
        self.binding = {"boot_id": self.boot, "invocation_id": self.invocation,
                        "main_start_monotonic_us": self.start, "main_pid": self.pid,
                        "interval_seconds": self.interval}
        self.running = {"available": True, "boot_id": self.boot,
                        "active_state": "active", "main_pid": self.pid,
                        "exec_main_pid": self.pid, "invocation_id": self.invocation,
                        "main_start_monotonic_us": self.start, "main_exit_monotonic_us": None}
        end = self.start + self.interval * 1_000_000
        self.stopped = {**self.running, "active_state": "inactive", "main_pid": None,
                        "invocation_id": None, "main_exit_monotonic_us": end,
                        "observed_monotonic_us": end + 5_000_000,
                        "result": "success", "exec_main_code": "1", "exec_main_status": "0"}

    def test_matching_live_process(self):
        self.assertEqual(interval_process_identity(self.binding,self.running,"running"), "same-running")

    def test_clean_exit_with_cleared_invocation(self):
        for invocation in (None, "", "0"*32, self.invocation):
            self.assertEqual(interval_process_identity(self.binding,
                {**self.stopped,"invocation_id":invocation},"stopped"), "same-exited")

    def test_reboot_invalidates_even_reused_pid_and_timestamps(self):
        for state, observed in ((self.running,"running"),(self.stopped,"stopped")):
            self.assertEqual(interval_process_identity(self.binding,{**state,"boot_id":"c"*32},observed),"boot-changed")

    def test_replacement_process_or_missing_retained_evidence(self):
        for key, value in (("exec_main_pid",999),("main_start_monotonic_us",self.start+1),
                           ("invocation_id","c"*32),("boot_id",None),("main_exit_monotonic_us",None)):
            with self.subTest(key=key):
                self.assertEqual(interval_process_identity(self.binding,{**self.stopped,key:value},"stopped"),"unverified")

    def test_clean_exit_early_or_late_not_authorized(self):
        for seconds in (self.interval-60,self.interval+241):
            end=self.start+seconds*1_000_000
            self.assertEqual(interval_process_identity(self.binding,
                {**self.stopped,"main_exit_monotonic_us":end,"observed_monotonic_us":end+1},"stopped"),"exit-outside-window")

    def test_unclean_exit_not_authorized(self):
        for key,value in (("exec_main_code","2"),("exec_main_status","9"),("result","timeout"),("stop_failure","unsafe")):
            self.assertEqual(interval_process_identity(self.binding,{**self.stopped,key:value},"stopped"),"unclean-exit")

    def test_inactive_without_retained_exit_never_arms(self):
        self.assertEqual(interval_process_identity(self.binding,{**self.stopped,"exec_main_pid":None},"stopped"),"unverified")

    def test_no_binding_boot_identity_rejects_legacy(self):
        old={k:v for k,v in self.binding.items() if k!="boot_id"}
        self.assertEqual(interval_process_identity(old,self.running,"running"),"unverified")


if __name__ == "__main__":
    unittest.main()
