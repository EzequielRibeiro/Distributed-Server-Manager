"""Read-only remote proposal/receipt contract, no production privileges."""
import sys
import os
import stat
import time
from pathlib import Path
from unittest.mock import Mock
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "dashboard"), str(ROOT / "agents/linux/runtime")]
try:
    from admin_dayz_log_policy import prepare_proposal, queue_remote_preview, remote_preview_status
    from dayz_log_remote_preview import remote_preview
    from dayz_log_diagnostics import summarize_log_generation, preview_retention
finally:
    del sys.path[:2]

ID = "fixture"
AGENT = "agent-a"
OID = "dayz-op-" + "a" * 32
ADMIN = {"role": "admin", "username": "fixture-admin"}


def fixture(tmp_path):
    root = tmp_path / "game"
    profiles = root / "profiles"
    profiles.mkdir(parents=True)
    held = "DayZServer_2026-01-01_00-00-00.RPT"
    for name in (held, "DayZServer_2026-01-01_00-00-00.ADM",
                 "DayZServer_2026-01-02_00-00-00.LOG", "other.txt"):
        (profiles / name).write_bytes(b"unchanged")
    record = {"instance_id": ID, "agent_id": AGENT, "game_id": "dayz",
              "files_root": str(root), "instance_state_root": str(root)}
    repo = Mock(instance_context=Mock(return_value=record))
    proposal = prepare_proposal(user=ADMIN, repo=repo, instance_id=ID)["proposal"]
    body = {k: proposal[k] for k in ("instance_id", "policy", "investigation_holds")}
    body["investigation_holds"] = [held]
    checked = prepare_proposal(user=ADMIN, repo=repo, instance_id=ID, payload=body)
    body["proposal_sha256"] = checked["proposal_sha256"]
    operations = Mock(enqueue=Mock(return_value={"operation_id": OID, "status": "queued"}))
    return root, record, repo, body, operations


def test_remote_roundtrip_preserves_game_files(tmp_path):
    root, record, repo, body, operations = fixture(tmp_path)
    before = {p.name: (p.stat().st_ino, p.stat().st_mode, p.stat().st_ctime_ns, p.read_bytes())
              for p in (root / "profiles").iterdir()}
    queued = queue_remote_preview(user=ADMIN, repo=repo, operations=operations, instance_id=ID, payload=body)
    command = operations.enqueue.call_args.kwargs
    assert queued["execution_authorized"] is False and command["requested_by"] == "fixture-admin"
    report = remote_preview({"agent_id": AGENT}, record, ID, command)
    operations.snapshot.return_value = {**command, "status": "completed", "result": {
        "action": command["action"], "operation_id": OID, "instance_id": ID, "result": report}}
    result = remote_preview_status(user=ADMIN, repo=repo, operations=operations, instance_id=ID, operation_id=OID)
    assert result["retention"]["candidate_count"] == 0
    assert result["retention"]["protected_by_reason"]["investigation_hold"]["count"] == 1
    assert result["retention"]["protected_by_reason"]["administrative_log_protected"]["count"] == 1
    assert result["stored_policy_checked"] is False
    assert before == {p.name: (p.stat().st_ino, p.stat().st_mode, p.stat().st_ctime_ns, p.read_bytes())
                      for p in (root / "profiles").iterdir()}
    report["execution_authorized"] = True
    with pytest.raises(ValueError):
        remote_preview_status(user=ADMIN, repo=repo, operations=operations, instance_id=ID, operation_id=OID)


