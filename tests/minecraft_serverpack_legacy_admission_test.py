"""Explicit legacy recovery classification does not authorize deletion."""
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "agents/linux/runtime"), str(ROOT / "agents/common")]
from minecraft_serverpack_legacy_admission import admit_legacy_history
from minecraft_serverpack_migration_swap import _tree_hash
from backup_storage_accounting import measure_instance_storage

pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="root-issued classification")


def fixture(tmp_path, recovered=False):
    root = tmp_path / "i1"; history = root / ".dsm/migration-history"
    history.mkdir(parents=True); (root / "runtime").mkdir()
    (root / "runtime/world").write_bytes(b"active")
    tmp = history / "fixture"; tmp.mkdir()
    tree = tmp / ("runtime.migration-failed" if recovered else "runtime.migration-rollback")
    tree.mkdir(); (tree / "world").write_bytes(b"historical")
    sha = _tree_hash(tree)
    data = {"phase": "recovered" if recovered else "committed",
            "original_tree_sha256": sha, "staged_tree_sha256": sha}
    raw = json.dumps(data).encode(); digest = hashlib.sha256(raw).hexdigest()
    (tmp / "minecraft-serverpack-migration.json").write_bytes(raw)
    archived = history / (("recovered-" if recovered else "") + digest[:24]); tmp.rename(archived)
    if recovered:
        (archived / "recovery-proof.json").write_text(json.dumps({
            "journal_sha256": digest, "original_runtime_sha256": sha, "candidate_sha256": sha}))
        pinned_raw = json.dumps({"phase": "committed", "original_tree_sha256": "a"*64}).encode()
        pinned = hashlib.sha256(pinned_raw).hexdigest()
        (history / pinned[:24]).mkdir()
        (history / pinned[:24] / "minecraft-serverpack-migration.json").write_bytes(pinned_raw)
    else:
        pinned = digest
    (root / ".dsm/minecraft-serverpack-archive-checkpoint.json").write_text(
        json.dumps({"schema_version": 1, "sha256": pinned}))
    return root, archived / tree.name, digest, sha


@pytest.mark.parametrize("recovered", [False, True])
def test_classifies_only_verified_historical_bytes(tmp_path, recovered):
    root, tree, digest, sha = fixture(tmp_path, recovered)
    assert measure_instance_storage(root)["recovery"] == 0
    result = admit_legacy_history(root, journal_sha256=digest, tree_sha256=sha,
                                  operation_status="completed")
    assert result["status"] == "classified" and not result["deletion_authorized"]
    assert not result["independent_backup_verified"]
    assert measure_instance_storage(root)["recovery"] == len(b"historical")
    assert (tree / "world").read_bytes() == b"historical"
    (tree / "world").write_bytes(b"new")
    assert measure_instance_storage(root)["recovery"] == 0


def test_wrong_digest_and_active_migration_fail_closed(tmp_path):
    root, tree, digest, sha = fixture(tmp_path)
    with pytest.raises(RuntimeError, match="differs from journal"):
        admit_legacy_history(root, journal_sha256=digest, tree_sha256="f"*64,
                             operation_status="completed")
    (root / "runtime.migration-stage").mkdir()
    with pytest.raises(RuntimeError, match="active migration"):
        admit_legacy_history(root, journal_sha256=digest, tree_sha256=sha,
                             operation_status="completed")
    assert measure_instance_storage(root)["recovery"] == 0


def test_modified_tree_is_not_admitted(tmp_path):
    root, tree, digest, sha = fixture(tmp_path)
    (tree / "world").write_bytes(b"other data")
    with pytest.raises(RuntimeError, match="tree digest mismatch"):
        admit_legacy_history(root, journal_sha256=digest, tree_sha256=sha,
                             operation_status="completed")
    assert measure_instance_storage(root)["recovery"] == 0
