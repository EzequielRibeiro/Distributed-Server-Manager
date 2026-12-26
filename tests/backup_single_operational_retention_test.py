"""Single-operational backup retention must wait for committed replacement."""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "database"))
from backup_repository import BackupRepository


class SingleOperationalRetentionTest(unittest.TestCase):
    def setUp(self):
        # The positive cleanup-path tests require the explicit opt-in gate.
        # Production/default behavior is separately covered as non-destructive.
        enabled = patch.dict(os.environ, {
            "DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "1",
        })
        enabled.start()
        self.addCleanup(enabled.stop)
        self.repo = object.__new__(BackupRepository)
        self.repo._workspace_schedule = Mock(return_value={"keep_single_operational": True})
        self.repo.request = Mock(side_effect=lambda *args, **kwargs: {"backup_id": kwargs.get("backup_id")})

    def _jobs(self, latest="new", deletion=None):
        result = [
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": latest,
             "sha256": "a" * 64, "artifact_path": "/backups/new.tar.gz"},
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "old",
             "sha256": "b" * 64, "artifact_path": "/backups/old.tar.gz"},
        ]
        if deletion:
            result.append({"action": "delete", "status": deletion, "backup_id": "old"})
        return result

    def test_queues_only_old_backup_after_replacement_is_committed(self):
        self.repo.list_jobs = Mock(return_value=self._jobs())
        result = self.repo._single_operational_cleanup("instance", "new")
        self.assertEqual(["old"], [j["backup_id"] for j in result])
        self.repo.request.assert_called_once_with("instance", action="delete", backup_id="old",
                                                 reason="operational_retention", requested_by="scheduler")

    def test_manual_and_pending_restore_backups_are_not_pruned(self):
        jobs = self._jobs()
        manual = {**jobs[1], "reason": "customer", "backup_id": "customer-copy"}
        restore = {"action": "restore", "status": "running", "backup_id": "old"}
        self.repo.list_jobs = Mock(return_value=[*jobs, manual, restore])
        self.assertEqual([], self.repo._single_operational_cleanup("instance", "new"))
        self.repo.request.assert_not_called()

    def test_invalid_receipt_does_not_replace_existing_backup(self):
        for field, value in (("size_bytes", 0), ("sha256", "invalid")):
            with self.subTest(field=field):
                jobs = self._jobs()
                jobs[0][field] = value
                self.repo.list_jobs = Mock(return_value=jobs)
                self.assertEqual([], self.repo._single_operational_cleanup("instance", "new"))
        self.repo.request.assert_not_called()

    def test_does_not_cleanup_when_newer_backup_exists(self):
        self.repo.list_jobs = Mock(return_value=self._jobs())
        self.assertEqual([], self.repo._single_operational_cleanup("instance", "old"))
        self.repo.request.assert_not_called()

    def test_does_not_duplicate_pending_or_completed_deletions(self):
        for status in ("pending", "running", "completed"):
            with self.subTest(status=status):
                self.repo.request.reset_mock()
                self.repo.list_jobs = Mock(return_value=self._jobs(deletion=status))
                self.assertEqual([], self.repo._single_operational_cleanup("instance", "new"))
                self.repo.request.assert_not_called()

    def test_disabled_or_missing_policy_never_prunes(self):
        for setting in (None, {"keep_single_operational": False}):
            with self.subTest(setting=setting):
                self.repo._workspace_schedule.return_value = setting
                self.repo.request.reset_mock()
                self.assertEqual([], self.repo._single_operational_cleanup("instance", "new"))
                self.repo.request.assert_not_called()

    def test_unverified_create_never_triggers_deletion(self):
        jobs = self._jobs()
        jobs[0]["sha256"] = None
        self.repo.list_jobs = Mock(return_value=jobs)
        self.assertEqual([], self.repo._single_operational_cleanup("instance", "new"))
        self.repo.request.assert_not_called()

    def test_protected_mode_keeps_anchor_and_latest_and_preserves_manual(self):
        now = datetime.now(timezone.utc)
        jobs = [{**self._jobs()[0], "backup_id": backup_id, "completed_at": (now - timedelta(days=age)).isoformat()}
                for backup_id, age in (("new", 0), ("intermediate", 4), ("protected", 13), ("expired", 15))]
        jobs.append({**jobs[2], "backup_id": "manual", "reason": "customer"})
        self.repo.list_jobs = Mock(return_value=jobs)
        self.repo._workspace_schedule.return_value = {"retention_mode": "protected"}
        self.assertEqual(["intermediate", "expired"], [
            job["backup_id"] for job in self.repo._single_operational_cleanup("instance", "new")
        ])

    def _transition_jobs(self, now, *, replacement_age=0):
        jobs = self._jobs()
        jobs[0]["completed_at"] = (now - timedelta(days=replacement_age)).isoformat()
        jobs[1]["completed_at"] = (now - timedelta(days=7)).isoformat()
        return jobs

    def test_simple_mode_transition_prunes_young_backup_after_fresh_replacement(self):
        now = datetime.now(timezone.utc)
        jobs = self._transition_jobs(now)
        self.repo.list_jobs = Mock(return_value=jobs)
        self.repo._workspace_schedule.return_value = {
            "retention_mode": "simple", "retention_changed_at": (now - timedelta(days=1)).isoformat(),
        }
        self.assertEqual(["old"], [
            job["backup_id"] for job in self.repo._single_operational_cleanup("instance", "new")
        ])
        self.repo.request.assert_called_once_with(
            "instance", action="delete", backup_id="old",
            reason="operational_retention", requested_by="scheduler")

    def test_simple_transition_waits_for_valid_post_change_receipt(self):
        now = datetime.now(timezone.utc)
        schedule = {"retention_mode": "simple", "retention_changed_at": (now - timedelta(days=1)).isoformat()}
        self.repo._workspace_schedule.return_value = schedule
        for invalid in (
            self._transition_jobs(now, replacement_age=2),
            [{**self._transition_jobs(now)[0], "sha256": "invalid"}, self._transition_jobs(now)[1]],
            [{**self._transition_jobs(now)[0], "completed_at": None}, self._transition_jobs(now)[1]],
        ):
            with self.subTest(invalid=invalid):
                self.repo.list_jobs = Mock(return_value=invalid)
                self.assertEqual([], self.repo._single_operational_cleanup("instance", "new"))
        self.repo.request.assert_not_called()

    def test_simple_transition_preserves_manual_restore_and_queued_successor(self):
        now = datetime.now(timezone.utc)
        self.repo._workspace_schedule.return_value = {
            "retention_mode": "simple", "retention_changed_at": (now - timedelta(days=1)).isoformat()
        }
        jobs = self._transition_jobs(now)
        for extra in (
            {"action": "create", "reason": "manual", "backup_id": "old", "status": "completed"},
            {"action": "restore", "backup_id": "old", "status": "running"},
            {"action": "delete", "backup_id": "new", "status": "pending"},
        ):
            with self.subTest(extra=extra):
                self.repo.list_jobs = Mock(return_value=[*jobs, extra])
                self.assertEqual([], self.repo._single_operational_cleanup("instance", "new"))
        self.repo.request.assert_not_called()

    def _dispatch_transition(self, jobs, schedule):
        pending = {
            "command_id": "delete-old", "action": "delete", "instance_id": "instance",
            "backup_id": "old", "reason": "operational_retention", "requested_by": "scheduler",
            "status": "pending",
        }
        self.repo._workspace_schedule.return_value = schedule
        self.repo.schedule_due = Mock(return_value=[])
        self.repo.get_policy = Mock(return_value={})
        self.repo.list_jobs = Mock(side_effect=lambda **filters: [pending] if filters.get("status") == "pending" else [*jobs, pending])
        return self.repo.commands_for_agent("agent-test")

    def test_dispatch_simple_transition_attests_fresh_replacement(self):
        now = datetime.now(timezone.utc)
        schedule = {
            "retention_mode": "simple", "retention_changed_at": (now - timedelta(days=1)).isoformat()
        }
        jobs = self._transition_jobs(now)
        commands = self._dispatch_transition(jobs, schedule)
        self.assertEqual(["old"], [command["backup_id"] for command in commands])
        self.assertEqual({"backup_id": "new", "size_bytes": 42, "sha256": "a" * 64},
                         commands[0]["policy"]["retention_replacement"])

    def test_dispatch_rechecks_policy_receipts_and_preserves_protected_mode(self):
        now = datetime.now(timezone.utc)
        changed = (now - timedelta(days=1)).isoformat()
        simple = {"retention_mode": "simple", "retention_changed_at": changed}
        jobs = self._transition_jobs(now)
        for history, schedule in (
            (self._transition_jobs(now, replacement_age=2), simple),
            ([{**jobs[0], "sha256": "invalid"}, jobs[1]], simple),
            ([{**jobs[0], "completed_at": None}, jobs[1]], simple),
            ([*jobs, {"action": "restore", "backup_id": "old", "status": "pending"}], simple),
            ([*jobs, {"action": "create", "reason": "manual", "backup_id": "old", "status": "completed"}], simple),
            ([*jobs, {"action": "delete", "backup_id": "new", "status": "running"}], simple),
            (jobs, {**simple, "retention_mode": "protected"}),
            (jobs, {**simple, "enabled": False}),
            (jobs, {**simple, "retention_changed_at": "invalid"}),
        ):
            with self.subTest(schedule=schedule, history=history):
                self.assertEqual([], self._dispatch_transition(history, schedule))

    def test_protected_transition_still_retains_pre_change_copies_in_window(self):
        now = datetime.now(timezone.utc)
        jobs = self._transition_jobs(now)
        jobs.insert(1, {**jobs[1], "backup_id": "anchor", "completed_at": (now - timedelta(days=13)).isoformat()})
        self.repo.list_jobs = Mock(return_value=jobs)
        self.repo._workspace_schedule.return_value = {
            "retention_mode": "protected", "retention_changed_at": (now - timedelta(days=1)).isoformat()
        }
        self.assertEqual([], self.repo._single_operational_cleanup("instance", "new"))

    def test_14_day_policy_retains_all_current_and_last_valid(self):
        now = datetime.now(timezone.utc)
        jobs = [
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "new",
             "sha256": "a" * 64, "artifact_path": "/backups/new.tar.gz",
             "completed_at": now.isoformat()},
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "day-13",
             "sha256": "b" * 64, "artifact_path": "/backups/day-13.tar.gz",
             "completed_at": (now - timedelta(days=13)).isoformat()},
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "day-16",
             "sha256": "c" * 64, "artifact_path": "/backups/day-16.tar.gz",
             "completed_at": (now - timedelta(days=16)).isoformat()},
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "no-date",
             "sha256": "d" * 64, "artifact_path": "/backups/no-date.tar.gz",
             "completed_at": None},
        ]
        self.repo.list_jobs = Mock(return_value=jobs)
        with patch.dict(os.environ, {
            "DSM_BACKUP_RETENTION_DAYS": "14",
            "DSM_BACKUP_RETENTION_INSTANCE_IDS": "instance",
        }):
            actions = self.repo._single_operational_cleanup("instance", "new")
        self.assertEqual(["day-16"], [item["backup_id"] for item in actions])
        self.repo.request.assert_called_once_with(
            "instance", action="delete", backup_id="day-16",
            reason="age_retention", requested_by="scheduler")

    def test_age_retention_does_not_delete_without_confirmed_replacement(self):
        now = datetime.now(timezone.utc)
        self.repo.list_jobs = Mock(return_value=[
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "new",
             "sha256": None, "artifact_path": "/backups/new.tar.gz",
             "completed_at": now.isoformat()},
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "last-good",
             "sha256": "b" * 64, "artifact_path": "/backups/last-good.tar.gz",
             "completed_at": (now - timedelta(days=35)).isoformat()},
        ])
        with patch.dict(os.environ, {
            "DSM_BACKUP_RETENTION_DAYS": "14",
            "DSM_BACKUP_RETENTION_INSTANCE_IDS": "instance",
        }):
            self.assertEqual([], self.repo._single_operational_cleanup("instance", "new"))
        self.repo.request.assert_not_called()

    def test_age_retention_is_opt_in_per_instance(self):
        now = datetime.now(timezone.utc)
        self.repo.list_jobs = Mock(return_value=[
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "new",
             "sha256": "a" * 64, "artifact_path": "/backups/new.tar.gz",
             "completed_at": now.isoformat()},
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "old",
             "sha256": "b" * 64, "artifact_path": "/backups/old.tar.gz",
             "completed_at": (now - timedelta(days=1)).isoformat()},
        ])
        with patch.dict(os.environ, {
            "DSM_BACKUP_RETENTION_DAYS": "14",
            "DSM_BACKUP_RETENTION_INSTANCE_IDS": "other",
        }):
            self.assertEqual(["old"], [
                x["backup_id"] for x in self.repo._single_operational_cleanup("instance", "new")])
        self.repo.request.assert_called_once_with(
            "instance", action="delete", backup_id="old",
            reason="operational_retention", requested_by="scheduler")

    def test_partial_or_invalid_age_policy_must_fail_closed(self):
        bad_policies = [
            {"DSM_BACKUP_RETENTION_DAYS": "14", "DSM_BACKUP_RETENTION_INSTANCE_IDS": ""},
            {"DSM_BACKUP_RETENTION_DAYS": "", "DSM_BACKUP_RETENTION_INSTANCE_IDS": "instance"},
            {"DSM_BACKUP_RETENTION_DAYS": "-1", "DSM_BACKUP_RETENTION_INSTANCE_IDS": "instance"},
            {"DSM_BACKUP_RETENTION_DAYS": "366", "DSM_BACKUP_RETENTION_INSTANCE_IDS": "instance"},
            {"DSM_BACKUP_RETENTION_DAYS": "14", "DSM_BACKUP_RETENTION_INSTANCE_IDS": "../unsafe"},
        ]
        for policy in bad_policies:
            with self.subTest(policy=policy), patch.dict(os.environ, policy):
                with self.assertRaises(ValueError):
                    self.repo._single_operational_cleanup("instance", "new")
        self.repo.request.assert_not_called()

    def test_controller_sends_age_policy_to_agent_without_auto_prune(self):
        self.repo.schedule_due = Mock(return_value=[])
        self.repo.list_jobs = Mock(return_value=[{
            "command_id": "cmd-1", "action": "create",
            "instance_id": "instance", "backup_id": None,
            "reason": "schedule", "requested_by": "scheduler",
        }])
        self.repo.get_policy = Mock(return_value={
            "kind": "CapivaraBackupPolicy", "retention_count": 7,
            "mode": "full", "compression": "gzip",
        })
        self.repo.backend = object()  # command fixture, never a real database
        with patch("instance_workspace_repository.InstanceWorkspaceRepository") as workspace:
            workspace.return_value.workspace_policy.return_value = {
                "storage_limit_bytes": 4 * 1024 ** 3
            }
            with patch.dict(os.environ, {
                "DSM_BACKUP_RETENTION_DAYS": "14",
                "DSM_BACKUP_RETENTION_INSTANCE_IDS": "instance",
            }):
                commands = self.repo.commands_for_agent("agent-test")
        self.assertEqual(1, len(commands))
        self.assertEqual(14, commands[0]["policy"]["retention_days"])
        self.assertTrue(commands[0]["policy"]["keep_single_operational"])
        self.assertEqual(7, commands[0]["policy"]["retention_count"])

    def test_age_retention_preserves_last_backup_even_if_older_than_window(self):
        now = datetime.now(timezone.utc)
        self.repo.list_jobs = Mock(return_value=[
            {"action": "create", "reason": "schedule", "size_bytes": 42, "status": "completed", "backup_id": "only-good",
             "sha256": "f" * 64, "artifact_path": "/backups/only-good.tar.gz",
             "completed_at": (now - timedelta(days=40)).isoformat()},
        ])
        with patch.dict(os.environ, {
            "DSM_BACKUP_RETENTION_DAYS": "14",
            "DSM_BACKUP_RETENTION_INSTANCE_IDS": "instance",
        }):
            self.assertEqual([], self.repo._single_operational_cleanup("instance", "only-good"))
        self.repo.request.assert_not_called()

    def test_agents_defer_pruning_until_controller_ack(self):
        linux = (ROOT / "agents/linux/runtime/backup_client.py").read_text()
        windows = (ROOT / "agents/windows/runtime/backup_client.py").read_text()
        for platform, code in (("linux", linux), ("windows", windows)):
            with self.subTest(platform=platform):
                self.assertNotIn("def _retention(", code)
                self.assertNotIn("_retention(idir,", code)



