"""Root-custody recovery cleanup, entirely in disposable directories."""
import hashlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "agents/linux/runtime"), str(ROOT / "agents/common")]
import minecraft_serverpack_recovered_cleanup as cleanup

pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="requires root-issued receipt")


@pytest.fixture
def recovered(tmp_path):
    root = tmp_path / "instance"
    control = root / ".dsm"
    control.mkdir(parents=True)
    (root / "runtime").mkdir()
    (root / "runtime/world").write_text("restored world")
    candidate = root / "runtime.migration-failed"
    candidate.mkdir()
    (candidate / "world").write_text("staged world")
    backup = {"backup_id": "b1", "sha256": "b" * 64, "size_bytes": 123,
              "integrity_verified": True}
    journal = {"phase": "recovered", "staged_tree_sha256": cleanup._tree_hash(candidate),
               "migration_plan_sha256": "a" * 64, "backup": backup}
    (control / cleanup.JOURNAL).write_text(json.dumps(journal))
    digest = cleanup.record_recovered_candidate(root, instance_id="i1", agent_id="a1")
    record = {"status": "recovered", "operation": "minecraft_serverpack_migration",
              "instance_id": "i1", "agent_id": "a1", "recovery": {
                  "manual_recovery_required": False, "cleanup_journal_sha256": digest}}
    return root, candidate, record, backup


def run(fixture, attest=None):
    root, _, record, backup = fixture
    return cleanup.cleanup_recovered_candidate(root, instance_id="i1", agent_id="a1",
        recovery=record, attest_backup=attest or (lambda *_: backup))


def test_deferred_cleanup_keeps_active_world_and_journal(recovered):
    root, candidate, record, _ = recovered
    assert candidate.exists() and cleanup.cleanup_due(root, record)
    assert run(recovered)["status"] == "cleaned"
    assert not candidate.exists() and not (root / ".dsm" / cleanup.JOURNAL).exists()
    assert (root / "runtime/world").read_text() == "restored world"
    assert not cleanup.cleanup_due(root, record)
    assert run(recovered)["status"] == "cleaned"


def test_missing_backup_never_moves_candidate(recovered):
    root, candidate, record, _ = recovered
    with pytest.raises(RuntimeError, match="backup mismatch"):
        run(recovered, lambda *_: {})
    assert candidate.exists() and cleanup.cleanup_due(root, record)


def test_changed_candidate_is_retained(recovered):
    root, candidate, record, _ = recovered
    (candidate / "world").write_text("unique new world")
    assert run(recovered)["status"] == "retained_changed"
    archive = cleanup._archive(root, record["recovery"]["cleanup_journal_sha256"])
    assert (candidate / "world").read_text() == "unique new world"
    assert not (archive / candidate.name).exists()
    assert (root / ".dsm" / cleanup.JOURNAL).exists()


def test_replacement_candidate_never_deleted(recovered):
    root, candidate, _, _ = recovered
    candidate.rename(root / "original")
    candidate.mkdir()
    (candidate / "world").write_text("replacement")
    with pytest.raises(RuntimeError, match="identity changed"):
        run(recovered)
    assert (candidate / "world").read_text() == "replacement"


def test_interrupted_cleanup_resumes(recovered):
    root, candidate, record, _ = recovered
    with patch.object(cleanup, "_remove_managed_tree", side_effect=OSError("interrupt")):
        with pytest.raises(OSError, match="interrupt"):
            run(recovered)
    assert cleanup.cleanup_due(root, record)
    assert run(recovered)["status"] == "cleaned"
    assert (root / "runtime/world").read_text() == "restored world"


def test_no_retroactive_authority(recovered):
    root, candidate, record, _ = recovered
    record["recovery"].pop("cleanup_journal_sha256")
    with pytest.raises(RuntimeError, match="invalid recovery digest"):
        run(recovered)
    assert candidate.exists()


def test_later_game_writes_are_never_part_of_cleanup(recovered):
    root, _, _, _ = recovered
    (root / "runtime/world").write_text("new progress after restart")
    assert run(recovered)["status"] == "cleaned"
    assert (root / "runtime/world").read_text() == "new progress after restart"


