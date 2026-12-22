#!/usr/bin/env python3
"""Backend-neutral persistence and scheduling for Universal Smart Backup."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "core"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from alert_repository import AlertSession
from backup_intelligence import aggregate_health, evaluate_policy
from backup_platform import BackupValidationError, normalize_policy
from core.workspace_resource_policy import resolve_workspace_resource_policy
from event_platform import utc_now
from instance_backup_policy_defaults import default_instance_backup_policy
from game_update_checkpoint_retention import REASON as CHECKPOINT_RETENTION, eligible_checkpoints


def _datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    else:
        try: result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except Exception: return None
    if result.tzinfo is None: result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _epoch(value: Any) -> float:
    parsed = _datetime(value)
    return parsed.timestamp() if parsed else 0.0


class BackupRepository:
    def __init__(self, backend):
        self.backend = backend

    def initialize(self): self.backend.initialize()

    @property
    def ph(self): return "?" if self.backend.name == "sqlite" else "%s"

    def _instance(self, iid):
        with self.backend.connect() as connection:
            session = AlertSession(self.backend, connection)
            try: return session.execute(f"SELECT id,agent_id FROM instances WHERE id={self.ph}",(iid,)).fetchone()
            finally: session.close()

    def _policy(self, row):
        if row is None: return None
        value = dict(row); value["enabled"] = bool(value.get("enabled"))
        for column, name in (("include_json", "include_paths"), ("exclude_json", "exclude_paths")):
            try: value[name] = json.loads(value.pop(column) or "[]")
            except Exception: value[name] = []
        value["schema_version"] = 1; value["kind"] = "CapivaraBackupPolicy"; return value

    def get_policy(self, instance_id):
        with self.backend.connect() as connection:
            session = AlertSession(self.backend, connection)
            try: return self._policy(session.execute(f"SELECT * FROM backup_policies WHERE instance_id={self.ph}",(instance_id,)).fetchone())
            finally: session.close()

    def put_policy(self, raw: Mapping[str, Any], *, requested_by=None):
        iid = str((raw or {}).get("instance_id") or "").strip(); instance = self._instance(iid)
        if instance is None: raise BackupValidationError("instance does not exist")
        aid = str(dict(instance).get("agent_id") or ""); body = dict(raw or {}); body["agent_id"] = aid
        item = normalize_policy(body, expected_agent_id=aid); old = self.get_policy(iid)
        if old and old.get("checksum") == item["checksum"]: return {"policy": old, "changed": False}
        pid = str(old["policy_id"]) if old else str(uuid.uuid4()); revision = int(old.get("revision") or 0) + 1 if old else 1; now = utc_now()
        includes = json.dumps(item["include_paths"], separators=(",", ":")); excludes = json.dumps(item["exclude_paths"], separators=(",", ":"))
        with self.backend.transaction() as connection:
            session = AlertSession(self.backend, connection)
            try:
                values=(item["agent_id"],bool(item["enabled"]),item["mode"],item["consistency"],item["compression"],item["interval_seconds"],item["retention_count"],includes,excludes,revision,item["checksum"],requested_by,now)
                if old:
                    session.execute(f"UPDATE backup_policies SET agent_id={self.ph},enabled={self.ph},mode={self.ph},consistency={self.ph},compression={self.ph},interval_seconds={self.ph},retention_count={self.ph},include_json={self.ph},exclude_json={self.ph},revision={self.ph},checksum={self.ph},requested_by={self.ph},updated_at={self.ph} WHERE policy_id={self.ph}",(*values,pid))
                else:
                    session.execute(f"INSERT INTO backup_policies(policy_id,instance_id,agent_id,enabled,mode,consistency,compression,interval_seconds,retention_count,include_json,exclude_json,revision,checksum,requested_by,created_at,updated_at) VALUES ({','.join([self.ph]*16)})",(pid,iid,*values,now))
                session.execute(f"INSERT INTO backup_policy_revisions(policy_id,revision,enabled,mode,consistency,compression,interval_seconds,retention_count,include_json,exclude_json,checksum,requested_by,created_at) VALUES ({','.join([self.ph]*13)})",(pid,revision,bool(item["enabled"]),item["mode"],item["consistency"],item["compression"],item["interval_seconds"],item["retention_count"],includes,excludes,item["checksum"],requested_by,now))
            finally: session.close()
        return {"policy": self.get_policy(iid), "changed": True}

    def list_policies(self, *, agent_id=None, limit=500):
        where="";params=[]
        if agent_id: where=f" WHERE agent_id={self.ph}";params.append(agent_id)
        params.append(max(1,min(int(limit),2000)))
        with self.backend.connect() as connection:
            session=AlertSession(self.backend,connection)
            try:return [self._policy(row) for row in session.execute(f"SELECT * FROM backup_policies{where} ORDER BY instance_id LIMIT {self.ph}",tuple(params)).fetchall()]
            finally:session.close()

    def history(self, policy_id):
        with self.backend.connect() as connection:
            session=AlertSession(self.backend,connection)
            try:return [dict(row) for row in session.execute(f"SELECT * FROM backup_policy_revisions WHERE policy_id={self.ph} ORDER BY revision DESC",(policy_id,)).fetchall()]
            finally:session.close()

    def _protect_age_retention_delete(self, instance_id, backup_id):
        """Reject manual/scheduled deletion of the last confirmed or young backup.

        The opt-in is the same instance-scoped flag as automatic retention. When
        disabled, existing customer deletion behavior remains unchanged.
        """
        days = self._age_retention_days(instance_id)
        if days is None:
            return
        target_id = str(backup_id or "").strip()
        if not target_id:
            raise BackupValidationError("backup ID is required for age-retained deletion")
        jobs = self.list_effective_jobs(instance_id=instance_id, limit=2000)
        confirmed = [
            row for row in jobs
            if row.get("action") == "create"
            and row.get("status") == "completed"
            and row.get("backup_id")
            and row.get("sha256")
            and row.get("artifact_path")
        ]
        if not confirmed:
            raise BackupValidationError("cannot delete without a confirmed replacement backup")
        protected_id = str(confirmed[0]["backup_id"])
        if protected_id == target_id:
            raise BackupValidationError("cannot delete the last confirmed backup")
        matching = next(
            (row for row in confirmed if str(row["backup_id"]) == target_id),
            None,
        )
        if matching is None:
            raise BackupValidationError("refusing deletion of an unconfirmed backup")
        completed_at = _datetime(matching.get("completed_at"))
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        if completed_at is None or completed_at >= cutoff:
            raise BackupValidationError("backup is protected by the retention window")
        if any(
            row.get("action") == "delete"
            and row.get("status") in {"pending", "running"}
            and str(row.get("backup_id") or "") == target_id
            for row in jobs
        ):
            raise BackupValidationError("backup deletion is already queued")

    def request(self, instance_id, *, action="create", backup_id=None, reason="manual", requested_by=None, scheduled_day=None, checkpoint_replacement_id=None):
        instance=self._instance(instance_id)
        if instance is None:raise BackupValidationError("instance does not exist")
        if str(action).strip().lower()=="delete":
            schedule = self._workspace_schedule(instance_id) or {}
            if schedule.get("retention_mode") is None:
                self._protect_age_retention_delete(instance_id, backup_id)
            elif schedule.get("retention_mode") == "protected":
                recent = self._protected_backup(self._scheduled_backups(
                    self.list_jobs(instance_id=instance_id, limit=2000)
                ), datetime.now(timezone.utc))
                if recent and str(recent["backup_id"]) == str(backup_id):
                    raise BackupValidationError("backup is protected by the retention window")
        aid=str(dict(instance).get("agent_id") or "");policy=self.get_policy(instance_id);command_id=str(uuid.uuid4());now=utc_now()
        if scheduled_day is not None:
            command_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"capivara:backup:{instance_id}:{scheduled_day}"))
        if checkpoint_replacement_id is not None:
            if scheduled_day is not None or action != "delete" or reason != CHECKPOINT_RETENTION or not backup_id:
                raise BackupValidationError("invalid checkpoint retention request")
            command_id = str(uuid.uuid5(uuid.NAMESPACE_URL,
                f"capivara:checkpoint-retention:{instance_id}:{backup_id}:{checkpoint_replacement_id}"))
        try:
            with self.backend.transaction() as connection:
                session=AlertSession(self.backend,connection)
                try:session.execute(f"INSERT INTO backup_jobs(command_id,backup_id,instance_id,agent_id,action,policy_revision,status,reason,requested_by,created_at,updated_at) VALUES ({','.join([self.ph]*11)})",(command_id,backup_id,instance_id,aid,action,int(policy.get("revision")) if policy else None,"pending",reason,requested_by,now,now))
                finally:session.close()
        except Exception:
            # Only a committed winner for this occurrence can suppress the error.
            winner = self.get_job(command_id) if scheduled_day is not None or checkpoint_replacement_id is not None else None
            if winner and winner["instance_id"] == instance_id and (
                    (scheduled_day is not None and winner["reason"] == "schedule")
                    or (checkpoint_replacement_id is not None and winner["reason"] == CHECKPOINT_RETENTION
                        and winner["action"] == "delete" and str(winner["backup_id"]) == str(backup_id))):
                return None
            raise
        return self.get_job(command_id)

    def get_job(self, command_id):
        with self.backend.connect() as connection:
            session=AlertSession(self.backend,connection)
            try:
                row=session.execute(f"SELECT * FROM backup_jobs WHERE command_id={self.ph}",(command_id,)).fetchone();return dict(row) if row else None
            finally:session.close()

    def list_jobs(self, *, instance_id=None, agent_id=None, status=None, limit=500):
        clauses=[];params=[]
        for column,value in (("instance_id",instance_id),("agent_id",agent_id),("status",status)):
            if value:clauses.append(f"{column}={self.ph}");params.append(value)
        where=" WHERE "+" AND ".join(clauses) if clauses else "";params.append(max(1,min(int(limit),2000)))
        with self.backend.connect() as connection:
            session=AlertSession(self.backend,connection)
            try:return [dict(row) for row in session.execute(f"SELECT * FROM backup_jobs{where} ORDER BY created_at DESC LIMIT {self.ph}",tuple(params)).fetchall()]
            finally:session.close()

    @staticmethod
    def effective_jobs(jobs):
        """Hide completed create jobs whose artifact was deleted successfully."""
        rows = [dict(job) for job in jobs]
        deleted = {
            (str(job.get("instance_id") or ""), str(job.get("backup_id")))
            for job in rows
            if str(job.get("action") or "").lower() == "delete"
            and str(job.get("status") or "").lower() == "completed"
            and job.get("backup_id")
        }
        if not deleted:
            return rows
        return [
            job
            for job in rows
            if not (
                str(job.get("action") or "").lower() == "create"
                and str(job.get("status") or "").lower() == "completed"
                and (
                    str(job.get("instance_id") or ""),
                    str(job.get("backup_id") or ""),
                ) in deleted
            )
        ]

    def list_effective_jobs(self, *, instance_id=None, agent_id=None, status=None, limit=500):
        return self.effective_jobs(
            self.list_jobs(
                instance_id=instance_id,
                agent_id=agent_id,
                status=status,
                limit=limit,
            )
        )

    def latest_completed(self, instance_id):
        jobs=self.list_effective_jobs(instance_id=instance_id,limit=200)
        return next((job for job in jobs if job.get("action")=="create" and job.get("status")=="completed" and job.get("backup_id")),None)

    def health(self, *, instance_id=None, agent_id=None, now=None):
        if instance_id:
            policy=self.get_policy(instance_id)
            if policy is None:raise BackupValidationError("backup policy does not exist")
            if agent_id and str(policy.get("agent_id") or "")!=str(agent_id):return aggregate_health([])
            return evaluate_policy(
                policy,
                self.list_effective_jobs(
                    instance_id=instance_id,
                    limit=100,
                ),
                now=now,
                schedule=self._workspace_schedule(
                    instance_id
                ),
            )

        rows = []

        for policy in self.list_policies(
            agent_id=agent_id
        ):
            rows.append(
                evaluate_policy(
                    policy,
                    self.list_effective_jobs(
                        instance_id=policy["instance_id"],
                        limit=100,
                    ),
                    now=now,
                    schedule=self._workspace_schedule(
                        policy["instance_id"]
                    ),
                )
            )

        return aggregate_health(rows)

    # -------------------------------------------------------- Customer schedule
    def _workspace_schedule(self, instance_id):
        with self.backend.connect() as connection:
            session=AlertSession(self.backend,connection)
            try:
                try:row=session.execute(f"SELECT * FROM instance_backup_policy WHERE instance_id={self.ph}",(instance_id,)).fetchone()
                except Exception:return None
                return dict(row) if row else None
            finally:session.close()

    def _instance_is_healthy(self, instance_id):
        with self.backend.connect() as connection:
            session=AlertSession(self.backend,connection)
            try:
                row=session.execute(f"SELECT health FROM agent_instance_runtime_health WHERE instance_id={self.ph}",(instance_id,)).fetchone()
                return bool(row is not None and str(row["health"] or "").strip().lower()=="healthy")
            finally:session.close()

    @staticmethod
    def _workspace_zone(schedule):
        try:
            return ZoneInfo(str(schedule.get("schedule_timezone") or "UTC"))
        except ZoneInfoNotFoundError:
            return None

    @staticmethod
    def _workspace_due(schedule, jobs, now_utc):
        if not bool(schedule.get("enabled")):return False
        zone = BackupRepository._workspace_zone(schedule)
        if zone is None:
            return False
        local=now_utc.astimezone(zone);parts=str(schedule.get("schedule_time") or "04:00").split(":")
        try:
            hour, minute = map(int, parts)
            scheduled = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:
            return False
        if local<scheduled:return False
        for job in jobs:
            if job.get("action") != "create":
                continue
            # One scheduled attempt per local day, even if it fails.  A
            # permission error must never become a 30-second retry storm.
            if job.get("reason") == "schedule":
                attempted = _datetime(job.get("created_at"))
                if attempted and attempted.astimezone(zone).date() == local.date():
                    return False
            if job.get("status") == "completed":
                completed = _datetime(job.get("completed_at"))
                if completed and completed.astimezone(zone).date() == local.date():
                    return False
        return True

    def _ensure_workspace_policies(self, agent_id):
        """Materialize Workspace defaults and missing canonical policies."""
        with self.backend.connect() as connection:
            session = AlertSession(self.backend, connection)
            try:
                try:
                    rows = session.execute(
                        "SELECT i.id AS instance_id, "
                        "w.instance_id AS workspace_instance_id "
                        "FROM instances i "
                        "LEFT JOIN instance_backup_policy w "
                        "ON w.instance_id=i.id "
                        f"WHERE i.agent_id={self.ph} "
                        "ORDER BY i.id",
                        (agent_id,),
                    ).fetchall()
                except Exception:
                    # Mixed-version/migration compatibility: an older
                    # database may not have the Workspace schedule table.
                    return 0
            finally:
                session.close()

        created = 0

        for row in rows:
            item = dict(row)
            instance_id = str(
                item.get("instance_id") or ""
            ).strip()

            if not instance_id:
                continue

            # Existing canonical policies without a Workspace schedule
            # are legacy/admin policies. Preserve their interval_seconds
            # scheduling semantics; schedule_due() deliberately falls
            # back to that path when _workspace_schedule() returns None.
            existing_policy = self.get_policy(instance_id)
            if existing_policy is not None:
                continue

            # Instances that have neither a canonical policy nor a
            # persisted Workspace schedule receive the same default that
            # the Customer Workspace UI/API already exposes.
            workspace_instance_id = str(
                item.get("workspace_instance_id") or ""
            ).strip()

            if not workspace_instance_id:
                default = default_instance_backup_policy(
                    instance_id
                )

                try:
                    with self.backend.transaction() as connection:
                        session = AlertSession(
                            self.backend,
                            connection,
                        )
                        try:
                            session.execute(
                                "INSERT INTO instance_backup_policy("
                                "instance_id,enabled,schedule_time,"
                                "schedule_timezone,healthy_only,"
                                "keep_single_operational,retention_mode"
                                ") VALUES ("
                                + ",".join([self.ph] * 7)
                                + ")",
                                (
                                    default["instance_id"],
                                    default["enabled"],
                                    default["schedule_time"],
                                    default["schedule_timezone"],
                                    default["healthy_only"],
                                    default[
                                        "keep_single_operational"
                                    ],
                                    default["retention_mode"],
                                ),
                            )
                        finally:
                            session.close()

                except Exception:
                    # A concurrent scheduler/Workspace save may have
                    # inserted the row after the LEFT JOIN above.
                    # Accept only a proven concurrent winner; do not hide
                    # genuine database failures.
                    if self._workspace_schedule(
                        instance_id
                    ) is None:
                        raise

            # Canonical policy remains the administrative/global gate.
            # Workspace enabled/disabled is deliberately a second,
            # independent gate evaluated by _workspace_due().
            try:
                result = self.put_policy(
                    {"instance_id": instance_id},
                    requested_by="scheduler",
                )

            except Exception:
                # Concurrent canonical-policy creation is safe only when
                # a fresh read proves another scheduler won the UNIQUE
                # race.
                if self.get_policy(instance_id) is None:
                    raise
                continue

            if bool((result or {}).get("changed")):
                created += 1

        return created

    def schedule_due(self, agent_id, *, now_epoch=None):
        self._ensure_workspace_policies(agent_id)
        now_utc=datetime.fromtimestamp(float(now_epoch),tz=timezone.utc) if now_epoch is not None else datetime.now(timezone.utc);now_value=now_utc.timestamp();created=[]
        for policy in self.list_policies(agent_id=agent_id):
            if not policy["enabled"]:continue
            jobs=self.list_effective_jobs(instance_id=policy["instance_id"],limit=100)
            # A deferred checkpoint cleanup must not prevent a newer daily
            # operational backup from refreshing the successor evidence.
            if any(job["status"] in {"pending","running"}
                   and not (job["status"] == "pending" and job.get("reason") == CHECKPOINT_RETENTION)
                   for job in jobs):continue
            schedule=self._workspace_schedule(policy["instance_id"])
            scheduled_day = None
            if schedule is not None:
                if not self._workspace_due(schedule,jobs,now_utc):continue
                if bool(schedule.get("healthy_only")) and not self._instance_is_healthy(policy["instance_id"]):continue
                scheduled_day = now_utc.astimezone(self._workspace_zone(schedule)).date()
            else:
                last=max((_epoch(job.get("completed_at")) for job in jobs if job.get("action")=="create" and job.get("status")=="completed"),default=0)
                if last and now_value-last<int(policy["interval_seconds"]):continue
                # Legacy interval policies also need a cooldown on failures:
                # a scheduler failure is not permission to retry indefinitely.
                attempted=max((_epoch(job.get("created_at")) for job in jobs if job.get("action")=="create" and job.get("reason")=="schedule"),default=0)
                if attempted and now_value-attempted < max(21600,int(policy["interval_seconds"])):continue
            job = self.request(
                policy["instance_id"], action="create", reason="schedule",
                requested_by="scheduler", scheduled_day=scheduled_day,
            )
            if job is not None:
                created.append(job)
        return created

    @staticmethod
    def _age_retention_days(instance_id):
        """Opt-in, instance-scoped age policy. Never fall back to destructive
        count retention when a requested policy is malformed.
        """
        days_raw = os.environ.get("DSM_BACKUP_RETENTION_DAYS", "").strip()
        allow_raw = os.environ.get("DSM_BACKUP_RETENTION_INSTANCE_IDS", "").strip()
        if not days_raw and not allow_raw:
            return None
        if not days_raw or not allow_raw or not days_raw.isascii() or not days_raw.isdecimal():
            raise ValueError("age backup retention requires days and instance allowlist")
        days = int(days_raw)
        if not 1 <= days <= 365:
            raise ValueError("backup retention days must be between 1 and 365")
        instance_ids = [value.strip() for value in allow_raw.split(",")]
        if not all(re.fullmatch(r"[A-Za-z0-9._-]{1,191}", value) for value in instance_ids):
            raise ValueError("invalid backup retention instance allowlist")
        return days if instance_id in instance_ids else None

    def _scheduled_backups(self, jobs):
        return [
            job for job in self.effective_jobs(jobs)
            if job.get("action") == "create" and job.get("reason") == "schedule"
            and job.get("status") == "completed" and job.get("backup_id")
            and type(job.get("size_bytes")) is int and job["size_bytes"] > 0
            and re.fullmatch(r"[a-fA-F0-9]{64}", str(job.get("sha256") or ""))
            and job.get("artifact_path")
        ]

    @staticmethod
    def _protected_backup(completed, now):
        cutoff = now - timedelta(days=14)
        recent = ((stamp, str(job["backup_id"]), job) for job in completed
                  if (stamp := _datetime(job.get("completed_at"))) is not None and cutoff < stamp <= now)
        selected = min(recent, key=lambda item: item[:2], default=None)
        return selected[2] if selected else None

    @staticmethod
    def _retention_transition_allows(schedule, replacement_stamp, target_stamp, now):
        """A simple policy needs a fresh replacement, not a 14-day grace.

        Recheck at both enqueue and dispatch. A policy change alone never
        authorizes pruning, and an invalid/future receipt or transition fails
        closed. The protected mode retains its existing transition window.
        """
        if (replacement_stamp is None or target_stamp is None
                or not target_stamp <= replacement_stamp <= now):
            return False
        raw_changed = schedule.get("retention_changed_at")
        if raw_changed is None or raw_changed == "":
            return True
        changed = _datetime(raw_changed)
        if changed is None or changed > now:
            return False
        if schedule.get("retention_mode") == "simple":
            return replacement_stamp >= changed
        return not (now - timedelta(days=14) < target_stamp < changed)

    def retention_status(self, instance_id, mode):
        if mode not in ("simple", "protected"):
            return {}
        completed = self._scheduled_backups(self.list_jobs(instance_id=instance_id, limit=2000))
        last = completed[0] if completed else None
        protected = self._protected_backup(completed, datetime.now(timezone.utc)) if mode == "protected" else None
        return {
            "operational_backup_id": last["backup_id"] if last else None,
            "protected_backup_id": protected["backup_id"] if protected else None,
            "protected_until": (_datetime(protected["completed_at"]) + timedelta(days=14)).isoformat() if protected else None,
            "last_completed_at": last.get("completed_at") if last else None,
        }

    def _single_operational_cleanup(self, instance_id, completed_backup_id):
        """Queue deletions only after a replacement backup is persisted.

        Never delete unmanaged/orphan archives and never delete the most recent
        completed backup. Agent delete operations are idempotent.
        """
        # Preserve all existing backups by default. Automatic deletion requires
        # an explicit operator opt-in independent of retention schedule flags.
        if os.environ.get("DSM_BACKUP_ALLOW_AUTOMATIC_DELETION", "").strip() != "1":
            return []
        schedule = self._workspace_schedule(instance_id)
        if not schedule:
            return []
        if "enabled" in schedule and not bool(schedule["enabled"]):
            return []
        mode = schedule.get("retention_mode")
        if mode not in {"simple", "protected", None}:
            return []
        if mode is None and not bool(schedule.get("keep_single_operational")):
            return []
        days = self._age_retention_days(instance_id) if mode is None else None
        jobs = self.list_jobs(instance_id=instance_id, limit=2000)
        completed = self._scheduled_backups(jobs)
        if not completed or str(completed[0]["backup_id"]) != str(completed_backup_id):
            return []  # fail closed if a newer completed backup exists
        if mode and any(str(job.get("backup_id") or "") == str(completed_backup_id)
                        and job.get("action") == "delete"
                        and job.get("status") in {"pending", "running"} for job in jobs):
            return []  # the confirmed successor must not be queued for deletion
        # A 14-day policy keeps EVERY completed backup in the window; an
        # unparseable timestamp is always retained, never guessed stale.
        # The latest confirmed backup is protected even beyond the window.
        cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days else None
        excluded = {str(job["backup_id"]) for job in jobs
                    if job.get("action") == "delete"
                    and job.get("status") in {"pending", "running", "completed"}
                    and job.get("backup_id")}
        # A queued or active restore owns its source until it terminates.
        excluded.update(str(job["backup_id"]) for job in jobs
                        if job.get("action") == "restore"
                        and job.get("status") in {"pending", "running"}
                        and job.get("backup_id"))
        # An artifact shared with a manual create is outside automatic retention.
        excluded.update(str(job["backup_id"]) for job in jobs
                        if job.get("action") == "create"
                        and job.get("reason") != "schedule"
                        and job.get("backup_id"))
        if mode:
            now = datetime.now(timezone.utc)
            known = [(job, _datetime(job.get("completed_at"))) for job in completed]
            if any(stamp is None or stamp > now for _, stamp in known):
                return []
            if mode == "protected":
                protected = self._protected_backup(completed, now)
                if protected:
                    excluded.add(str(protected["backup_id"]))
            replacement_stamp = known[0][1]
            excluded.update(str(job["backup_id"]) for job, stamp in known[1:]
                            if not self._retention_transition_allows(schedule, replacement_stamp, stamp, now))
        queued = []
        for job in completed[1:]:
            old_id = str(job["backup_id"])
            if old_id == str(completed_backup_id) or old_id in excluded:
                continue
            if cutoff is not None:
                completed_at = _datetime(job.get("completed_at"))
                if completed_at is None or completed_at >= cutoff:
                    continue
            queued.append(self.request(
                instance_id, action="delete", backup_id=old_id,
                reason="age_retention" if days else "operational_retention",
                requested_by="scheduler"))
            excluded.add(old_id)
        return queued

    def _checkpoint_receipts(self, agent_id, instance_id, replacement):
        """Bounded read of official update/maintenance history; never infer
        authority from a physical archive or an older unmarked update result."""
        with self.backend.connect() as connection:
            session = AlertSession(self.backend, connection)
            try:
                ph = self.ph
                # Do not dispatch while another game update or maintenance
                # transaction on this Agent could still hold recovery state.
                for table, condition in (
                    ("agent_game_data_jobs", "action='update' AND status IN ('queued','delivered','running')"),
                    ("instance_update_state", "state='updating'"),
                    ("instance_maintenance_runs", "status IN ('pending','running')"),
                ):
                    active = session.execute(
                        f"SELECT agent_id FROM {table} WHERE agent_id={ph} AND {condition} LIMIT 1",
                        (agent_id,)).fetchone()
                    if active:
                        return []
                jobs = [dict(row) for row in session.execute(
                    f"SELECT * FROM agent_game_data_jobs WHERE agent_id={ph} "
                    "AND action='update' AND status='completed' ORDER BY completed_at DESC LIMIT 200",
                    (agent_id,)).fetchall()]
                updates = [dict(row) for row in session.execute(
                    f"SELECT * FROM instance_update_runs WHERE agent_id={ph} "
                    "AND status='completed' ORDER BY completed_at DESC LIMIT 200",
                    (agent_id,)).fetchall()]
                maintenance = [dict(row) for row in session.execute(
                    f"SELECT * FROM instance_maintenance_runs WHERE agent_id={ph} "
                    "AND status='completed' ORDER BY completed_at DESC LIMIT 200",
                    (agent_id,)).fetchall()]
            finally:
                session.close()
        return eligible_checkpoints(agent_id=agent_id, instance_id=instance_id,
            game_jobs=jobs, update_runs=updates, maintenance_runs=maintenance,
            replacement_created_at=replacement.get("created_at"))

    def _checkpoint_retention_context(self, instance_id, history, *, pending_command_id=None):
        """Return today's eligible target receipts and fully confirmed successor.

        Re-evaluated before both enqueue and delivery. The checkpoint is not
        inserted as an ordinary backup create and cannot satisfy daily health.
        """
        if os.environ.get("DSM_BACKUP_ALLOW_AUTOMATIC_DELETION", "").strip() != "1":
            return [], None
        if len(history) >= 2000:  # incomplete history cannot disprove ownership
            return [], None
        schedule = self._workspace_schedule(instance_id) or {}
        if (schedule.get("retention_mode") != "simple" or not schedule.get("enabled")
                or not schedule.get("healthy_only")):
            return [], None
        policy = self.get_policy(instance_id) or {}
        if (not policy.get("enabled") or policy.get("mode") != "full"
                or policy.get("include_paths") or policy.get("exclude_paths")
                or not self._instance_is_healthy(instance_id)):
            return [], None
        completed = self._scheduled_backups(history)
        if not completed:
            return [], None
        replacement = completed[0]
        now = datetime.now(timezone.utc)
        created, finished = (_datetime(replacement.get(key)) for key in ("created_at", "completed_at"))
        agent_id = policy.get("agent_id")
        if (not agent_id or replacement.get("agent_id") != agent_id
                or replacement.get("instance_id") != instance_id
                or type(policy.get("revision")) is not int
                or replacement.get("policy_revision") != policy["revision"]
                or not created or not finished or not created <= finished <= now
                or not self._retention_transition_allows(schedule, finished, created, now)
                or any(item.get("backup_id") == replacement["backup_id"]
                       and item.get("action") == "delete" and item.get("status") in {"pending", "running"}
                       for item in history)):
            return [], None
        try:
            candidates = self._checkpoint_receipts(agent_id, instance_id, replacement)
        except Exception:
            # Mixed schema, unavailable receipt history or malformed state
            # cannot authorize deletion or invalidate a completed backup.
            logging.getLogger(__name__).warning("checkpoint retention evidence unavailable", exc_info=True)
            return [], None
        targets = []
        for receipt in candidates:
            target = receipt["backup_id"]
            if target == replacement["backup_id"]:
                continue
            # An ordinary/manual create with the same identity is never
            # eligible. A pending or active restore owns its archive.
            if any(item.get("backup_id") == target and (
                   item.get("action") == "create"
                   or (item.get("action") == "restore" and item.get("status") in {"pending", "running"})
                   or (item.get("action") == "delete" and item.get("status") in {"pending", "running", "completed"}
                       and (pending_command_id is None or item.get("command_id") != pending_command_id)))
                   for item in history):
                continue
            targets.append(receipt)
        return targets, replacement

    def _queue_checkpoint_cleanup(self, instance_id, completed_backup_id):
        if os.environ.get("DSM_BACKUP_ALLOW_AUTOMATIC_DELETION", "").strip() != "1":
            return []
        history = self.list_jobs(instance_id=instance_id, limit=2000)
        latest = self._scheduled_backups(history)
        if not latest or latest[0]["backup_id"] != completed_backup_id:
            return []
        candidates, replacement = self._checkpoint_retention_context(instance_id, history)
        if replacement is None or replacement["backup_id"] != completed_backup_id:
            return []
        queued = []
        for item in candidates:
            command = self.request(instance_id, action="delete", backup_id=item["backup_id"],
                reason=CHECKPOINT_RETENTION, requested_by="scheduler",
                checkpoint_replacement_id=replacement["backup_id"])
            if command:
                queued.append(command)
        return queued

    def commands_for_agent(self, agent_id, *, root: Path | None = None, checkpoint_retention_supported=False):
        self.schedule_due(agent_id);output=[]
        for job in reversed(self.list_jobs(agent_id=agent_id,status="pending",limit=100)):
            # Customer-initiated deletion is an explicit authorized request,
            # not automatic retention. Keep historical/scheduled deletions
            # fail-closed unless the operator has enabled auto-deletion.
            if (str(job.get("action") or "").lower() == "delete"
                    and str(job.get("reason") or "").strip().lower()
                    not in {"manual", "customer"}
                    and os.environ.get("DSM_BACKUP_ALLOW_AUTOMATIC_DELETION", "").strip() != "1"):
                continue
            policy=dict(self.get_policy(job["instance_id"]) or {})
            if str(job.get("action") or "") == "create":
                # #1066: pass the contractual limit in the Agent command.
                # The Agent also verifies its own RuntimeSpec limit and uses
                # the smaller one, so a stale Controller cannot grant space.
                from instance_workspace_repository import InstanceWorkspaceRepository
                workspace = InstanceWorkspaceRepository(self.backend)
                instance_id = str(job["instance_id"])
                context = workspace.instance_context(instance_id)
                stored_policy = workspace.workspace_policy(instance_id, context=context)
                resolved = resolve_workspace_resource_policy(root or ROOT, context, stored_policy)
                limit = resolved.get("storage_limit_bytes")
                if limit is not None:
                    policy["storage_limit_bytes"] = int(limit)
            schedule=self._workspace_schedule(job["instance_id"])
            if schedule is not None:
                policy["keep_single_operational"] = bool(schedule.get("keep_single_operational"))
            if job["action"] == "delete" and job.get("reason") == CHECKPOINT_RETENTION:
                if checkpoint_retention_supported is not True:
                    continue  # no weaker legacy Agent deletion path
                history = self.list_jobs(instance_id=job["instance_id"], limit=2000)
                candidates, replacement = self._checkpoint_retention_context(
                    job["instance_id"], history, pending_command_id=job["command_id"])
                source = next((item for item in candidates if item["backup_id"] == job.get("backup_id")), None)
                if not source or not replacement or replacement.get("agent_id") != agent_id:
                    continue
                policy["retention_checkpoint"] = {
                    key: source[key] for key in ("backup_id", "size_bytes", "sha256", "transaction_id", "source_job_id")
                }
                policy["retention_replacement"] = {
                    key: replacement[key] for key in ("backup_id", "size_bytes", "sha256")
                }
            if (job["action"] == "delete" and job.get("reason") == "operational_retention"
                    and (schedule or {}).get("retention_mode") in {"simple", "protected"}):
                history = self.list_jobs(instance_id=job["instance_id"], limit=2000)
                completed = self._scheduled_backups(history)
                target = str(job.get("backup_id") or "")
                now = datetime.now(timezone.utc)
                protected = self._protected_backup(completed, now) if schedule["retention_mode"] == "protected" else None
                source = next((item for item in completed if str(item["backup_id"]) == target), None)
                stamp = _datetime(source.get("completed_at")) if source else None
                replacement_stamp = _datetime(completed[0].get("completed_at")) if completed else None
                if (not completed or ("enabled" in schedule and not bool(schedule["enabled"]))
                        or not self._retention_transition_allows(schedule, replacement_stamp, stamp, now)
                        or str(completed[0]["backup_id"]) == target
                        or (protected and str(protected["backup_id"]) == target)
                        or any(str(item.get("backup_id") or "") == str(completed[0]["backup_id"])
                               and item.get("action") == "delete"
                               and item.get("status") in {"pending", "running"} for item in history)
                        or any(str(item.get("backup_id") or "") == target and (
                            item.get("action") == "restore" and item.get("status") in {"pending", "running"}
                            or item.get("action") == "create" and item.get("reason") != "schedule"
                        ) for item in history)):
                    continue
                policy["retention_replacement"] = {
                    key: completed[0][key] for key in ("backup_id", "size_bytes", "sha256")
                }
            days = self._age_retention_days(job["instance_id"]) if not (schedule or {}).get("retention_mode") else None
            if days is not None:
                policy["retention_days"] = days  # explicit no-count-prune contract to Agent
            output.append({"schema_version":1,"kind":"CapivaraBackupCommand","command_id":job["command_id"],"action":job["action"],"instance_id":job["instance_id"],"agent_id":agent_id,"backup_id":job.get("backup_id"),"reason":job.get("reason"),"policy":policy,"requested_by":job.get("requested_by")})
        return output

    def record_agent_state(self, agent_id, reports: list[Mapping[str, Any]]):
        accepted=0;now=utc_now()
        with self.backend.transaction() as connection:
            session=AlertSession(self.backend,connection)
            try:
                for report in reports[:500]:
                    command_id=str(report.get("command_id") or "");row=session.execute(f"SELECT * FROM backup_jobs WHERE command_id={self.ph} AND agent_id={self.ph}",(command_id,agent_id)).fetchone()
                    if not row:continue
                    status=str(report.get("status") or "failed").lower()
                    if status not in {"running","completed","failed"}:continue
                    backup_id=report.get("backup_id") or dict(row).get("backup_id")
                    session.execute(f"UPDATE backup_jobs SET backup_id={self.ph},status={self.ph},size_bytes={self.ph},sha256={self.ph},artifact_path={self.ph},started_at={self.ph},completed_at={self.ph},last_error={self.ph},updated_at={self.ph} WHERE command_id={self.ph}",(backup_id,status,report.get("size_bytes"),report.get("sha256"),report.get("artifact_path"),report.get("started_at") or (now if status=="running" else None),report.get("completed_at") or (now if status in {"completed","failed"} else None),report.get("last_error"),now,command_id));accepted+=1
            finally:session.close()
        # Physical deletion runs only after the successful create report is
        # committed. An interrupted/failed backup never replaces its predecessor.
        for report in reports[:500]:
            if str(report.get("status") or "").lower() != "completed":
                continue
            job = self.get_job(str(report.get("command_id") or ""))
            if (not job or job.get("agent_id") != agent_id or job.get("action") != "create" or job.get("reason") != "schedule"
                or job.get("status") != "completed" or not job.get("backup_id")
                or not job.get("sha256") or not job.get("artifact_path")):
                continue
            self._single_operational_cleanup(job["instance_id"], job["backup_id"])
            self._queue_checkpoint_cleanup(job["instance_id"], job["backup_id"])
        return accepted


__all__=["BackupRepository"]
