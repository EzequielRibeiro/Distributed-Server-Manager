"""Trusted boot ticket collection and bounded authenticated heartbeat transport."""
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
for path in (ROOT/"agents"/"common", ROOT/"agents"/"linux"/"runtime", ROOT/"database"):
    sys.path.insert(0,str(path))
from dayz_interval_boot_observation import read_ticket, boot_observation
from dayz_interval_boot_recovery import apply_heartbeat_boot_observations
import dayz_interval_prestart_test


class TicketTransportTest(unittest.TestCase):
    def test_trusted_ticket_and_symlink_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); root.chmod(0o755)
            path=root/"i.json"; path.write_text('{"kind":"ticket"}'); path.chmod(0o644)
            self.assertEqual(read_ticket("i",directory=root,owner=os.getuid()),{"kind":"ticket"})
            path.chmod(0o666)
            self.assertIsNone(read_ticket("i",directory=root,owner=os.getuid()))
            path.unlink(); path.symlink_to("/etc/passwd")
            self.assertIsNone(read_ticket("i",directory=root,owner=os.getuid()))
            self.assertIsNone(read_ticket("../i",directory=root,owner=os.getuid()))
            path.unlink(); os.mkfifo(path)
            self.assertIsNone(read_ticket("i",directory=root,owner=os.getuid()))

    def test_live_observation_requires_ticket_boot_and_unchanged_xml(self):
        fixture=dayz_interval_prestart_test.DayZIntervalPreStartTest()
        fixture.setUp()
        try:
            fixture.record["adapter"]="systemd"
            ticket=fixture.ticket()
            process={"adapter":"systemd","available":True,"active_state":"active","main_pid":2,
                     "exec_main_pid":2,"boot_id":ticket["boot_id"],"invocation_id":ticket["invocation_id"],
                     "main_start_monotonic_us":2000,"observed_monotonic_us":3000}
            def collect(t=ticket):
                return boot_observation(fixture.record,process,ticket=t,observed_at=datetime.now(timezone.utc))
            self.assertEqual(collect()["pre_start"],ticket)
            self.assertIsNone(collect(None))
            process["boot_id"]="c"*32
            self.assertIsNone(collect())
            process["boot_id"]=ticket["boot_id"]
            path=Path(fixture.plan.messages_path)
            path.write_text(path.read_text().replace("<deadline>480</deadline>","<deadline>125</deadline>"))
            self.assertIsNone(collect())
        finally:fixture.tearDown()

    def test_authenticated_full_heartbeat_only_and_duplicate_rejection(self):
        now=datetime.now(timezone.utc)
        item={"instance_id":"i","agent_id":"a","pre_start":{"preparation_command_id":"p"},"process":{}}
        def apply(items, **kwargs):
            return apply_heartbeat_boot_observations(None,agent_id="a",now=now,
                body={"dayz_interval_boot_observations":items,**kwargs})
        with patch("dayz_interval_boot_recovery.persist_boot_recovery",return_value={"bound":True}) as persist:
            self.assertEqual(apply([item],result_flush=True),0)
            self.assertEqual(apply([item,item]),0)
            self.assertEqual(apply([dict(item,agent_id="other")]),0)
            self.assertEqual(apply([item]*65),0)
            persist.assert_not_called()
            self.assertEqual(apply([item]),1)
            persist.assert_called_once_with(None,agent_id="a",observation=item,now=now)


if __name__=="__main__":unittest.main()
