"""Local pre-start ticket must describe the exact prepared DayZ files."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"agents"/"common"))
from dayz_interval_prestart import prestart_ticket
from dayz_messages import native_restart_plan, materialize_shutdown_messages_xml, startup_configuration_sha256


class DayZIntervalPreStartTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        root=Path(self.temp.name)
        (root/"mpmissions"/"hardcore.namalsk"/"db").mkdir(parents=True)
        (root/"serverDZ.cfg").write_text('class Missions { class DayZ { template="hardcore.namalsk"; }; };')
        self.record={"instance_id":"i","agent_id":"a","game_id":"dayz",
                     "working_directory":str(root),"arguments":["-config=serverDZ.cfg"]}
        self.plan=native_restart_plan(self.record,480)
        materialize_shutdown_messages_xml(Path(self.plan.messages_path),self.plan.message)
        self.history={"command_id":"p","instance_id":"i","status":"completed","result":{
            "kind":"CapivaraDayZNativeRestartPrepared","materialized":True,
            "mission":self.plan.mission,"deadline_minutes":480,
            "configuration_sha256":startup_configuration_sha256(self.record,480),
            "interval_policy":{"schedule_mode":"interval","interval_seconds":28800,"policy_revision":7}}}

    def tearDown(self):self.temp.cleanup()

    def ticket(self):
        return prestart_ticket(self.record,self.history,boot_id="a"*32,invocation_id="b"*32,
                              monotonic_us=1000,created_at=datetime.now(timezone.utc))

    def test_ticket_preserves_exact_policy_and_configuration(self):
        value=self.ticket()
        self.assertEqual(value["interval_policy"]["interval_seconds"],28800)
        self.assertEqual(value["configuration_sha256"],self.history["result"]["configuration_sha256"])
        self.assertEqual(value["mission"],"hardcore.namalsk")

    def test_xml_edit_after_preparation_rejected(self):
        path=Path(self.plan.messages_path)
        path.write_text(path.read_text().replace("<deadline>480</deadline>","<deadline>125</deadline>"))
        with self.assertRaises(ValueError):self.ticket()

    def test_config_or_argument_change_rejected(self):
        self.record["arguments"].append("-profiles=changed")
        with self.assertRaises(ValueError):self.ticket()

    def test_old_preparation_without_digest_never_attests(self):
        self.history["result"].pop("configuration_sha256")
        with self.assertRaises(ValueError):self.ticket()


if __name__=="__main__":unittest.main()
