"""Agent/Hybrid scope selection, real unprivileged validator and safe staging."""
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
RUNTIME=ROOT/"agents/linux/runtime"
COMMON=ROOT/"agents/common"
PRESTART=ROOT/"agents/linux/prestart"
for directory in (RUNTIME,COMMON):
    if str(directory) not in sys.path:sys.path.insert(0,str(directory))
import dayz_interval_prestart_test
import dayz_interval_prestart_publish as publisher
from dayz_interval_reconcile_fence import hold,is_held,revoke_prestart_authorization,release_after_explicit_start

def _module(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    value=importlib.util.module_from_spec(spec);spec.loader.exec_module(value)
    return value

broker=_module("scope_broker",PRESTART/"broker.py")
stage=_module("scope_stage",PRESTART/"stage.py")
validator=_module("scope_validator",PRESTART/"validate.py")


class ScopeTest(unittest.TestCase):
    def setUp(self):
        self.fixture=dayz_interval_prestart_test.DayZIntervalPreStartTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.state=Path(self.fixture.temp.name)/"agent"
        self.state.mkdir(mode=0o700)
        self.config=self.state/"agent.json"
        self.config.write_text(json.dumps({"agent_id":"a"}))
        self.record={**self.fixture.record,"adapter":"systemd"}
        self.policy=self.fixture.history["result"]["interval_policy"]
        for dir_,key,obj in (("instances","i",self.record),("dayz-native-restart-history","p",self.fixture.history)):
            path=self.state/dir_;path.mkdir(mode=0o700)
            (path/(key+".json")).write_text(json.dumps(obj))
        self.snapshot=Path(self.fixture.temp.name)/"snapshot"
        self.snapshot.mkdir()
        for source in (PRESTART/"validate.py",RUNTIME/"dayz_interval_reconcile_fence.py",
                       COMMON/"dayz_interval_prestart.py",COMMON/"dayz_messages.py"):
            shutil.copyfile(source,self.snapshot/source.name)

    def child(self,agent_id="a"):
        return subprocess.run(
            [sys.executable,"-I","-B",str(self.snapshot/"validate.py"),"i","b"*32,
             agent_id,str(self.state),str(self.config)],capture_output=True,check=False,
            env={"PATH":"/usr/bin:/bin","LC_ALL":"C"},timeout=8)

    @unittest.skipIf(os.geteuid()==0,"requires real unprivileged validator identity")
    def test_staged_validator_uses_exact_owner_and_authorized_files(self):
        def value(agent_id="a"):
            r=self.child(agent_id);self.assertEqual(r.returncode,0,r.stderr);return json.loads(r.stdout)
        self.assertEqual(value("other"),{"status":"not-owner"})
        self.assertEqual(value(),{"status":"no-ticket"})
        hold(self.state,self.record,"p",self.policy)
        self.assertEqual(value(),{"status":"no-ticket"})
        hold(self.state,self.record,"p",self.policy,authorized=True)
        ticket=value()["ticket"]
        self.assertEqual(ticket["agent_id"],"a")
        self.assertEqual(ticket["interval_policy"],self.policy)
        self.assertEqual(ticket["configuration_sha256"],self.fixture.history["result"]["configuration_sha256"])
        revoke_prestart_authorization(self.state,self.record)
        self.assertTrue(is_held(self.state,self.record))
        self.assertEqual(value(),{"status":"no-ticket"})
        release_after_explicit_start(self.state,self.record)
        self.assertFalse(is_held(self.state,self.record))

    @unittest.skipIf(os.geteuid()==0,"requires real unprivileged validator identity")
    def test_staged_validator_rejects_changed_xml_and_symlink_records(self):
        hold(self.state,self.record,"p",self.policy,authorized=True)
        xml=Path(self.fixture.plan.messages_path)
        xml.write_text(xml.read_text().replace("<deadline>480</deadline>","<deadline>125</deadline>"))
        failed=self.child()
        self.assertNotEqual(failed.returncode,0)
        self.assertRegex(failed.stderr.decode(),r"^validator rejected: \w+ at [\w<>]+:\d+\n$")
        self.assertNotIn(str(xml).encode(),failed.stderr)
        original=self.state/"instances"/"i.json"
        moved=original.with_suffix(".old")
        original.rename(moved);original.symlink_to(moved)
        self.assertNotEqual(self.child().returncode,0)

    def run_broker(self,results,*,changed=False):
        first={"Id":"capivara-instance-i.service","InvocationID":"b"*32}
        fresh={**first,"ControlPID":"changed"} if changed else first
        scopes=[{"control_user":"capivara-agent","state_dir":"/state/a","config_path":"/config/a"},
                {"control_user":"capivara","state_dir":"/state/b","config_path":"/config/b"}]
        a,b=socket.socketpair()
        with a,b,patch.object(broker,"trusted_code"),patch.object(broker,"check_peer",return_value="b"*32), \
             patch.object(broker,"_scope",side_effect=scopes),patch.object(broker,"agent_ticket",side_effect=results) as validate, \
             patch.object(publisher,"_snapshot",side_effect=[first,fresh]),patch.object(publisher,"_owned_unit_agent",return_value="a"), \
             patch.object(publisher,"publish_prestart_ticket") as publish:
            b.sendall(b'{"instance_id":"i"}\n');b.shutdown(socket.SHUT_WR)
            broker.handle(a)
            return publish.call_count,validate.call_args_list

    def test_exactly_one_owner_can_publish_from_either_role(self):
        ticket={"status":"ticket","ticket":{"instance_id":"i","agent_id":"a","invocation_id":"b"*32}}
        for results in ([ticket,{"status":"not-owner"}],[{"status":"not-owner"},ticket]):
            count,calls=self.run_broker(results)
            self.assertEqual(count,1)
            self.assertEqual(calls[0].kwargs["agent_id"],"a")
            self.assertEqual(calls[1].kwargs["state_dir"],"/state/b")
        self.assertEqual(self.run_broker([{"status":"not-owner"},{"status":"no-ticket"}])[0],0)

    def test_duplicate_or_wrong_agent_and_changed_peer_rejected(self):
        ticket={"status":"ticket","ticket":{"instance_id":"i","agent_id":"a","invocation_id":"b"*32}}
        with self.assertRaises(PermissionError):self.run_broker([ticket,ticket])
        with self.assertRaises(PermissionError):self.run_broker([ticket,{"status":"not-owner"}],changed=True)
        with self.assertRaises(ValueError):self.run_broker([{"status":"ticket","ticket":{**ticket["ticket"],"agent_id":"foreign"}},{"status":"not-owner"}])

    def test_validator_account_is_distinct_and_stage_identity_is_not_root(self):
        account=SimpleNamespace(pw_uid=1200,pw_gid=1201,pw_name="control")
        with patch.object(broker.pwd,"getpwnam",return_value=account),patch.object(broker.os,"getgrouplist",return_value=[1201]):
            with self.assertRaises(PermissionError):
                broker.agent_ticket("i","b"*32,"control",peer_uid=1200)
        with patch.object(stage.pwd,"getpwnam",return_value=account),patch.object(stage.os,"getgrouplist",return_value=[1201]):
            scope=stage._scope("hybrid","/opt/dsm/runtime/hybrid-agent-state","/opt/dsm/runtime/hybrid-agent-state/agent.json","capivara")
            self.assertEqual(scope["control_user"],"capivara")
            with self.assertRaises(ValueError):stage._scope("hybrid","/opt/../bad","/cfg","capivara")
        with patch.object(stage.pwd,"getpwnam",return_value=account),patch.object(stage.os,"getgrouplist",return_value=[1201,0]),self.assertRaises(PermissionError):
            stage._scope("standalone","/state","/cfg","control")

    def test_diagnostics_never_emit_raw_errors_or_validator_stderr(self):
        for error in (
            PermissionError("private game XML path"),
            subprocess.CalledProcessError(1,["secret"],stderr=b"private game XML path"),
            subprocess.CalledProcessError(1,["secret"],stderr=b"validator rejected: ValueError at validate:45\n"),
        ):
            try:raise error
            except Exception as exc:message=broker._rejection_diagnostic(exc)
            self.assertNotIn("private game XML path",message)
            self.assertNotIn("secret",message)
        self.assertIn("validator rejected: ValueError at validate:45",message)

    def test_validator_rejects_retained_capabilities_and_root_groups(self):
        status={"CapEff":"0","CapPrm":"0","CapAmb":"0","CapInh":"0","NoNewPrivs":"1"}
        def proc():
            return "\n".join(f"{k}: {v}" for k,v in status.items())
        with patch.object(validator.os,"geteuid",return_value=1200),patch.object(validator.os,"getegid",return_value=1201), \
             patch.object(validator.os,"getgroups",return_value=[1201]),patch.object(validator.Path,"read_text",side_effect=lambda:proc()):
            validator._require_unprivileged()
            for key in ("CapEff","CapPrm","CapAmb"):
                status[key]="80"
                with self.assertRaises(PermissionError):validator._require_unprivileged()
                status[key]="0"
            status["CapInh"]="80";validator._require_unprivileged()
            status["NoNewPrivs"]="0"
            with self.assertRaises(PermissionError):validator._require_unprivileged()
            status["CapInh"]="0"
            with patch.object(validator.os,"getgroups",return_value=[0,1201]),self.assertRaises(PermissionError):
                validator._require_unprivileged()
        unit=(PRESTART/"capivara-dayz-prestart@.service").read_text()
        self.assertIn("CapabilityBoundingSet=CAP_SETUID CAP_SETGID",unit)
        self.assertIn("AmbientCapabilities=CAP_SETUID CAP_SETGID",unit)
        self.assertIn("NoNewPrivileges=yes",unit)

    def test_package_and_staging_assets_do_not_activate_units(self):
        names=("broker.py","client.py","validate.py","stage.py","capivara-dayz-prestart.socket","capivara-dayz-prestart@.service")
        for filename in ("release/build_agent_package.sh","agents/linux/installer/install-agent.sh","agents/linux/updater/updater.py"):
            source=(ROOT/filename).read_text()
            for name in names:self.assertIn(name,source)
        self.assertNotIn("systemctl", (PRESTART/"stage.py").read_text().split("def stage(",1)[1])
        self.assertNotIn("capivara-agent", (PRESTART/"capivara-dayz-prestart@.service").read_text().split("broker.py",1)[1])


if __name__=="__main__":unittest.main()
