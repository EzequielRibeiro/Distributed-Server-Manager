"""Privileged publication contract; no system services or root writes in tests."""
from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT/"agents"/"common", ROOT/"agents"/"linux"/"runtime"):
    sys.path.insert(0, str(path))
import dayz_interval_prestart_publish as publisher
from dayz_interval_prestart_publish import _check_context, _check_unit_file, _atomic_write
from dayz_interval_boot_observation import read_ticket


class DayZIntervalPreStartPublishTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.owner = os.geteuid()
        self.now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
        self.ticket = {
            "kind":"CapivaraDayZIntervalPreStart", "instance_id":"dayz-002",
            "agent_id":"agent-a", "preparation_command_id":"prep",
            "boot_id":"a"*32, "invocation_id":"b"*32,
            "pre_start_monotonic_us":1_000_000, "created_at":self.now.isoformat(),
            "interval_policy":{"schedule_mode":"interval","interval_seconds":28800,"policy_revision":7},
            "configuration_sha256":"c"*64,"mission":"namalsk",
        }
        self.unit = "capivara-instance-dayz-002.service"
        self.snapshot = {"Id":self.unit,"LoadState":"loaded","ActiveState":"activating",
                         "SubState":"start-pre","MainPID":"0","ControlPID":"555",
                         "InvocationID":"b"*32,"FragmentPath":str(self.root/self.unit)}

    def check(self, *, ticket=None, snapshot=None, boot_id="a"*32, monotonic_us=1_000_000, now=None):
        _check_context(ticket or self.ticket, snapshot or self.snapshot, boot_id=boot_id,
                       monotonic_us=monotonic_us, now=now or self.now)

    def test_only_matching_activating_pre_start_can_publish(self):
        self.check()
        for key,value in (("ActiveState","active"),("SubState","running"),("MainPID","555"),
                          ("InvocationID","d"*32),("ControlPID","0"),("Id","foreign.service")):
            with self.subTest(key=key),self.assertRaises(ValueError):
                self.check(snapshot={**self.snapshot,key:value})
        with self.assertRaises(ValueError):
            self.check(boot_id="d"*32)
        with self.assertRaises(ValueError):
            self.check(monotonic_us=62_000_000,now=self.now+timedelta(seconds=61))
        with self.assertRaises(ValueError):
            self.check(monotonic_us=2_000_000,now=self.now+timedelta(seconds=30))

    def test_unit_fragment_must_be_owned_and_match_agent(self):
        unit=self.root/self.unit
        unit.write_text("X-Capivara-GeneratedBy=capivara-instance-runtime-v1\n"
                        "X-Capivara-Instance=dayz-002\nX-Capivara-Agent=agent-a\nX-Capivara-Runtime=dayz.stable\n")
        unit.chmod(0o644)
        _check_unit_file(self.ticket,self.snapshot,directory=self.root,owner=self.owner)
        with self.assertRaises(PermissionError):
            _check_unit_file({**self.ticket,"agent_id":"foreign"},self.snapshot,directory=self.root,owner=self.owner)
        unit.chmod(0o666)
        with self.assertRaises(PermissionError):
            _check_unit_file(self.ticket,self.snapshot,directory=self.root,owner=self.owner)
        unit.unlink()
        target=self.root/"foreign"
        target.write_text("foreign")
        unit.symlink_to(target)
        with self.assertRaises(OSError):
            _check_unit_file(self.ticket,self.snapshot,directory=self.root,owner=self.owner)

    def test_atomic_ticket_is_readable_by_heartbeat_and_replaces_without_following_link(self):
        destination=self.root/"dayz-002.json"
        foreign=self.root/"foreign"
        foreign.write_text("unchanged")
        destination.symlink_to(foreign)
        _atomic_write(self.ticket,directory=self.root,owner=self.owner)
        self.assertEqual(foreign.read_text(),"unchanged")
        self.assertFalse(destination.is_symlink())
        self.assertEqual(destination.stat().st_mode & 0o777,0o644)
        self.assertEqual(read_ticket("dayz-002",directory=self.root,owner=self.owner),self.ticket)
        replacement={**self.ticket,"invocation_id":"d"*32}
        _atomic_write(replacement,directory=self.root,owner=self.owner)
        self.assertEqual(read_ticket("dayz-002",directory=self.root,owner=self.owner),replacement)
        self.assertEqual(list(self.root.glob(".ticket-*")),[])

    def test_publication_is_root_only_and_checks_live_invocation_twice(self):
        with patch.object(publisher.os,"geteuid",return_value=1000), patch.object(publisher,"_snapshot") as snapshot:
            with self.assertRaises(PermissionError):
                publisher.publish_prestart_ticket(self.ticket)
            snapshot.assert_not_called()
        with patch.object(publisher.os,"geteuid",return_value=0), \
             patch.object(publisher.Path,"read_text",return_value="a"*32), \
             patch.object(publisher.time,"monotonic_ns",return_value=1_000_000_000), \
             patch.object(publisher,"datetime") as clock, \
             patch.object(publisher,"_check_unit_file"), \
             patch.object(publisher,"_snapshot",side_effect=[self.snapshot,{**self.snapshot,"ControlPID":"556"}]), \
             patch.object(publisher,"_atomic_write") as output:
            clock.now.return_value=self.now
            clock.fromisoformat.side_effect=datetime.fromisoformat
            with self.assertRaisesRegex(ValueError,"identity changed"):
                publisher.publish_prestart_ticket(self.ticket)
            output.assert_not_called()

    def test_unsafe_directory_and_oversized_ticket_rejected(self):
        self.root.chmod(0o777)
        with self.assertRaises(PermissionError):
            _atomic_write(self.ticket,directory=self.root,owner=self.owner)
        self.root.chmod(0o700)
        with self.assertRaises(ValueError):
            _atomic_write({**self.ticket,"mission":"x"*9000},directory=self.root,owner=self.owner)
        self.assertFalse((self.root/"dayz-002.json").exists())


if __name__=="__main__": unittest.main()
