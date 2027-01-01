"""Offline-window ownership survives Agent process loss and failed preparation."""
from datetime import datetime, timezone
from pathlib import Path
import json
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
for path in (ROOT/"agents"/"common",ROOT/"agents"/"linux"/"runtime"):
    sys.path.insert(0,str(path))
from dayz_interval_reconcile_fence import hold,is_held,release_after_explicit_start,authorized_prestart_ticket
import dayz_interval_prestart_test


class IntervalFenceTest(unittest.TestCase):
    def test_pending_and_authorized_fence_persist_and_only_explicit_release_clears(self):
        with tempfile.TemporaryDirectory() as temp:
            record={"instance_id":"dayz-002","agent_id":"a","game_id":"dayz"}
            policy={"schedule_mode":"interval","interval_seconds":28800,"policy_revision":7}
            self.assertFalse(is_held(temp,record))
            hold(temp,record,"p",policy)
            self.assertTrue(is_held(temp,record))
            hold(temp,record,"p",policy,authorized=True)
            self.assertTrue(is_held(temp,record))
            path=Path(temp)/"dayz-interval-start-fences"/"dayz-002.json"
            self.assertTrue(json.loads(path.read_text())["authorized"])
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            path.write_text("corrupted")
            self.assertTrue(is_held(temp,record))
            self.assertFalse(is_held(temp,{**record,"game_id":"minecraft"}))
            self.assertFalse(is_held(temp,{**record,"instance_id":"dayz-003"}))
            release_after_explicit_start(temp,record)
            self.assertFalse(is_held(temp,record))

    def test_prestart_requires_authorized_current_receipt_not_pending(self):
        fixture=dayz_interval_prestart_test.DayZIntervalPreStartTest()
        fixture.setUp()
        try:
            with tempfile.TemporaryDirectory() as temp:
                policy=fixture.history["result"]["interval_policy"]
                def ticket():
                    return authorized_prestart_ticket(temp,fixture.record,fixture.history,
                        boot_id="a"*32,invocation_id="b"*32,monotonic_us=1000,
                        created_at=datetime.now(timezone.utc))
                hold(temp,fixture.record,"p",policy)
                with self.assertRaises(ValueError):ticket()
                hold(temp,fixture.record,"p",policy,authorized=True)
                self.assertEqual(ticket()["interval_policy"]["interval_seconds"],28800)
                hold(temp,fixture.record,"different",policy,authorized=True)
                with self.assertRaises(ValueError):ticket()
        finally:fixture.tearDown()


if __name__=="__main__":unittest.main()
