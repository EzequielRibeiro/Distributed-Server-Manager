"""Diagnostics are read-only and unknown log families are never authorized."""
import os
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents/linux/runtime"))
try:
    from dayz_log_diagnostics import summarize_log_generation, preview_retention
finally:
    sys.path.pop(0)


def test_summary_and_preview(tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    files = {
        "DayZServer_2026-01-01_01-00-00.RPT": b"abcd",
        "DayZServer_2026-01-02_01-00-00.RPT": b"abc",
        "DayZServer_2026-01-01_01-00-00.ADM": b"admin",
        "script_123.log": b"x",
        "script_456.log": b"yy",
        "server.cfg": b"private",
    }
    for name, contents in files.items():
        (profiles / name).write_bytes(contents)
    (profiles / "linked.log").symlink_to(profiles / "script_123.log")
    os.link(profiles / "script_456.log", profiles / "hardlink.log")
    (profiles / "nested").mkdir()
    (profiles / "nested" / "ignored.log").write_bytes(b"nested")
    now = time.time_ns()
    summary = summarize_log_generation(
        tmp_path, now_ns=now, startup_args=["-adminlog", "-doLogs", "-password=secret", "-profiles=/private"])
    assert summary["observed_log_flags"] == ["-adminlog", "-dologs"]
    assert "secret" not in str(summary) and "/private" not in str(summary)
    assert summary["unmatched_log_entries"] == 1
    assert summary["skipped_log_entries"] == 3
    assert summary["closure_proven"] is False
    counts = {row["extension"]: row["count"] for row in summary["extensions"]}
    assert counts == {".adm": 1, ".log": 1, ".rpt": 2}
    assert sum(row["bytes"] for row in summary["extensions"]) == 13
    assert any(row["family"] == "script_#.log" and not row["retention_allowlisted"]
               for row in summary["families"])
    receipt = preview_retention(tmp_path, now_ns=now)
    assert receipt["candidate_count"] == 0
    assert receipt["execution_authorized"] is False
    assert receipt["protected_by_reason"]["closure_unproven"]["count"] == 2
    assert receipt["protected_by_reason"]["administrative_log_protected"]["count"] == 1
    assert all((profiles / name).read_bytes() == contents for name, contents in files.items())


def test_profiles_link_is_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "profiles").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        summarize_log_generation(tmp_path, now_ns=time.time_ns())
