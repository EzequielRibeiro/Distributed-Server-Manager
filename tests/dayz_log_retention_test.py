"""Read-only planning: safe defaults, explicit closure, allowlist and holds."""
import importlib.util
import os
from pathlib import Path
import time

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "agents/linux/runtime/dayz_log_retention.py"
spec = importlib.util.spec_from_file_location("dayz_log_retention", SOURCE)
retention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retention)
DAY = 86400 * 1_000_000_000


def log(profiles, name, age, now):
    path = profiles / name
    path.write_bytes(b"test")
    os.utime(path, ns=(now - age * DAY, now - age * DAY))
    return path


def identity(path):
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def test_default_is_read_only_and_requires_closure(tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    now = time.time_ns()
    old = log(profiles, "DayZServer_2026-01-01_01-00-00.RPT", 10, now)
    adm = log(profiles, "DayZServer_2026-01-01_01-00-00.ADM", 60, now)
    unknown = log(profiles, "custom.log", 60, now)
    nested = profiles / "VPPAdminTools"
    nested.mkdir()
    (nested / old.name).write_bytes(b"nested")
    (profiles / "DayZServer_2026-01-01_02-00-00.RPT").symlink_to(unknown)
    before = {p.name: p.lstat().st_ino for p in profiles.iterdir()}
    result = retention.plan_dayz_logs(tmp_path, now_ns=time.time_ns())
    assert result["candidate_count"] == 0
    assert {p["reason"] for p in result["protected"]} == {
        "closure_unproven", "administrative_log_protected"}
    assert result["ignored_entries"] == 3
    assert before == {p.name: p.lstat().st_ino for p in profiles.iterdir()}
    result = retention.plan_dayz_logs(tmp_path, now_ns=time.time_ns(),
                                     closed_identities=[identity(old), identity(adm)])
    assert [p["name"] for p in result["candidates"]] == [old.name]
    assert result["candidate_bytes"] == 4
    assert old.read_bytes() == b"test"
    assert adm.exists()


def test_count_age_and_investigation_hold(tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    now = time.time_ns()
    names = ["DayZServer_2026-01-01_0%d-00-00.log" % i for i in range(4)]
    paths = [log(profiles, name, age, now) for name, age in zip(names, [1, 2, 3, 9])]
    result = retention.plan_dayz_logs(
        tmp_path, now_ns=time.time_ns(), closed_identities=list(map(identity, paths)),
        investigation_holds=[names[1]], overrides={"log": (7, 1)})
    assert {row["name"]: row["reason"] for row in result["candidates"]} == {
        names[2]: "count", names[3]: "age_and_count"}
    assert all(path.exists() for path in paths)


def test_changed_file_invalidates_closure_proof(tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    path = log(profiles, "DayZServer_2026-01-01_01-00-00.log", 10, time.time_ns())
    proof = identity(path)
    path.write_bytes(b"changed")
    result = retention.plan_dayz_logs(tmp_path, now_ns=time.time_ns(), closed_identities=[proof])
    assert result["candidate_count"] == 0
    assert result["protected"][0]["reason"] == "closure_unproven"


def test_reject_symlink_profiles_and_invalid_policy(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    instance = tmp_path / "instance"
    instance.mkdir()
    (instance / "profiles").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        retention.plan_dayz_logs(instance, now_ns=time.time_ns())
    with pytest.raises(ValueError):
        retention.plan_dayz_logs(instance, now_ns=time.time_ns(), overrides={"log": (0, 5)})


def test_admin_expiration_requires_explicit_opt_in_and_holds(tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    adm = log(profiles, "DayZServer_2026-01-01_01-00-00.ADM", 60, time.time_ns())
    args = {"now_ns": time.time_ns(), "closed_identities": [identity(adm)],
            "administrative_retention_authorized": True}
    assert retention.plan_dayz_logs(tmp_path, **args)["candidate_count"] == 1
    assert retention.plan_dayz_logs(tmp_path, investigation_holds=[adm.name], **args)["candidate_count"] == 0
    assert adm.exists()
