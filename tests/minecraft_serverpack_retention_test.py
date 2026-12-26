"""Retention preview never authorizes deletion or a quota exemption."""
import hashlib
import json
from pathlib import Path
import sys
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents/linux/runtime"))
from minecraft_serverpack_retention import preview


@pytest.fixture
def fixture(tmp_path):
    root = tmp_path / "instance"
    history = root / ".dsm/migration-history"
    history.mkdir(parents=True)
    backups = tmp_path / "backups"
    (backups / "instance-one").mkdir(parents=True)
    def make(phase, loader, bid):
        raw = json.dumps({"phase": phase, "target_loader_version": loader,
                          "backup": {"backup_id": bid, "integrity_verified": True,
                                     "size_bytes": 4}}).encode()
        digest = hashlib.sha256(raw).hexdigest()
        name = digest[:24] if phase == "committed" else "recovered-" + digest[:24]
        path = history / name
        path.mkdir()
        (path / "minecraft-serverpack-migration.json").write_bytes(raw)
        (path / ("runtime.migration-rollback" if phase == "committed" else "runtime.migration-failed")).mkdir()
        return name, digest
    older, _ = make("committed", "1", "backup-old")
    active, digest = make("committed", "2", "backup-current")
    recovered, _ = make("recovered", "1", "backup-failed")
    (root / ".dsm/minecraft-serverpack-archive-checkpoint.json").write_text(json.dumps({"schema_version": 1, "sha256": digest}))
    return root, backups, older, active, recovered


def test_missing_independent_backup_preserves_all(fixture):
    root, backups, older, active, recovered = fixture
    report = preview(root, backups, "instance-one", operation_status="completed")
    items = {x["history_id"]: x for x in report["histories"]}
    assert items[active]["reason"] == "active_checkpoint"
    assert items[older]["reason"] == "independent_backup_missing"
    assert items[recovered]["reason"] == "recovered_migration"
    assert all(x["disposition"] == "preserve" and not x["deletion_authorized"] for x in items.values())
    assert not report["quota_exclusion"] and not report["automatic_deletion"]


def test_present_backup_is_only_review_candidate(fixture):
    root, backups, older, active, recovered = fixture
    (backups / "instance-one/backup-old.tar.gz").write_bytes(b"data")
    report = preview(root, backups, "instance-one", operation_status="completed")
    item = next(x for x in report["histories"] if x["history_id"] == older)
    assert item["reason"] == "independent_backup_requires_verification"
    assert item["disposition"] == "review_only"
    assert not item["deletion_authorized"]
    assert (root / ".dsm/migration-history" / older).is_dir()


def test_pending_operation_blocks_entire_preview(fixture):
    root, backups, *_ = fixture
    assert preview(root, backups, "instance-one", operation_status="finalization_pending")["status"] == "blocked"
    (root / "runtime.migration-rollback").mkdir()
    assert preview(root, backups, "instance-one", operation_status="completed")["status"] == "blocked"


def test_bad_checkpoint_fails_closed(fixture):
    root, backups, _, active, _ = fixture
    journal = root / ".dsm/migration-history" / active / "minecraft-serverpack-migration.json"
    journal.write_text("{}")
    with pytest.raises(ValueError, match="checkpoint journal mismatch"):
        preview(root, backups, "instance-one", operation_status="completed")


def test_symlink_backup_does_not_count(fixture):
    root, backups, older, *_ = fixture
    external = backups / "elsewhere"
    external.write_bytes(b"data")
    (backups / "instance-one/backup-old.tar.gz").symlink_to(external)
    report = preview(root, backups, "instance-one", operation_status="completed")
    item = next(x for x in report["histories"] if x["history_id"] == older)
    assert not item["backup_present"]
    assert item["disposition"] == "preserve"


def test_cleaned_checkpoint_requires_bound_receipt(fixture):
    root, backups, _, active, _ = fixture
    entry = root / ".dsm/migration-history" / active
    journal_path = entry / "minecraft-serverpack-migration.json"
    journal = json.loads(journal_path.read_text())
    journal["migration_plan_sha256"] = "a" * 64
    journal["backup"]["sha256"] = "b" * 64
    raw = json.dumps(journal).encode()
    digest = hashlib.sha256(raw).hexdigest()
    journal_path.write_bytes(raw)
    new = entry.with_name(digest[:24]); entry.rename(new)
    (root / ".dsm/minecraft-serverpack-archive-checkpoint.json").write_text(
        json.dumps({"schema_version": 1, "sha256": digest}))
    (new / "runtime.migration-rollback").rmdir()
    from minecraft_serverpack_finalization_checkpoint import CheckpointVerificationError
    with pytest.raises(CheckpointVerificationError):
        preview(root, backups, "instance-one", operation_status="completed", agent_id="agent-one")
    receipt = new / "minecraft-serverpack-finalization-receipt.json"
    data = {"schema_version": 2, "instance_id": "instance-one", "agent_id": "agent-one",
            "journal_sha256": digest, "migration_plan_sha256": "a" * 64,
            "target_loader_version": "2", "provisioning_id": "p1", "observed_state": "running",
            "backup_sha256": "b" * 64, "rollback_identity": [1, 2], "cleanup_state": "completed"}
    receipt.write_text(json.dumps(data)); receipt.chmod(0o600)
    result = preview(root, backups, "instance-one", operation_status="completed", agent_id="agent-one")
    item = next(x for x in result["histories"] if x["history_id"] == digest[:24])
    assert item["payload_state"] == "cleaned" and not item["deletion_authorized"]
    with pytest.raises(CheckpointVerificationError):
        preview(root, backups, "instance-one", operation_status="completed", agent_id="other")
    data["backup_sha256"] = "c" * 64
    receipt.write_text(json.dumps(data))
    with pytest.raises(CheckpointVerificationError, match="backup identity mismatch"):
        preview(root, backups, "instance-one", operation_status="completed", agent_id="agent-one")