def test_receipt_replay_after_archived_journal_write(recovered):
    root, candidate, record, _ = recovered
    archive = cleanup._archive(root, record["recovery"]["cleanup_journal_sha256"])
    (archive / cleanup.RECEIPT).unlink()
    assert cleanup.record_recovered_candidate(root, instance_id="i1", agent_id="a1") == record["recovery"]["cleanup_journal_sha256"]
    assert candidate.exists()
    assert run(recovered)["status"] == "cleaned"


def test_reconciler_only_invokes_cleanup_after_convergence(recovered):
    import runtime_reconciler as reconciler
    root, _, recovery, _ = recovered
    spec = {"instance_id": "i1", "environment_id": "minecraft.java.neoforge",
            "instance_state_root": str(root)}
    with patch("runtime_operations.read_recovered_migration", return_value=recovery), \
         patch.object(reconciler.privileged_materialization, "minecraft_serverpack_swap_phase",
                      return_value={"status": "cleaned"}) as helper:
        failed = {"status": "retry_wait", "observed_state": "starting"}
        reconciler._deferred_recovered_cleanup({}, spec, failed)
        helper.assert_not_called()
        healthy = {"status": "healthy", "observed_state": "running"}
        reconciler._deferred_recovered_cleanup({}, spec, healthy)
        helper.assert_called_once_with({}, spec, "cleanup-recovered")
        assert healthy == {"status": "healthy", "observed_state": "running", "recovery_cleanup": "cleaned"}
        helper.side_effect = RuntimeError("backup unavailable")
        reconciler._deferred_recovered_cleanup({}, spec, healthy)
        assert healthy["status"] == "healthy" and healthy["recovery_cleanup"] == "pending"


def test_archival_before_start_does_not_read_backup_or_remove_payload(recovered):
    from minecraft_committed_content_guard import refuse_content_sync_during_serverpack_transaction
    root, candidate, record, _ = recovered
    assert cleanup.archive_due(root, record)
    assert cleanup.cleanup_recovered_candidate(root, instance_id="i1", agent_id="a1",
        recovery=record, archive_only=True)["status"] == "archived"
    assert candidate.exists() and not (root / ".dsm" / cleanup.JOURNAL).exists()
    assert not cleanup.archive_due(root, record)
    refuse_content_sync_during_serverpack_transaction(root)
    assert cleanup.cleanup_due(root, record)
    assert run(recovered)["status"] == "cleaned"


def test_archived_metadata_allows_start_even_if_candidate_changed(recovered):
    root, candidate, record, _ = recovered
    (candidate / "world").write_text("unique progress")
    assert cleanup.cleanup_recovered_candidate(root, instance_id="i1", agent_id="a1",
        recovery=record, archive_only=True)["status"] == "archived"
    assert run(recovered)["status"] == "retained_changed"
    assert (candidate / "world").read_text() == "unique progress"


def test_recovered_journal_without_candidate_is_archived_without_backup(tmp_path):
    root = tmp_path / "instance"; control = root / ".dsm"; control.mkdir(parents=True)
    (root / "runtime").mkdir()
    (control / cleanup.JOURNAL).write_text(json.dumps({"phase": "recovered",
        "staged_tree_sha256": "a" * 64, "migration_plan_sha256": "b" * 64}))
    digest = cleanup.record_recovered_candidate(root, instance_id="i1", agent_id="a1")
    recovery = {"status": "recovered", "operation": "minecraft_serverpack_migration",
                "instance_id": "i1", "agent_id": "a1", "recovery": {
                    "manual_recovery_required": False, "cleanup_journal_sha256": digest}}
    assert cleanup.archive_due(root, recovery)
    assert cleanup.cleanup_recovered_candidate(root, instance_id="i1", agent_id="a1",
        recovery=recovery, archive_only=True)["status"] == "archived"
    assert not cleanup.cleanup_due(root, recovery)


def test_retired_candidate_returned_to_source_is_not_reported_cleaned(recovered):
    root, candidate, record, _ = recovered
    with patch.object(cleanup, "_remove_managed_tree", side_effect=OSError("interrupt")):
        with pytest.raises(OSError):
            run(recovered)
    archive = cleanup._archive(root, record["recovery"]["cleanup_journal_sha256"])
    (archive / candidate.name).rename(candidate)
    with pytest.raises(RuntimeError, match="reappeared at source"):
        run(recovered)
    assert candidate.is_dir()