def test_remote_preview_traverses_search_only_root_without_granting_access(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("requires unprivileged Agent semantics")
    root, record, repo, body, operations = fixture(tmp_path)
    profiles = root / "profiles"
    root_mode = stat.S_IMODE(root.stat().st_mode)
    profiles_mode = stat.S_IMODE(profiles.stat().st_mode)
    before = {p.name: (p.stat().st_ino, p.stat().st_mode, p.stat().st_ctime_ns, p.read_bytes())
              for p in profiles.iterdir()}
    queue_remote_preview(user=ADMIN, repo=repo, operations=operations, instance_id=ID, payload=body)
    command = operations.enqueue.call_args.kwargs
    # Reproduce a 0710 root as the CI user: search is allowed, listing is not.
    root.chmod(0o110)
    try:
        with pytest.raises(PermissionError):
            os.listdir(root)
        report = remote_preview({"agent_id": AGENT}, record, ID, command)
        assert report["execution_authorized"] is False
        assert report["retention"]["candidate_count"] == 0
        assert report["retention"]["candidate_bytes"] == 0
        assert report["retention"]["protected_by_reason"]["investigation_hold"]["count"] == 1
        assert report["retention"]["protected_by_reason"]["administrative_log_protected"]["count"] == 1
        summary = summarize_log_generation(root, now_ns=time.time_ns())
        assert summary["scanned_entries"] == len(before)
        assert summary["closure_proven"] is False
        assert stat.S_IMODE(root.stat().st_mode) == 0o110
        assert stat.S_IMODE(profiles.stat().st_mode) == profiles_mode
        assert before == {p.name: (p.stat().st_ino, p.stat().st_mode, p.stat().st_ctime_ns, p.read_bytes())
                          for p in profiles.iterdir()}
        # The descriptor must not bypass missing read permission on profiles.
        profiles.chmod(0o110)
        with pytest.raises(RuntimeError, match="profiles unavailable"):
            remote_preview({"agent_id": AGENT}, record, ID, command)
        with pytest.raises(PermissionError):
            summarize_log_generation(root, now_ns=time.time_ns())
    finally:
        profiles.chmod(profiles_mode)
        root.chmod(root_mode)


def test_metadata_observation_rejects_symlink_instance_root(tmp_path):
    root, *_ = fixture(tmp_path)
    linked = tmp_path / "linked"
    linked.symlink_to(root, target_is_directory=True)
    with pytest.raises(OSError):
        summarize_log_generation(linked, now_ns=time.time_ns())
    with pytest.raises(OSError):
        preview_retention(linked, now_ns=time.time_ns())


@pytest.mark.parametrize("role", ["customer", "controller", "operator"])
def test_remote_denied_before_lookup(tmp_path, role):
    _, _, repo, body, operations = fixture(tmp_path)
    repo.reset_mock()
    with pytest.raises(PermissionError):
        queue_remote_preview(user={"role": role}, repo=repo, operations=operations, instance_id=ID, payload=body)
    with pytest.raises(PermissionError):
        remote_preview_status(user={"role": role}, repo=repo, operations=operations, instance_id=ID, operation_id=OID)
    repo.instance_context.assert_not_called()
    operations.enqueue.assert_not_called()
    operations.snapshot.assert_not_called()


@pytest.mark.parametrize("tamper", ["digest", "agent", "root", "symlink", "closure"])
def test_agent_rejects_tampering(tmp_path, tamper):
    root, record, repo, body, operations = fixture(tmp_path)
    queue_remote_preview(user=ADMIN, repo=repo, operations=operations, instance_id=ID, payload=body)
    command = operations.enqueue.call_args.kwargs
    if tamper == "digest":
        command["payload"]["proposal_sha256"] = "bad"
    elif tamper == "agent":
        command["agent_id"] = "foreign"
    elif tamper == "root":
        record["files_root"] = "/etc"
    elif tamper == "symlink":
        (root / "profiles").rename(root / "real")
        (root / "profiles").symlink_to(root / "real")
    else:
        command["payload"]["closed_identities"] = []
    with pytest.raises((ValueError, PermissionError, RuntimeError)):
        remote_preview({"agent_id": AGENT}, record, ID, command)


def test_customer_boundary_and_priority():
    repository = (ROOT / "database/dayz_management_repository.py").read_text()
    customer = (ROOT / "dashboard/customer_dayz_http.py").read_text()
    assert "AND action<>'log_retention_preview'" in repository
    assert "CASE WHEN action='log_retention_preview' THEN 1 ELSE 0 END" in repository
    assert 'current.get("action")=="log_retention_preview"' in customer
    assert 'elif action=="log_retention_preview"' not in customer



def test_real_sql_queue_priority_and_access_boundary(tmp_path):
    from contextlib import contextmanager
    import sqlite3
    sys.path[:0] = [str(ROOT / "database"), str(ROOT)]
    try:
        from dayz_management_repository import DayZManagementRepository, DayZOperationConflict
        from dayz_management_schema import dayz_management_ddl
    finally:
        del sys.path[:2]

    class FixtureBackend:
        name = "sqlite"

        def __init__(self):
            self.db = sqlite3.connect(":memory:")
            self.db.row_factory = sqlite3.Row
            self.db.executescript("CREATE TABLE agents(id TEXT PRIMARY KEY,status TEXT);"
                                  "CREATE TABLE instances(id TEXT PRIMARY KEY,agent_id TEXT,game_id TEXT);"
                                  "INSERT INTO agents VALUES ('agent-a','active'),('agent-b','active');"
                                  "INSERT INTO instances VALUES ('fixture','agent-a','dayz');"
                                  + dayz_management_ddl("sqlite"))
            self.db.commit()

        @contextmanager
        def connect(self):
            yield self.db

        @contextmanager
        def transaction(self):
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                yield self.db

    backend = FixtureBackend()
    try:
        _, _, repo, body, _ = fixture(tmp_path)
        ops = DayZManagementRepository(backend)
        queued = queue_remote_preview(user=ADMIN, repo=repo, operations=ops, instance_id=ID, payload=body)
        oid = queued["operation_id"]
        assert queue_remote_preview(user=ADMIN, repo=repo, operations=ops, instance_id=ID, payload=body)["operation_id"] == oid
        with pytest.raises(DayZOperationConflict):
            ops.enqueue(agent_id=AGENT, instance_id=ID, action="log_retention_preview", payload={"different":True})
        assert remote_preview_status(user=ADMIN, repo=repo, operations=ops, instance_id=ID, operation_id=None)["operation_id"] == oid
        assert ops.list_for_instance(ID) == []
        assert ops.command_for_agent("agent-b") is None
        ordinary = ops.enqueue(agent_id=AGENT, instance_id=ID, action="discover_missions")
        assert ops.command_for_agent(AGENT)["operation_id"] == ordinary["operation_id"]
        ops.mark_delivered(ordinary["operation_id"])
        ops.apply_result(AGENT, {"operation_id": ordinary["operation_id"], "instance_id": ID,
                                 "status": "completed", "action": "discover_missions"})
        command = ops.command_for_agent(AGENT)
        assert command["operation_id"] == oid
        ops.mark_delivered(oid)
        report = {"operation_id": oid, "instance_id": ID, "action": "log_retention_preview",
                  "status": "completed", "result": remote_preview({"agent_id": AGENT},
                      repo.instance_context.return_value, ID, command)}
        with pytest.raises(PermissionError):
            ops.apply_result("agent-b", report)
        with pytest.raises(ValueError):
            ops.apply_result(AGENT, {**report, "action": "wipe"})
        ops.apply_result(AGENT, report)
        checked = remote_preview_status(user=ADMIN, repo=repo, operations=ops, instance_id=ID, operation_id=oid)
        assert checked["retention"]["candidate_count"] == 0
        assert [x["operation_id"] for x in ops.list_for_instance(ID)] == [ordinary["operation_id"]]
        assert ops.command_for_agent(AGENT) is None
        # Expire only stale preview rows, including delivered requests.
        stale = queue_remote_preview(user=ADMIN, repo=repo, operations=ops, instance_id=ID, payload=body)
        old_id = stale["operation_id"]
        ops.mark_delivered(old_id)
        backend.db.execute("UPDATE dayz_operations SET created_at=? WHERE operation_id=?", ("2020-01-01T00:00:00Z",old_id))
        backend.db.commit()
        fresh = queue_remote_preview(user=ADMIN, repo=repo, operations=ops, instance_id=ID, payload=body)
        assert fresh["operation_id"] != old_id
        assert ops.snapshot(old_id)["last_error"] == "preview_expired"
        assert ops.apply_result(AGENT,{**report,"operation_id":old_id})["status"] == "failed"
        assert ops.command_for_agent(AGENT)["operation_id"] == fresh["operation_id"]
        backend.db.execute("UPDATE dayz_operations SET created_at=? WHERE operation_id=?", ("2020-01-01T00:00:00Z",fresh["operation_id"]))
        backend.db.commit()
        assert ops.command_for_agent(AGENT) is None
        assert ops.snapshot(fresh["operation_id"])["status"] == "failed"
    finally:
        backend.db.close()


def test_no_preview_history(tmp_path):
    _, _, repo, _, ops = fixture(tmp_path)
    ops.latest_admin_preview.return_value = None
    assert remote_preview_status(user=ADMIN, repo=repo, operations=ops, instance_id=ID, operation_id=None)["status"] == "not_requested"
    ops.latest_admin_preview.assert_called_once_with(AGENT, ID)
