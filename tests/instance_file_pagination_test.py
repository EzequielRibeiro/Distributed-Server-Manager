"""Bounded v1 file listings, with legacy compatibility."""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(params=["linux", "windows"])
def client(request):
    path = ROOT / "agents" / request.param / "runtime" / "instance_files_client.py"
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location("pagination_" + request.param, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path.remove(str(path.parent))


def test_large_directory(client, tmp_path):
    for n in range(5001):
        (tmp_path / f"log-{n:05}.log").touch()
    (tmp_path / "aaa").mkdir()
    (tmp_path / ".dsm").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "aaa")
    with patch.object(client, "_usage", side_effect=AssertionError("unexpected recursive scan")):
        result = client._list(tmp_path, ".", {})
    assert len(result["entries"]) == 5002
    assert result["entries"][0]["name"] == "aaa"
    assert client._page_listing(result, {}) is result
    names = []
    offset = 0
    while offset is not None:
        page = client._page_listing(result, {"list_version": 1, "offset": offset, "limit": 100})
        assert len(page["entries"]) <= 100
        assert page["pagination"]["total"] == 5002
        names.extend(row["name"] for row in page["entries"])
        offset = page["pagination"]["next_offset"]
    assert names == [row["name"] for row in result["entries"]]
    assert len(set(names)) == len(names)


@pytest.mark.parametrize("options", [
    {"list_version": 2}, {"list_version": True},
    {"list_version": 1, "offset": -1},
    {"list_version": 1, "limit": 201},
    {"list_version": 1, "limit": True},
])
def test_invalid_pagination(client, options):
    with pytest.raises(ValueError):
        client._page_listing({"entries": []}, options)


def test_empty_and_shrunk_directory(client):
    page = client._page_listing({"entries": []}, {"list_version": 1, "offset": 200})
    assert page["pagination"] == {"version": 1, "offset": 0, "limit": 100,
                                 "total": 0, "next_offset": None, "previous_offset": None}
    page = client._page_listing({"entries": list(range(101))},
                                {"list_version": 1, "offset": 500})
    assert page["entries"] == [100]
    assert page["pagination"]["previous_offset"] == 0


def test_filtered_pages_and_snapshot(client, tmp_path):
    for name in ("alpha.log", "Beta.LOG", "alpha.adm", "other.txt"):
        (tmp_path / name).write_text(name)
    (tmp_path / "alpha.log.dir").mkdir()
    result = client._list(tmp_path, ".", {})
    options = {"list_version": 1, "limit": 1,
               "filters": {"query": "ALPHA", "extension": ".LOG", "sort": "name"}}
    page = client._page_listing(result, options)
    assert [e["name"] for e in page["entries"]] == ["alpha.log"]
    assert page["pagination"]["total"] == 1
    assert page["pagination"]["filters_applied"] is True
    snapshot = page["pagination"]["snapshot"]
    (tmp_path / "alpha2.log").touch()
    result = client._list(tmp_path, ".", {})
    page = client._page_listing(result, {**options, "snapshot": snapshot, "offset": 1})
    assert page["pagination"]["snapshot_changed"] is True
    assert page["pagination"]["offset"] == 0
    second = client._page_listing(result, {**options, "snapshot": page["pagination"]["snapshot"], "offset": 1})
    assert [e["name"] for e in second["entries"]] == ["alpha2.log"]
    assert second["pagination"]["snapshot_changed"] is False


