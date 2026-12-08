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