class GameUpdateCheckpointRetentionTest(unittest.TestCase):
    def setUp(self):
        from game_update_checkpoint_retention import REASON
        self.reason = REASON
        self.now = datetime.now(timezone.utc)
        self.finished = (self.now - timedelta(hours=2)).isoformat()
        self.created = (self.now - timedelta(hours=1)).isoformat()
        self.token = "64e2e98a-e4dc-493e-a597-0bf413559d33"
        self.detail = {"checkpoint_retention_version": 1, "affected_instances": ["instance"],
            "backups": [{"instance_id": "instance", "backup_id": self.token, "size_bytes": 42, "sha256": "b"*64}],
            "update_status_after": {"state": "up_to_date", "installed_version": "123", "available_version": "123"}}
        self.job = {"agent_id": "agent", "job_id": "direct", "status": "completed",
            "action": "update", "completed_at": self.finished,
            "selection_json": {"_server_update": {"instance_id": "instance", "operation": "update"}},
            "result_json": {"job_id": "direct", "status": "completed", "activation": "atomic-swap",
                            "readiness": "healthy", "rollback_performed": False, **self.detail}}
        self.run = {"agent_id": "agent", "instance_id": "instance", "game_data_job_id": "direct",
                    "status": "completed", "completed_at": self.finished}
        self.repo = object.__new__(BackupRepository)
        self.repo._workspace_schedule = Mock(return_value={"enabled": True, "healthy_only": True, "retention_mode": "simple"})
        self.repo.get_policy = Mock(return_value={"agent_id": "agent", "enabled": True, "mode": "full",
                                                 "include_paths": [], "exclude_paths": [], "revision": 5})
        self.repo._instance_is_healthy = Mock(return_value=True)
        self.replacement = {"action": "create", "reason": "schedule", "status": "completed",
            "instance_id": "instance", "agent_id": "agent", "policy_revision": 5,
            "backup_id": "new", "size_bytes": 50, "sha256": "a"*64, "artifact_path": "/backups/new.tar.gz",
            "created_at": self.created, "completed_at": self.now.isoformat()}
        self.repo._checkpoint_receipts = Mock(side_effect=lambda *args: self.candidates())
        self.repo.list_jobs = Mock(return_value=[self.replacement])
        self.repo.request = Mock(side_effect=lambda *a, **kw: {"backup_id": kw["backup_id"]})
        self.enterContext(patch.dict(os.environ, {"DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "1"}))

    def candidates(self, jobs=None, runs=None, maintenance=None):
        from game_update_checkpoint_retention import eligible_checkpoints
        return eligible_checkpoints(agent_id="agent", instance_id="instance",
            game_jobs=[self.job] if jobs is None else jobs,
            update_runs=[self.run] if runs is None else runs, maintenance_runs=maintenance or [],
            replacement_created_at=self.created)

    def test_valid_atomic_update_is_eligible_only_after_successor(self):
        self.assertEqual([self.token], [item["backup_id"] for item in self.candidates()])
        self.run["completed_at"] = self.created
        self.assertEqual([], self.candidates())

    def test_unmarked_failed_rollback_invalid_version_and_foreign_receipts_preserved(self):
        for changes in ({"checkpoint_retention_version": None}, {"rollback_performed": True},
                        {"readiness": "failed"}, {"activation": None}, {"affected_instances": ["different"]},
                        {"update_status_after": {"state": "update_available"}},
                        {"backups": [{"instance_id": "instance", "backup_id": "unknown"}]}):
            with self.subTest(changes=changes):
                candidate = {**self.job, "result_json": {**self.job["result_json"], **changes}}
                self.assertEqual([], self.candidates(jobs=[candidate]))
        self.assertEqual([], self.candidates(jobs=[{**self.job, "agent_id": "other"}]))
        self.assertEqual([], self.candidates(runs=[{**self.run, "status": "failed"}]))
        self.assertEqual([], self.candidates(runs=[]))
        self.assertEqual([], self.candidates(runs=[self.run, self.run]))

    def test_maintenance_requires_completed_run_and_matching_commit(self):
        tx = "game-update-" + "a"*32
        prepare = {**self.job, "job_id": "prepare", "selection_json": {
            "_job_action": "maintenance-update", "_server_update": {"instance_id": "instance", "operation": "maintenance"}},
            "result_json": {"status": "completed", "job_id": "prepare", "maintenance_update":
                {**self.detail, "changed": True, "transaction_id": tx}}}
        commit = {**self.job, "job_id": "commit", "selection_json": {
            "_job_action": "maintenance-commit", "_server_update": {"instance_id": "instance", "operation": "maintenance", "transaction_id": tx}},
            "result_json": {"status": "completed", "job_id": "commit", "maintenance_update":
                {"state": "committed", "transaction_id": tx}}}
        run = {**self.run, "readiness_command_id": "ready", "event_json": {"pending_work":
            [{"kind": "game-update", "status": "committed", "transaction_id": tx, "job_id": "prepare", "finalize_job_id": "commit"}]}}
        self.assertEqual([self.token], [item["backup_id"] for item in self.candidates(jobs=[prepare, commit], runs=[], maintenance=[run])])
        self.assertEqual([], self.candidates(jobs=[prepare], runs=[], maintenance=[run]))
        for invalid in ({**run, "status": "failed"}, {**run, "readiness_command_id": None},
                        {**run, "event_json": {**run["event_json"], "recovery": {"phase": "rollback"}}}):
            self.assertEqual([], self.candidates(jobs=[prepare, commit], runs=[], maintenance=[invalid]))
        wrong = {**commit, "result_json": {**commit["result_json"], "maintenance_update": {"state": "rolled_back", "transaction_id": tx}}}
        self.assertEqual([], self.candidates(jobs=[prepare, wrong], runs=[], maintenance=[run]))

    def test_enqueue_uses_distinct_idempotent_reason_and_successor(self):
        self.assertEqual([{"backup_id": self.token}], self.repo._queue_checkpoint_cleanup("instance", "new"))
        self.repo.request.assert_called_once_with("instance", action="delete", backup_id=self.token,
            reason=self.reason, requested_by="scheduler", checkpoint_replacement_id="new")

    def test_retention_scope_and_active_restore_fail_closed(self):
        for item in ({"action": "restore", "status": "running", "backup_id": self.token},
                     {"action": "create", "reason": "manual", "status": "completed", "backup_id": self.token},
                     {"action": "delete", "status": "pending", "backup_id": self.token},
                     {"action": "delete", "status": "running", "backup_id": "new"}):
            with self.subTest(item=item):
                self.repo.list_jobs.return_value = [self.replacement, item]
                self.assertEqual([], self.repo._queue_checkpoint_cleanup("instance", "new"))
        self.repo.list_jobs.return_value = [self.replacement]
        with patch.dict(os.environ, {"DSM_BACKUP_ALLOW_AUTOMATIC_DELETION": "0"}):
            self.assertEqual([], self.repo._queue_checkpoint_cleanup("instance", "new"))
        self.repo.get_policy.return_value["include_paths"] = ["world"]
        self.assertEqual([], self.repo._queue_checkpoint_cleanup("instance", "new"))
        self.repo.get_policy.return_value["include_paths"] = []
        self.repo._instance_is_healthy.return_value = False
        self.assertEqual([], self.repo._queue_checkpoint_cleanup("instance", "new"))
        self.repo._instance_is_healthy.return_value = True
        self.repo._workspace_schedule.return_value["retention_mode"] = "protected"
        self.assertEqual([], self.repo._queue_checkpoint_cleanup("instance", "new"))
        self.repo.request.assert_not_called()

    def test_dispatch_rechecks_checkpoint_and_successor(self):
        job = {"action": "delete", "status": "pending", "agent_id": "agent",
               "instance_id": "instance", "reason": self.reason, "backup_id": self.token,
               "command_id": "delete", "requested_by": "scheduler"}
        self.repo.schedule_due = Mock()
        self.repo.list_jobs.side_effect = lambda **kw: [job] if kw.get("status") == "pending" else [self.replacement, job]
        self.assertEqual([], self.repo.commands_for_agent("agent"))
        commands = self.repo.commands_for_agent("agent", checkpoint_retention_supported=True)
        self.assertEqual(1, len(commands))
        self.assertEqual(self.token, commands[0]["policy"]["retention_checkpoint"]["backup_id"])
        self.assertEqual("new", commands[0]["policy"]["retention_replacement"]["backup_id"])
        self.replacement["sha256"] = "invalid"
        self.assertEqual([], self.repo.commands_for_agent("agent", checkpoint_retention_supported=True))
        self.replacement["sha256"] = "a"*64
        self.repo._checkpoint_receipts.return_value = []
        self.repo._checkpoint_receipts.side_effect = None
        self.assertEqual([], self.repo.commands_for_agent("agent", checkpoint_retention_supported=True))

    def test_receipt_queries_use_completed_sql_rows_and_block_active_updates(self):
        import sqlite3
        import json
        from contextlib import nullcontext
        from types import SimpleNamespace

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE agent_game_data_jobs(job_id, agent_id, action, status, completed_at, selection_json, result_json);
            CREATE TABLE instance_update_runs(instance_id, agent_id, game_data_job_id, status, completed_at);
            CREATE TABLE instance_update_state(agent_id, state);
            CREATE TABLE instance_maintenance_runs(instance_id, agent_id, status, completed_at, readiness_command_id, event_json);
        """)
        db.execute("INSERT INTO agent_game_data_jobs VALUES (?,?,?,?,?,?,?)", (
            "direct", "agent", "update", "completed", self.finished,
            json.dumps(self.job["selection_json"]), json.dumps(self.job["result_json"])))
        db.execute("INSERT INTO instance_update_runs VALUES (?,?,?,?,?)", (
            "instance", "agent", "direct", "completed", self.finished))
        repo = BackupRepository(SimpleNamespace(name="sqlite", connect=lambda: nullcontext(db)))
        self.assertEqual([self.token], [row["backup_id"] for row in repo._checkpoint_receipts("agent", "instance", self.replacement)])
        db.execute("INSERT INTO agent_game_data_jobs VALUES (?,?,?,?,?,?,?)", (
            "rollback", "agent", "update", "queued", None, "{}", "{}"))
        self.assertEqual([], repo._checkpoint_receipts("agent", "instance", self.replacement))

    def test_checkpoint_request_is_idempotent_in_sql(self):
        import sqlite3
        from contextlib import nullcontext
        from types import SimpleNamespace

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE backup_jobs(command_id PRIMARY KEY, backup_id, instance_id,
            agent_id, action, policy_revision, status, reason, requested_by, created_at, updated_at)""")
        repo = BackupRepository(SimpleNamespace(name="sqlite", connect=lambda: nullcontext(db), transaction=lambda: db))
        repo._instance = Mock(return_value={"agent_id": "agent"})
        repo._workspace_schedule = self.repo._workspace_schedule
        repo.get_policy = self.repo.get_policy
        args = dict(action="delete", backup_id=self.token, reason=self.reason,
                    requested_by="scheduler", checkpoint_replacement_id="new")
        first = repo.request("instance", **args)
        self.assertEqual(self.token, first["backup_id"])
        self.assertIsNone(repo.request("instance", **args))
        self.assertEqual(1, db.execute("SELECT count(*) FROM backup_jobs").fetchone()[0])



if __name__ == "__main__":
    unittest.main()