def test_filter_sort_and_kind(client, tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b.log").write_bytes(b"x")
    (tmp_path / "c.log").write_bytes(b"xxx")
    result = client._list(tmp_path, ".", {})
    page = client._page_listing(result, {"list_version": 1, "filters": {"kind": "files", "sort": "size"}})
    assert [e["name"] for e in page["entries"]] == ["c.log", "b.log"]
    page = client._page_listing(result, {"list_version": 1, "filters": {"kind": "directories"}})
    assert [e["name"] for e in page["entries"]] == ["a"]


@pytest.mark.parametrize("options", [
    {"filters": []}, {"filters": {"sort": "bad"}},
    {"filters": {"extension": "../log"}}, {"filters": {"query": 3}},
    {"filters": {}, "snapshot": "bad"},
])
def test_invalid_filters(client, options):
    with pytest.raises(ValueError):
        client._page_listing({"entries": []}, {"list_version": 1, **options})


def test_listing_does_not_follow_links_or_restat_entries(client, tmp_path):
    (tmp_path / "real.log").write_text("test")
    (tmp_path / "alias.log").symlink_to(tmp_path / "real.log")
    original = client._entry
    with patch.object(client, "_entry", wraps=original) as entry:
        result = client._list(tmp_path, ".", {})
    assert [e["name"] for e in result["entries"]] == ["real.log"]
    assert all(len(call.args) == 3 and call.args[2] is not None for call in entry.call_args_list)


def test_directory_policy_applies_before_enumeration(client, tmp_path):
    secret = tmp_path / ".dsm"
    secret.mkdir()
    (secret / "private.txt").write_text("private")
    with pytest.raises(PermissionError):
        client._list(tmp_path, ".dsm", {})


def test_rotated_entries_are_skipped(client, tmp_path):
    class Vanished:
        name = "rotated.log"
        def stat(self, *, follow_symlinks):
            assert not follow_symlinks
            raise FileNotFoundError(self.name)
    class Scan:
        def __enter__(self):
            return iter([Vanished()])
        def __exit__(self, *args):
            return False
    with patch.object(client.os, "scandir", return_value=Scan()):
        assert list(client._scan_children(tmp_path)) == []

def test_date_size_ranges_and_snapshot(client, tmp_path):
    import os
    for name, size, timestamp in (("a.log", 0, 100), ("b.log", 5, 200), ("c.log", 10, 300)):
        path = tmp_path / name
        path.write_bytes(b"x" * size)
        os.utime(path, (timestamp, timestamp))
    (tmp_path / "dir").mkdir()
    result = client._list(tmp_path, ".", {})
    ranges = {"modified_from": 100, "modified_before": 300, "min_bytes": 0, "max_bytes": 5}
    options = {"list_version": 1, "limit": 1, "filters": {}, "range_filters": ranges}
    first = client._page_listing(result, options)
    assert first["pagination"]["ranges_applied"] is True
    assert first["pagination"]["total"] == 2
    assert [e["name"] for e in first["entries"]] == ["a.log"]
    second = client._page_listing(result, {**options, "offset": 1, "snapshot": first["pagination"]["snapshot"]})
    assert [e["name"] for e in second["entries"]] == ["b.log"]
    assert not second["pagination"]["snapshot_changed"]
    (tmp_path / "b.log").write_bytes(b"too large")
    os.utime(tmp_path / "b.log", (200, 200))
    changed = client._page_listing(client._list(tmp_path, ".", {}), {**options, "offset": 1, "snapshot": first["pagination"]["snapshot"]})
    assert changed["pagination"]["snapshot_changed"]
    assert changed["pagination"]["offset"] == 0
    assert changed["pagination"]["total"] == 1
    legacy = client._page_listing(result, {"list_version": 1, "filters": {}})
    assert "ranges_applied" not in legacy["pagination"]


@pytest.mark.parametrize("ranges", [
    {"min_bytes": True}, {"max_bytes": "3"}, {"min_bytes": -1},
    {"max_bytes": 9007199254740992}, {"min_bytes": 10, "max_bytes": 1},
    {"modified_from": 300, "modified_before": 300},
    {"modified_before": 1.5}, {"modified_from": None},
    {"query": "bad"}, [], None,
])
def test_invalid_ranges(client, ranges):
    with pytest.raises(ValueError):
        client._page_listing({"entries": []}, {"list_version": 1, "filters": {}, "range_filters": ranges})


def test_filtered_scan_skips_nonmatching_stat(client, tmp_path):
    for i in range(200):
        (tmp_path / f"log-{i:03d}.rpt").touch()
    (tmp_path / "target.log").write_text("test")
    (tmp_path / "target-dir.log").mkdir()
    (tmp_path / ".dsm").mkdir()
    (tmp_path / ".dsm" / "target.log").write_text("private")
    (tmp_path / "target-alias.log").symlink_to(tmp_path / "target.log")
    payload = {"list_version": 1, "filters": {"query": "target", "extension": "log"}}
    expected = client._page_listing(client._list(tmp_path, ".", {}), payload)
    real_scandir = client.os.scandir
    stat_calls = []
    class Entry:
        def __init__(self, entry):
            self.entry = entry
            self.name = entry.name
        def stat(self, *, follow_symlinks):
            assert not follow_symlinks
            stat_calls.append(self.name)
            return self.entry.stat(follow_symlinks=False)
    class Scan:
        def __init__(self, directory):
            self.scan = real_scandir(directory)
        def __enter__(self):
            return (Entry(e) for e in self.scan)
        def __exit__(self, *args):
            self.scan.close()
    with patch.object(client.os, "scandir", side_effect=Scan):
        actual = client._page_listing(client._list(tmp_path, ".", {}, payload), payload)
    assert actual == expected
    assert sorted(stat_calls) == ["target-alias.log", "target-dir.log", "target.log"]
    assert [e["name"] for e in actual["entries"]] == ["target.log"]


def test_paged_scan_limit_fails_closed_and_keeps_legacy(client, tmp_path):
    for n in range(4):
        (tmp_path / f"{n}.log").touch()
    with patch.object(client, "_MAX_PAGED_DIRECTORY_ENTRIES", 3):
        with pytest.raises(ValueError, match="safe scan limit"):
            client._list(tmp_path, ".", {}, {"list_version": 1, "filters": {"query": "missing"}})
        assert len(client._list(tmp_path, ".", {})["entries"]) == 4
    with patch.object(client, "_scan_children", side_effect=AssertionError("invalid request scanned")):
        with pytest.raises(ValueError):
            client._list(tmp_path, ".", {}, {"list_version": 1, "limit": 201})


def test_paged_scan_preserves_sorted_filter_result(client, tmp_path):
    for name in ("z.log", "A.log", "a.log", "b.rpt"):
        (tmp_path / name).write_text(name)
    (tmp_path / "dir").mkdir()
    legacy = client._list(tmp_path, ".", {})
    for filters in ({"sort": "size"}, {"sort": "name"}, {"sort": "modified"}, {"extension": "log"}):
        payload = {"list_version": 1, "filters": filters, "limit": 2}
        assert client._page_listing(client._list(tmp_path, ".", {}, payload), payload) == client._page_listing(legacy, payload)
