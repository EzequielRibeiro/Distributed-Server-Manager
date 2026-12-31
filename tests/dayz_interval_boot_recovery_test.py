"""Boot recovery requires new-boot pre-start evidence, not a live PID alone."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
import sqlite3
import json
from types import SimpleNamespace
from contextlib import contextmanager

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"database"))
from dayz_interval_boot_recovery import boot_recovery_binding, persist_boot_recovery


class DayZIntervalBootRecoveryTest(unittest.TestCase):
    now=datetime(2026,12,30,20,0,0,tzinfo=timezone.utc)

    def fixture(self):
        typed={"schedule_mode":"interval","interval_seconds":28800,"policy_revision":7}
        policy={"enabled":True,"schedule_mode":"interval","interval_seconds":28800,"revision":7}
        old={"instance_id":"i","agent_id":"a","preparation_command_id":"p","start_command_id":"s",
             "policy_revision":7,"interval_seconds":28800,"boot_id":"a"*32,"invocation_id":"b"*32,
             "main_pid":1069,"main_start_monotonic_us":2000000,
             "started_at":"2026-12-30T16:00:00Z","effective_due_at":"2026-12-31T00:00:00Z"}
        digest="1"*64
        prep={"status":"completed","strategy":"dayz-shutdown-messages","command_id":"p","instance_id":"i","agent_id":"a",
              "result":{"controller_interval_binding":old,"result":{"kind":"CapivaraDayZNativeRestartPrepared",
              "materialized":True,"interval_policy":typed,"deadline_minutes":480,"configuration_sha256":digest,"mission":"namalsk"}}}
        ticket={"kind":"CapivaraDayZIntervalPreStart","instance_id":"i","agent_id":"a",
                "preparation_command_id":"p","interval_policy":typed,"configuration_sha256":digest,
                "mission":"namalsk","boot_id":"c"*32,"invocation_id":"d"*32,
                "pre_start_monotonic_us":1000000,"created_at":(self.now-timedelta(seconds=29)).isoformat()}
        obs={"kind":"CapivaraDayZIntervalBootObservation","instance_id":"i","agent_id":"a",
             "pre_start":ticket,"configuration_sha256":digest,"observed_at":self.now.isoformat(),
             "process":{"available":True,"active_state":"active","main_pid":1069,"exec_main_pid":1069,
                        "main_start_monotonic_us":2000000,"observed_monotonic_us":30000000,
                        "main_exit_monotonic_us":None,"boot_id":"c"*32,"invocation_id":"d"*32}}
        return policy,old,prep,obs

    def recover(self,fixture):
        return boot_recovery_binding(*fixture,now=self.now)

    def test_new_boot_start_reanchors_480_minutes(self):
        value=self.recover(self.fixture())
        self.assertEqual(value["started_at"],"2026-12-30T19:59:32Z")
        self.assertEqual(value["effective_due_at"],"2026-12-31T03:59:32Z")
        self.assertEqual(value["boot_recovery"]["previous_boot_id"],"a"*32)

    def test_status_without_prestart_proof_cannot_arm(self):
        p,b,prep,obs=self.fixture()
        obs.pop("pre_start")
        with self.assertRaises(ValueError):self.recover((p,b,prep,obs))

    def test_wrong_policy_or_config_rejected(self):
        for field,value in (("configuration_sha256","2"*64),("interval_policy",{"interval_seconds":7200}),
                            ("mission","other"),("preparation_command_id","old")):
            p,b,prep,obs=self.fixture();obs["pre_start"][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):self.recover((p,b,prep,obs))

    def test_same_boot_or_invocation_cannot_reanchor(self):
        for field,key in (("boot_id","boot_id"),("invocation_id","invocation_id")):
            p,b,prep,obs=self.fixture()
            obs["pre_start"][field]=obs["process"][field]=b[key]
            with self.subTest(field=field),self.assertRaises(ValueError):self.recover((p,b,prep,obs))

    def test_post_start_ticket_or_stale_observation_rejected(self):
        p,b,prep,obs=self.fixture();obs["pre_start"]["pre_start_monotonic_us"]=3000000
        with self.assertRaises(ValueError):self.recover((p,b,prep,obs))
        p,b,prep,obs=self.fixture();obs["observed_at"]=(self.now-timedelta(minutes=2)).isoformat()
        with self.assertRaises(ValueError):self.recover((p,b,prep,obs))

    def test_policy_revision_changed_rejects_boot(self):
        p,b,prep,obs=self.fixture();p["revision"]=8
        with self.assertRaises(ValueError):self.recover((p,b,prep,obs))

    def test_atomic_persistence_and_duplicate_rejection(self):
        p,b,prep,obs=self.fixture()
        with sqlite3.connect(":memory:") as db:
            db.row_factory=sqlite3.Row
            db.executescript("""
                CREATE TABLE instances(id TEXT,agent_id TEXT,game_id TEXT);
                CREATE TABLE instance_maintenance_policy(instance_id TEXT,enabled INTEGER,schedule_mode TEXT,interval_seconds INTEGER,revision INTEGER);
                CREATE TABLE instance_maintenance_state(instance_id TEXT,active_run_id TEXT,next_due_at TEXT,last_error TEXT,updated_at TEXT);
                CREATE TABLE agent_instance_commands(command_id TEXT,instance_id TEXT,action TEXT,status TEXT);
                CREATE TABLE native_restart_commands(command_id TEXT,instance_id TEXT,agent_id TEXT,strategy TEXT,status TEXT,due_at TEXT,result_json TEXT,updated_at TEXT);
            """)
            db.execute("INSERT INTO instances VALUES ('i','a','dayz')")
            db.execute("INSERT INTO instance_maintenance_policy VALUES ('i',1,'interval',28800,7)")
            db.execute("INSERT INTO instance_maintenance_state VALUES ('i',NULL,?,NULL,NULL)",(b["effective_due_at"],))
            db.execute("INSERT INTO native_restart_commands VALUES ('p','i','a','dayz-shutdown-messages','completed',?,?,NULL)",
                       (b["effective_due_at"],json.dumps(prep["result"])))
            @contextmanager
            def session(transaction=False):
                with db:yield db
            repo=SimpleNamespace(dialect=SimpleNamespace(placeholder="?"),backend=SimpleNamespace(name="sqlite"),session=session)
            def apply(aid="a"):
                return persist_boot_recovery(repo,agent_id=aid,observation=obs,now=self.now)
            self.assertIsNone(apply("other"))
            db.execute("INSERT INTO agent_instance_commands VALUES ('s2','i','stop','queued')")
            self.assertIsNone(apply())
            db.execute("DELETE FROM agent_instance_commands")
            db.execute("UPDATE instance_maintenance_state SET active_run_id='r'")
            self.assertIsNone(apply())
            db.execute("UPDATE instance_maintenance_state SET active_run_id=NULL")
            binding=apply()
            self.assertEqual(binding["effective_due_at"],"2026-12-31T03:59:32Z")
            self.assertEqual(db.execute("SELECT next_due_at FROM instance_maintenance_state").fetchone()[0],binding["effective_due_at"])
            row=db.execute("SELECT due_at,result_json FROM native_restart_commands").fetchone()
            self.assertEqual(row["due_at"],binding["effective_due_at"])
            self.assertEqual(json.loads(row["result_json"])["result"],prep["result"]["result"])
            self.assertIsNone(apply())

    def scheduled_fixture(self,*,schedule=True):
        # Real baseline SQLite, actual scheduling repository and authenticated
        # proof persistence; no fake maintenance/session implementation.
        from agent_instance_runtime_lifecycle_arbitration_test import AgentInstanceRuntimeLifecycleArbitrationTest
        from maintenance_repository import MaintenanceRepository
        from core.maintenance_platform import maintenance_event
        fixture=AgentInstanceRuntimeLifecycleArbitrationTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        repo=MaintenanceRepository(fixture.backend)
        iid,aid=fixture.instance_ids[0],fixture.agent_id
        policy,old,prep,obs=self.fixture()
        for item in (old,prep,obs,obs["pre_start"]):
            item.update(instance_id=iid,agent_id=aid)
        old.update(started_at="2026-12-30T08:00:00Z",effective_due_at="2026-12-30T16:00:00Z")
        repo.set_policy(iid,{"enabled":True,"schedule_mode":"interval","interval_seconds":28800},now=self.now)
        with fixture.backend.transaction() as db:
            db.execute("UPDATE instance_maintenance_policy SET revision=7 WHERE instance_id=?",(iid,))
            db.execute("UPDATE instance_maintenance_state SET next_due_at=? WHERE instance_id=?",(old["effective_due_at"],iid))
            db.execute("INSERT INTO native_restart_commands(command_id,agent_id,instance_id,game_id,strategy,due_at,status,result_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       ("p",aid,iid,"dayz",prep["strategy"],old["effective_due_at"],"completed",json.dumps(prep["result"]),old["started_at"],old["started_at"]))
        rid=repo.ensure_run(iid,now=self.now)["run_id"] if schedule else None
        event=maintenance_event(repo.policy(iid),{"native_countdown":True})
        if rid:
            repo.set_event(rid,event)
            repo.mark_preflight(rid,"preflight")
        def apply(observation=obs):
            return persist_boot_recovery(repo,agent_id=aid,observation=observation,now=self.now)
        return fixture,repo,iid,rid,event,old,obs,apply

    def test_reconciler_wins_first_then_authenticated_heartbeat_recovers(self):
        fixture,repo,iid,rid,event,old,obs,apply=self.scheduled_fixture()
        from maintenance_repository import BOOT_RECOVERY_PENDING
        # The old scheduler won the lock and initially blocks the heartbeat.
        self.assertIsNone(apply())
        failed=repo.finish(rid,success=False,error_code="native_interval_boot_changed",error_detail="verified new boot",now=self.now)
        self.assertEqual(failed["status"],"failed")
        before=repo.snapshot(iid)["state"]
        self.assertEqual(before["next_due_at"],old["effective_due_at"])
        self.assertTrue(before["last_error"].startswith(BOOT_RECOVERY_PENDING+":"))
        self.assertIsNone(before["active_run_id"])
        self.assertNotIn(iid,repo.candidates(now=self.now))
        self.assertIsNone(repo.ensure_run(iid,now=self.now))
        invalid=deepcopy(obs);invalid["configuration_sha256"]="2"*64
        self.assertIsNone(apply(invalid))
        self.assertEqual(repo.snapshot(iid)["state"],before)
        binding=apply()
        self.assertEqual(binding["effective_due_at"],"2026-12-31T03:59:32Z")
        state=repo.snapshot(iid)["state"]
        self.assertEqual(state["next_due_at"],binding["effective_due_at"])
        self.assertIsNone(state["last_error"])
        # Late duplicate completion cannot overwrite the reanchored binding.
        repo.finish(rid,success=True,now=self.now+timedelta(minutes=1))
        self.assertEqual(repo.snapshot(iid)["state"],state)
        self.assertEqual(repo.run(rid)["status"],"failed")
        self.assertIsNone(apply())

    def test_heartbeat_wins_first_old_candidate_cannot_open_run(self):
        fixture,repo,iid,rid,event,old,obs,apply=self.scheduled_fixture(schedule=False)
        self.assertIn(iid,repo.candidates(now=self.now))
        self.assertIsNotNone(apply())
        # Candidate snapshot taken before heartbeat is no longer authoritative.
        self.assertIsNone(repo.ensure_run(iid,now=self.now))

    def test_boot_change_after_work_does_not_auto_recover(self):
        fixture,repo,iid,rid,event,old,obs,apply=self.scheduled_fixture()
        from maintenance_repository import BOOT_RECOVERY_UNSAFE
        event["pending_work"]=[{"kind":"game-update","ref":"dayz","status":"activated","transaction_id":"tx"}]
        repo.update_event(rid,event,stage="game-update-activated")
        repo.finish(rid,success=False,error_code="native_interval_boot_changed",error_detail="verified new boot",now=self.now)
        state=repo.snapshot(iid)["state"]
        self.assertTrue(state["last_error"].startswith(BOOT_RECOVERY_UNSAFE+":"))
        self.assertIsNone(apply())
        self.assertNotIn(iid,repo.candidates(now=self.now))
        self.assertIsNone(repo.ensure_run(iid,now=self.now))
        self.assertEqual(repo.snapshot(iid)["state"],state)

    def test_boot_change_after_lifecycle_dispatch_does_not_auto_recover(self):
        fixture,repo,iid,rid,event,old,obs,apply=self.scheduled_fixture()
        from maintenance_repository import BOOT_RECOVERY_UNSAFE
        repo.mark_start(rid,"start")
        # Even an incorrectly early stage cannot hide an existing mutation.
        repo.update_event(rid,event,stage="preflight")
        repo.finish(rid,success=False,error_code="native_interval_boot_changed",now=self.now)
        self.assertTrue(repo.snapshot(iid)["state"]["last_error"].startswith(BOOT_RECOVERY_UNSAFE+":"))
        self.assertIsNone(apply())

    def test_non_boot_failure_retains_normal_scheduling(self):
        fixture,repo,iid,rid,event,old,obs,apply=self.scheduled_fixture()
        repo.finish(rid,success=False,error_code="native_restart_unarmed",error_detail="not armed",now=self.now)
        state=repo.snapshot(iid)["state"]
        self.assertEqual(state["last_error"],"not armed")
        self.assertEqual(state["next_due_at"],"2026-12-31T04:00:00Z")
        self.assertIsNone(apply())

    def test_replay_rejected_after_binding_changed(self):
        p,b,prep,obs=self.fixture();replacement=self.recover((p,b,prep,obs))
        prep["result"]["controller_interval_binding"]=replacement
        with self.assertRaises(ValueError):self.recover((p,replacement,prep,obs))


if __name__=="__main__":unittest.main()
