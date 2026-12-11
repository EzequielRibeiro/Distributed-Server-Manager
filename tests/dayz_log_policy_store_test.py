"""Disposable storage tests; never use /etc or production instance data."""
import os
from pathlib import Path
import stat
import sys
import json

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents/linux/runtime"))
try:
    import dayz_log_policy_store as store
    from dayz_log_retention import DEFAULT_RETENTION
finally:
    sys.path.pop(0)


def proposal(instance="one", holds=()):
    return {"instance_id": instance, "policy": {k: {"days": d, "count": c}
            for k, (d, c) in DEFAULT_RETENTION.items()},
            "investigation_holds": sorted(holds), "administrative_logs_protected": True}


@pytest.fixture
def directory(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    fd = os.open(root, store._FLAGS)
    try:
        yield root, fd
    finally:
        os.close(fd)


def save(fd, value, expected="absent", agent="agent-a", instance="one"):
    return store._save_at(fd, agent, instance, value, expected, store.proposal_hash(value), os.geteuid())


def test_persistence_isolation_cas_and_idempotence(directory):
    root, fd = directory
    original = proposal(holds=["held.RPT"])
    record = save(fd, original)
    path = root / store._filename("agent-a", "one")
    info = path.stat()
    assert stat.S_IMODE(info.st_mode) == 0o600
    assert store._read_at(fd, "agent-a", "one", os.geteuid()) == record
    assert store._read_at(fd, "agent-b", "one", os.geteuid()) is None
    assert store._read_at(fd, "agent-a", "two", os.geteuid()) is None
    assert record["execution_authorized"] is False and record["mode"] == "dry_run"
    assert save(fd, original, record["proposal_sha256"]) == record
    assert path.stat().st_ino == info.st_ino
    with pytest.raises(ValueError, match="revision changed"):
        save(fd, original)
    with pytest.raises(ValueError, match="holds cannot be removed"):
        save(fd, proposal(), record["proposal_sha256"])
    changed = proposal(holds=["held.RPT", "second.RPT"])
    updated = save(fd, changed, record["proposal_sha256"])
    assert store._read_at(fd, "agent-a", "one", os.geteuid()) == updated
    assert sorted(p.name for p in root.iterdir()) == [path.name]


def test_invalid_confirmation_and_adm(directory):
    root, fd = directory
    value = proposal()
    with pytest.raises(ValueError, match="confirmation"):
        store._save_at(fd, "agent-a", "one", value, "absent", "bad", os.geteuid())
    value["policy"]["adm"]["count"] = 5
    with pytest.raises(ValueError, match="ADM"):
        save(fd, value)
    assert not list(root.iterdir())


def test_symlink_and_tampered_policy_rejected(directory, tmp_path):
    root, fd = directory
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    path = root / store._filename("agent-a", "one")
    path.symlink_to(outside)
    with pytest.raises(OSError):
        save(fd, proposal())
    assert outside.read_text() == "untouched"
    path.unlink()
    record = save(fd, proposal())
    record["execution_authorized"] = True
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="invalid stored"):
        store._read_at(fd, "agent-a", "one", os.geteuid())


def test_unsafe_directory_and_file_mode(directory):
    root, fd = directory
    save(fd, proposal())
    path = root / store._filename("agent-a", "one")
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        store._read_at(fd, "agent-a", "one", os.geteuid())
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    root.chmod(0o755)
    with pytest.raises(PermissionError):
        save(fd, proposal())
    assert stat.S_IMODE(root.stat().st_mode) == 0o755



def test_daily_audit_idempotence_and_revision(directory, tmp_path):
    import time
    root, fd = directory
    game = tmp_path / "game"
    profiles = game / "profiles"
    profiles.mkdir(parents=True)
    held = "DayZServer_2026-01-01_01-00-00.RPT"
    for name in (held, "DayZServer_2026-01-01_01-00-00.ADM", "DayZServer_2026-01-01_02-00-00.RPT"):
        (profiles / name).write_bytes(b"unchanged")
    before = {p.name: (p.stat().st_ino, p.stat().st_mode, p.stat().st_ctime_ns, p.read_bytes()) for p in profiles.iterdir()}
    now = time.time_ns()
    assert store._audit_at(fd, "agent-a", "one", game, now, os.geteuid())["status"] == "not_configured"
    record = save(fd, proposal(holds=[held]))
    audit = store._audit_at(fd, "agent-a", "one", game, now, os.geteuid())
    assert audit["status"] == "recorded"
    receipt = audit["receipt"]
    assert receipt["proposal_sha256"] == record["proposal_sha256"]
    assert receipt["execution_authorized"] is False and receipt["closure_proven"] is False
    assert receipt["retention"]["candidate_count"] == 0
    assert receipt["retention"]["protected_by_reason"]["investigation_hold"]["count"] == 1
    assert receipt["retention"]["protected_by_reason"]["administrative_log_protected"]["count"] == 1
    assert audit["receipt_sha256"] == store.proposal_hash(receipt)
    path = root / (store._filename("agent-a", "one").removesuffix(".json") + ".audit.json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    inode = path.stat().st_ino
    repeated = store._audit_at(fd, "agent-a", "one", game, now, os.geteuid())
    assert repeated["status"] == "already_recorded"
    assert repeated["receipt_sha256"] == audit["receipt_sha256"]
    assert path.stat().st_ino == inode
    new = proposal(holds=[held])
    new["policy"]["rpt"]["days"] = 14
    changed = save(fd, new, record["proposal_sha256"])
    second = store._audit_at(fd, "agent-a", "one", game, now, os.geteuid())
    assert second["status"] == "recorded" and second["receipt"]["proposal_sha256"] == changed["proposal_sha256"]
    tomorrow = store._audit_at(fd, "agent-a", "one", game, now + 86400 * 1000000000, os.geteuid())
    assert tomorrow["status"] == "recorded"
    with pytest.raises(ValueError, match="clock moved backwards"):
        store._audit_at(fd, "agent-a", "one", game, now, os.geteuid())
    assert before == {p.name: (p.stat().st_ino, p.stat().st_mode, p.stat().st_ctime_ns, p.read_bytes()) for p in profiles.iterdir()}


def test_audit_rejects_symlink_and_corruption(directory, tmp_path):
    import time
    root, fd = directory
    game = tmp_path / "game"
    (game / "profiles").mkdir(parents=True)
    save(fd, proposal())
    name = store._filename("agent-a", "one").removesuffix(".json") + ".audit.json"
    path = root / name
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    path.symlink_to(outside)
    with pytest.raises(OSError):
        store._audit_at(fd, "agent-a", "one", game, time.time_ns(), os.geteuid())
    assert outside.read_text() == "untouched"
    path.unlink()
    store._audit_at(fd, "agent-a", "one", game, time.time_ns(), os.geteuid())
    path.write_text("{}")
    with pytest.raises(ValueError, match="digest"):
        store._audit_at(fd, "agent-a", "one", game, time.time_ns(), os.geteuid())
