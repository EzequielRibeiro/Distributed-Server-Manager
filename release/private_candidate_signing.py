#!/usr/bin/env python3
"""Validate and sign an allowlisted private Capivara DSM candidate.

The build job has no signing credentials. A separate protected main-branch
workflow calls this module on downloaded artifacts, revalidates their commit,
manifest, archive contents and checksums, then signs provenance sidecars with
the enrolled DSM publisher key. This module never publishes a release/tag.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tarfile
import tempfile

SHA40 = re.compile(r"[0-9a-f]{40}\Z")
SHA64 = re.compile(r"[0-9a-f]{64}\Z")
REPOSITORY = "EzequielRibeiro/Distributed-Server-Manager"
CONTROLLER_KIND = "controller"
AGENT_KIND = "agent-linux"


class CandidateBlocked(RuntimeError):
    pass


def _run_git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], check=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=30, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                                "GIT_CONFIG_NOSYSTEM": "1",
                                                "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateBlocked("candidate_git_validation_failed") from exc
    return result.stdout.decode("utf-8", errors="strict").strip()


def _git_bytes(repo: Path, ref: str, path: str) -> bytes:
    try:
        result = subprocess.run(["git", "-C", str(repo), "show", f"{ref}:{path}"],
                                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=30, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                                "GIT_CONFIG_NOSYSTEM": "1",
                                                "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateBlocked("candidate_tree_file_unavailable") from exc
    return result.stdout


def _json_bytes(data: bytes, label: str) -> dict:
    try:
        value = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CandidateBlocked(f"{label}_invalid_json") from exc
    if type(value) is not dict:
        raise CandidateBlocked(f"{label}_invalid_object")
    return value


def _load_allowlist(path: Path) -> dict:
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
            raise CandidateBlocked("allowlist_file_invalid")
        return _json_bytes(path.read_bytes(), "allowlist")
    except OSError as exc:
        raise CandidateBlocked("allowlist_unavailable") from exc


def candidate_entry(allowlist_path: Path, package_commit: str) -> dict:
    if type(package_commit) is not str or not SHA40.fullmatch(package_commit):
        raise CandidateBlocked("package_commit_invalid")
    allowlist = _load_allowlist(allowlist_path)
    if allowlist.get("schema_version") != 1 or allowlist.get("kind") != "CapivaraPrivateCandidateAllowlist":
        raise CandidateBlocked("allowlist_contract_invalid")
    entries = allowlist.get("candidates")
    if type(entries) is not list:
        raise CandidateBlocked("allowlist_candidates_invalid")
    matches = [item for item in entries if type(item) is dict and item.get("package_commit") == package_commit]
    if len(matches) != 1:
        raise CandidateBlocked("package_commit_not_allowlisted")
    entry = matches[0]
    if (type(entry.get("version")) is not str
            or not re.fullmatch(r"2\.0\.133-rc\.[1-9][0-9]*", entry["version"])
            or type(entry.get("approved_source_commit")) is not str
            or not SHA40.fullmatch(entry["approved_source_commit"])
            or type(entry.get("approved_source_tree")) is not str
            or not SHA40.fullmatch(entry["approved_source_tree"])):
        raise CandidateBlocked("allowlist_entry_identity_invalid")
    paths = entry.get("packaging_only_paths")
    if (type(paths) is not list or any(type(p) is not str for p in paths)
            or len(paths) != len(set(paths))):
        raise CandidateBlocked("allowlist_path_set_invalid")
    expected = {
        "version",
        "release/readiness-v2.json",
        f"release/RELEASE_NOTES_{entry['version']}.md",
        "release/private-candidate-source-map.json",
    }
    if set(paths) != expected:
        raise CandidateBlocked("allowlist_path_scope_invalid")
    return entry


def validate_candidate_commit(repo: Path, allowlist_path: Path,
                              package_commit: str) -> dict:
    repo = Path(repo).resolve(strict=True)
    entry = candidate_entry(allowlist_path, package_commit)
    source = entry["approved_source_commit"]
    if (_run_git(repo, "rev-parse", f"{package_commit}^{{commit}}") != package_commit
            or _run_git(repo, "rev-parse", f"{source}^{{commit}}") != source):
        raise CandidateBlocked("candidate_commit_unavailable")
    if _run_git(repo, "rev-parse", f"{source}^{{tree}}") != entry["approved_source_tree"]:
        raise CandidateBlocked("approved_source_tree_mismatch")
    parents = _run_git(repo, "show", "-s", "--format=%P", package_commit).split()
    if parents != [source]:
        raise CandidateBlocked("candidate_parent_not_approved_source")
    changed = _run_git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r",
                       source, package_commit).splitlines()
    if set(changed) != set(entry["packaging_only_paths"]) or len(changed) != len(set(changed)):
        raise CandidateBlocked("candidate_contains_non_packaging_changes")
    version = _git_bytes(repo, package_commit, "version").decode("ascii", errors="strict").strip()
    if version != entry["version"]:
        raise CandidateBlocked("candidate_version_mismatch")
    readiness = _json_bytes(_git_bytes(repo, package_commit, "release/readiness-v2.json"),
                            "candidate_readiness")
    if (readiness.get("release_version") != version
            or readiness.get("tag_name") != f"v{version}"
            or readiness.get("publish_release") is not False
            or readiness.get("release_authorized") is not False
            or readiness.get("status") != "candidate"):
        raise CandidateBlocked("candidate_readiness_contract_invalid")
    source_map = _json_bytes(_git_bytes(repo, package_commit,
                                        "release/private-candidate-source-map.json"),
                             "candidate_source_map")
    if (source_map.get("schema_version") != 1
            or source_map.get("kind") != "CapivaraPrivateCandidateSourceMap"
            or source_map.get("candidate_version") != version
            or source_map.get("approved_source_commit") != source
            or source_map.get("approved_source_tree") != entry.get("approved_source_tree")
            or source_map.get("packaging_only_paths") != entry["packaging_only_paths"]
            or source_map.get("publish_release") is not False
            or source_map.get("release_authorized") is not False):
        raise CandidateBlocked("candidate_source_map_mismatch")
    notes = _git_bytes(repo, package_commit,
                       f"release/RELEASE_NOTES_{version}.md").decode("utf-8", errors="strict")
    if "Private homologation candidate" not in notes:
        raise CandidateBlocked("private_candidate_notes_missing")
    return {"version": version, "package_commit": package_commit,
            "approved_source_commit": source,
            "approved_source_tree": entry["approved_source_tree"],
            "packaging_only_paths": sorted(changed)}


def _safe_file(path: Path, limit: int) -> bytes:
    try:
        st = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size <= 0
                or st.st_size > limit or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            raise CandidateBlocked("artifact_file_not_private_regular_file")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino, opened.st_size) != (st.st_dev, st.st_ino, st.st_size):
                raise CandidateBlocked("artifact_replaced_during_open")
            data = bytearray()
            while len(data) <= limit:
                block = os.read(fd, min(1024 * 1024, limit + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
            if len(data) != st.st_size:
                raise CandidateBlocked("artifact_changed_during_read")
            return bytes(data)
        finally:
            os.close(fd)
    except OSError as exc:
        raise CandidateBlocked("artifact_file_unavailable") from exc


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _verify_checksum(dist: Path, archive_name: str, archive: bytes) -> bytes:
    checksum_path = dist / f"{archive_name}.sha256"
    checksum = _safe_file(checksum_path, 1024)
    try:
        fields = checksum.decode("ascii").strip().split()
    except UnicodeDecodeError as exc:
        raise CandidateBlocked("checksum_not_ascii") from exc
    if len(fields) != 2 or fields[0] != _sha256(archive) or fields[1].lstrip("*") != archive_name:
        raise CandidateBlocked("archive_checksum_mismatch")
    return checksum


def _safe_member(member: tarfile.TarInfo, expected_prefix: str) -> None:
    name = member.name
    path = PurePosixPath(name)
    if (path.is_absolute() or ".." in path.parts or "\\" in name
            or not path.parts or path.as_posix() != name.rstrip("/")
            or (name != expected_prefix.rstrip("/") and not name.startswith(expected_prefix))):
        raise CandidateBlocked("archive_member_path_unsafe")
    if not (member.isdir() or member.isfile()):
        raise CandidateBlocked("archive_member_type_unsafe")


def _members(archive_bytes: bytes, expected_prefix: str) -> tuple[tarfile.TarFile, dict[str, tarfile.TarInfo]]:
    import io
    try:
        tar = tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz")
        rows = tar.getmembers()
    except (tarfile.TarError, OSError) as exc:
        raise CandidateBlocked("candidate_archive_invalid") from exc
    result = {}
    for member in rows:
        _safe_member(member, expected_prefix)
        if member.name in result:
            tar.close()
            raise CandidateBlocked("archive_duplicate_member")
        result[member.name] = member
    return tar, result


def _package_names(version: str, signed: bool) -> set[str]:
    if type(version) is not str or not re.fullmatch(r"2\.0\.133-rc\.[1-9][0-9]*", version):
        raise CandidateBlocked("artifact_bundle_version_invalid")
    controller = f"capivara-dsm-{version}"
    agent = f"capivara-agent-linux-{version}"
    names = {
        f"{controller}.tar.gz", f"{controller}.manifest.json", f"{controller}.tar.gz.sha256",
        f"{agent}.tar.gz", f"{agent}.manifest.json", f"{agent}.tar.gz.sha256",
        "private-candidate-build-reference.json",
    }
    if signed:
        names.update({f"{controller}.provenance.json", f"{controller}.provenance.sig",
                      f"{agent}.private-candidate.json", f"{agent}.private-candidate.sig"})
    return names


def _require_inventory(dist: Path, names: set[str]) -> None:
    try:
        entries = list(dist.iterdir())
    except OSError as exc:
        raise CandidateBlocked("artifact_directory_unavailable") from exc
    if ({item.name for item in entries} != names
            or any(item.is_symlink() or not item.is_file() for item in entries)):
        raise CandidateBlocked("artifact_directory_inventory_mismatch")


def bundle_artifacts(dist: Path, output: Path, version: str, signed: bool = False) -> dict:
    dist = Path(dist).resolve(strict=True)
    output = Path(output)
    names = _package_names(version, signed)
    _require_inventory(dist, names)
    if output.exists() or output.is_symlink():
        raise CandidateBlocked("bundle_output_already_exists")
    try:
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            with tarfile.open(fileobj=stream, mode="w:gz") as archive:
                for name in sorted(names):
                    payload = _safe_file(dist / name, 4 * 1024 * 1024 * 1024)
                    member = tarfile.TarInfo(name)
                    member.size = len(payload)
                    member.mode = 0o600
                    archive.addfile(member, __import__("io").BytesIO(payload))
            stream.flush()
            os.fsync(stream.fileno())
    except (OSError, tarfile.TarError) as exc:
        try:
            output.unlink()
        except OSError:
            pass
        raise CandidateBlocked("artifact_bundle_failed") from exc
    return {"bundle": output.name, "files": sorted(names), "signed": signed}


def unbundle_artifacts(bundle: Path, dist: Path, version: str, signed: bool = False) -> dict:
    bundle_bytes = _safe_file(Path(bundle), 8 * 1024 * 1024 * 1024)
    dist = Path(dist)
    if dist.exists() and (dist.is_symlink() or not dist.is_dir() or any(dist.iterdir())):
        raise CandidateBlocked("artifact_unpack_directory_not_empty")
    dist.mkdir(mode=0o700, parents=True, exist_ok=True)
    names = _package_names(version, signed)
    import io
    try:
        archive = tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz")
        rows = archive.getmembers()
    except (tarfile.TarError, OSError) as exc:
        raise CandidateBlocked("artifact_bundle_invalid") from exc
    try:
        if (len(rows) != len(names) or {item.name for item in rows} != names
                or any(not item.isfile() or item.issym() or item.islnk()
                       or item.size <= 0 or item.size > 4 * 1024 * 1024 * 1024
                       for item in rows)):
            raise CandidateBlocked("artifact_bundle_inventory_invalid")
        for member in rows:
            stream = archive.extractfile(member)
            if stream is None:
                raise CandidateBlocked("artifact_bundle_member_unreadable")
            fd = os.open(dist / member.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0), 0o600)
            total = 0
            try:
                with os.fdopen(fd, "wb") as destination:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        total += len(block)
                        if total > member.size:
                            raise CandidateBlocked("artifact_bundle_member_size_invalid")
                        destination.write(block)
                    if total != member.size:
                        raise CandidateBlocked("artifact_bundle_member_size_invalid")
                    destination.flush()
                    os.fsync(destination.fileno())
            finally:
                stream.close()
    except BaseException:
        for item in dist.iterdir():
            try:
                item.unlink()
            except OSError:
                pass
        raise
    finally:
        archive.close()
    return {"directory": str(dist), "files": sorted(names), "signed": signed}


def _extract_member(tar: tarfile.TarFile, members: dict[str, tarfile.TarInfo], name: str,
                    limit: int = 1024 * 1024) -> bytes:
    member = members.get(name)
    if member is None or not member.isfile() or member.size > limit:
        raise CandidateBlocked("archive_manifest_member_invalid")
    stream = tar.extractfile(member)
    if stream is None:
        raise CandidateBlocked("archive_manifest_unreadable")
    data = stream.read(limit + 1)
    if len(data) != member.size or len(data) > limit:
        raise CandidateBlocked("archive_manifest_size_invalid")
    return data


def create_build_reference(repo: Path, allowlist_path: Path, package_commit: str,
                           reference_dist: Path, output: Path) -> dict:
    """Record hashes from a second clean, no-secret build of the same allowlisted tree."""
    identity = validate_candidate_commit(repo, allowlist_path, package_commit)
    reference_dist = Path(reference_dist).resolve(strict=True)
    version = identity["version"]
    names = []
    for stem in (f"capivara-dsm-{version}", f"capivara-agent-linux-{version}"):
        names.extend((f"{stem}.tar.gz", f"{stem}.manifest.json", f"{stem}.tar.gz.sha256"))
    artifacts = []
    for name in names:
        payload = _safe_file(reference_dist / name, 4 * 1024 * 1024 * 1024)
        artifacts.append({"name": name, "sha256": _sha256(payload), "size": len(payload)})
    document = {
        "schema_version": 1,
        "kind": "CapivaraPrivateCandidateIndependentBuildReference",
        "repository": REPOSITORY,
        "package_commit": package_commit,
        "approved_source_commit": identity["approved_source_commit"],
        "approved_source_tree": identity["approved_source_tree"],
        "version": version,
        "artifacts": artifacts,
    }
    data = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
    target = Path(output)
    if target.exists() or target.is_symlink():
        raise CandidateBlocked("build_reference_output_exists")
    _write_exclusive(target, data, 0o600)
    return document


def verify_packages(repo: Path, allowlist_path: Path, package_commit: str,
                    dist: Path) -> dict:
    identity = validate_candidate_commit(repo, allowlist_path, package_commit)
    dist = Path(dist).resolve(strict=True)
    version = identity["version"]
    source = identity["approved_source_commit"]
    result = {"version": version, "package_commit": package_commit,
              "approved_source_commit": source, "artifacts": []}

    controller_name = f"capivara-dsm-{version}.tar.gz"
    controller_bytes = _safe_file(dist / controller_name, 4 * 1024 * 1024 * 1024)
    controller_manifest_bytes = _safe_file(dist / f"capivara-dsm-{version}.manifest.json", 1024 * 1024)
    controller_manifest = _json_bytes(controller_manifest_bytes, "controller_manifest")
    checksum = _verify_checksum(dist, controller_name, controller_bytes)
    prefix = f"capivara-dsm-{version}/"
    tar, members = _members(controller_bytes, prefix)
    try:
        internal = _extract_member(tar, members, prefix + "release-manifest.json")
        if internal != controller_manifest_bytes:
            raise CandidateBlocked("controller_manifest_not_bound_to_archive")
        map_bytes = _extract_member(tar, members, prefix + "release/private-candidate-source-map.json")
        source_map = _json_bytes(map_bytes, "controller_source_map")
        expected_source_map = _git_bytes(repo, package_commit,
                                         "release/private-candidate-source-map.json")
        if (controller_manifest.get("schema_version") != 1
                or controller_manifest.get("kind") != "CapivaraReleaseManifest"
                or controller_manifest.get("version") != version
                or controller_manifest.get("git_commit") != package_commit
                or controller_manifest.get("archive") != controller_name
                or type(controller_manifest.get("file_count")) is not int
                or map_bytes != expected_source_map
                or source_map.get("approved_source_commit") != source
                or source_map.get("approved_source_tree") != identity["approved_source_tree"]
                or source_map.get("candidate_version") != version
                or source_map.get("publish_release") is not False
                or source_map.get("release_authorized") is not False):
            raise CandidateBlocked("controller_manifest_identity_mismatch")
        if sum(1 for member in members.values() if member.isfile()) != controller_manifest.get("file_count"):
            raise CandidateBlocked("controller_manifest_file_count_mismatch")
    finally:
        tar.close()
    result["artifacts"].append({"kind": CONTROLLER_KIND, "archive": controller_name,
        "archive_sha256": _sha256(controller_bytes), "manifest": f"capivara-dsm-{version}.manifest.json",
        "manifest_sha256": _sha256(controller_manifest_bytes),
        "checksum": f"{controller_name}.sha256", "checksum_sha256": _sha256(checksum)})

    agent_name = f"capivara-agent-linux-{version}.tar.gz"
    agent_bytes = _safe_file(dist / agent_name, 2 * 1024 * 1024 * 1024)
    agent_manifest_bytes = _safe_file(dist / f"capivara-agent-linux-{version}.manifest.json", 1024 * 1024)
    agent_manifest = _json_bytes(agent_manifest_bytes, "agent_manifest")
    agent_checksum = _verify_checksum(dist, agent_name, agent_bytes)
    agent_prefix = f"capivara-agent-linux-{version}/"
    agent_tar, agent_members = _members(agent_bytes, agent_prefix)
    try:
        internal_manifest = _extract_member(agent_tar, agent_members, agent_prefix + "manifest.json")
        if internal_manifest != agent_manifest_bytes:
            raise CandidateBlocked("agent_manifest_not_bound_to_archive")
        required = agent_manifest.get("required_files")
        files = agent_manifest.get("files")
        if (agent_manifest.get("schema_version") != 1
                or agent_manifest.get("kind") != "CapivaraAgentPackage"
                or agent_manifest.get("platform") != "linux"
                or agent_manifest.get("version") != version
                or agent_manifest.get("git_commit") != package_commit
                or agent_manifest.get("channel") != "beta"
                or type(required) is not list or any(type(p) is not str for p in required)
                or len(required) != len(set(required)) or type(files) is not dict
                or set(files) != set(required)):
            raise CandidateBlocked("agent_manifest_identity_invalid")
        listed_archive_files = {name[len(agent_prefix):] for name, member in agent_members.items()
                                if member.isfile() and name != agent_prefix + "manifest.json"}
        if listed_archive_files != set(required):
            raise CandidateBlocked("agent_manifest_inventory_mismatch")
        for relative in required:
            path = PurePosixPath(relative)
            if (path.is_absolute() or ".." in path.parts or "\\" in relative
                    or not relative or not path.parts or path.as_posix() != relative):
                raise CandidateBlocked("agent_manifest_path_unsafe")
            entry = files.get(relative)
            if (type(entry) is not dict or type(entry.get("size")) is not int
                    or type(entry.get("sha256")) is not str
                    or not SHA64.fullmatch(entry["sha256"])):
                raise CandidateBlocked("agent_manifest_file_record_invalid")
            member_name = agent_prefix + relative
            member = agent_members.get(member_name)
            if member is None or not member.isfile():
                raise CandidateBlocked("agent_manifest_member_missing")
            stream = agent_tar.extractfile(member)
            if stream is None:
                raise CandidateBlocked("agent_package_file_unreadable")
            digest = hashlib.sha256()
            size = 0
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                size += len(block)
                digest.update(block)
            if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
                raise CandidateBlocked("agent_package_file_hash_mismatch")
        version_bytes = _extract_member(agent_tar, agent_members, agent_prefix + "VERSION", 128)
        if version_bytes.decode("ascii", errors="strict").strip() != version:
            raise CandidateBlocked("agent_package_version_mismatch")
    finally:
        agent_tar.close()
    result["artifacts"].append({"kind": AGENT_KIND, "archive": agent_name,
        "archive_sha256": _sha256(agent_bytes), "manifest": f"capivara-agent-linux-{version}.manifest.json",
        "manifest_sha256": _sha256(agent_manifest_bytes),
        "checksum": f"{agent_name}.sha256", "checksum_sha256": _sha256(agent_checksum)})
    reference = _json_bytes(_safe_file(dist / "private-candidate-build-reference.json", 1024 * 1024),
                            "independent_build_reference")
    expected_reference = {
        "schema_version": 1,
        "kind": "CapivaraPrivateCandidateIndependentBuildReference",
        "repository": REPOSITORY,
        "package_commit": package_commit,
        "approved_source_commit": source,
        "approved_source_tree": identity["approved_source_tree"],
        "version": version,
    }
    if any(reference.get(key) != value for key, value in expected_reference.items()):
        raise CandidateBlocked("independent_build_reference_identity_mismatch")
    expected_names = []
    for stem in (f"capivara-dsm-{version}", f"capivara-agent-linux-{version}"):
        expected_names.extend((f"{stem}.tar.gz", f"{stem}.manifest.json", f"{stem}.tar.gz.sha256"))
    records = reference.get("artifacts")
    if (type(records) is not list or len(records) != len(expected_names)
            or [row.get("name") for row in records if type(row) is dict] != expected_names):
        raise CandidateBlocked("independent_build_reference_inventory_mismatch")
    for record in records:
        name = record["name"]
        payload = _safe_file(dist / name, 4 * 1024 * 1024 * 1024)
        if (record.get("sha256") != _sha256(payload)
                or type(record.get("size")) is not int or record["size"] != len(payload)):
            raise CandidateBlocked("independent_build_reference_mismatch")
    _require_inventory(dist, _package_names(version, signed=False))
    result["independent_build_reference"] = "matched"
    return result


def _openssl(*args: str) -> bytes:
    try:
        result = subprocess.run(["openssl", *args], check=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateBlocked("official_signer_failed") from exc
    return result.stdout


def _write_exclusive(path: Path, payload: bytes, mode: int = 0o600) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise



def _verify_signed_outputs(identity: dict, dist: Path, public_path: Path,
                           public_key_sha256: str) -> dict:
    """Verify both persisted sidecars and their exact signed artifact identity."""
    public = _safe_file(public_path, 16384)
    if _sha256(public) != public_key_sha256:
        raise CandidateBlocked("signed_output_public_key_pin_mismatch")
    version = identity["version"]
    expected = {
        CONTROLLER_KIND: {
            "stem": f"capivara-dsm-{version}",
            "statement_suffix": ".provenance.json",
            "signature_suffix": ".provenance.sig",
        },
        AGENT_KIND: {
            "stem": f"capivara-agent-linux-{version}",
            "statement_suffix": ".private-candidate.json",
            "signature_suffix": ".private-candidate.sig",
        },
    }
    checked = []
    with tempfile.TemporaryDirectory(prefix="dsm-private-candidate-postsign-") as work:
        root = Path(work)
        pub = root / "publisher-public.pem"
        pub.write_bytes(public)
        pub.chmod(0o600)
        for kind, spec in expected.items():
            stem = spec["stem"]
            archive_name = stem + ".tar.gz"
            manifest_name = stem + ".manifest.json"
            checksum_name = archive_name + ".sha256"
            archive = _safe_file(dist / archive_name, 4 * 1024 * 1024 * 1024)
            manifest = _safe_file(dist / manifest_name, 1024 * 1024)
            checksum = _verify_checksum(dist, archive_name, archive)
            statement_bytes = _safe_file(
                dist / (stem + spec["statement_suffix"]), 8192)
            signature = _safe_file(
                dist / (stem + spec["signature_suffix"]), 8192)
            statement = _json_bytes(statement_bytes, "signed_candidate_statement")
            if kind == CONTROLLER_KIND:
                required = {
                    "kind": "CapivaraDSMReleaseProvenance",
                    "schema_version": 1,
                    "repository": REPOSITORY,
                    "git_commit": identity["package_commit"],
                    "version": version,
                    "archive": archive_name,
                    "archive_sha256": _sha256(archive),
                    "manifest_sha256": _sha256(manifest),
                }
                if set(statement) != set(required) or statement != required:
                    raise CandidateBlocked("controller_provenance_identity_mismatch")
            else:
                required = {
                    "kind": "CapivaraDSMPrivateCandidateProvenance",
                    "schema_version": 1,
                    "repository": REPOSITORY,
                    "candidate_version": version,
                    "approved_source_commit": identity["approved_source_commit"],
                    "package_commit": identity["package_commit"],
                    "artifact_kind": AGENT_KIND,
                    "archive": archive_name,
                    "archive_sha256": _sha256(archive),
                    "manifest": manifest_name,
                    "manifest_sha256": _sha256(manifest),
                    "checksum": checksum_name,
                    "checksum_sha256": _sha256(checksum),
                    "publisher_public_key_sha256": public_key_sha256,
                    "public_release": False,
                }
                if set(statement) != set(required) or statement != required:
                    raise CandidateBlocked("agent_candidate_attestation_identity_mismatch")
            canonical = (json.dumps(statement, sort_keys=True, separators=(",", ":")) + "\n").encode()
            if canonical != statement_bytes:
                raise CandidateBlocked("signed_candidate_statement_not_canonical")
            proof = root / (kind + ".json")
            sig = root / (kind + ".sig")
            proof.write_bytes(statement_bytes)
            sig.write_bytes(signature)
            proof.chmod(0o600)
            sig.chmod(0o600)
            _openssl("dgst", "-sha256", "-verify", str(pub),
                     "-signature", str(sig), str(proof))
            checked.append({"kind": kind, "archive_sha256": _sha256(archive),
                            "signature_verified": True})
    return {"status": "signed_outputs_verified", "artifacts": checked}


def sign_packages(identity: dict, dist: Path, private_key: Path,
                  public_key_sha256: str) -> dict:
    dist = Path(dist).resolve(strict=True)
    if type(public_key_sha256) is not str or not SHA64.fullmatch(public_key_sha256):
        raise CandidateBlocked("official_public_key_pin_invalid")
    key_stat = Path(private_key).lstat()
    if (not stat.S_ISREG(key_stat.st_mode) or key_stat.st_mode & 0o077
            or key_stat.st_size <= 0 or key_stat.st_size > 16384):
        raise CandidateBlocked("official_private_key_permissions_invalid")
    public = _openssl("pkey", "-in", str(private_key), "-pubout")
    if _sha256(public) != public_key_sha256:
        raise CandidateBlocked("official_private_key_pin_mismatch")
    with tempfile.TemporaryDirectory(prefix="dsm-private-candidate-verify-") as work:
        public_path = Path(work) / "publisher-public.pem"
        public_path.write_bytes(public)
        public_path.chmod(0o600)
        controller = f"capivara-dsm-{identity['version']}"
        agent = f"capivara-agent-linux-{identity['version']}"
        # The Controller consumes the established #928 ReleaseProvenance schema.
        # The Agent updater has no signature-sidecar verifier; its official package
        # contract remains the internal/external manifest and archive checksum.
        from release import sign_official_release
        controller_result = sign_official_release.sign_release(
            archive=dist / (controller + ".tar.gz"),
            manifest=dist / (controller + ".manifest.json"),
            commit=identity["package_commit"], private_key=Path(private_key),
            trusted_public_key_sha256=public_key_sha256, output_dir=dist)
        signed = []
        signed.append({"kind": CONTROLLER_KIND,
                       "archive": controller + ".tar.gz",
                       "archive_sha256": controller_result["archive_sha256"],
                       "manifest": controller + ".manifest.json",
                       "provenance": controller + ".provenance.json",
                       "signature": controller + ".provenance.sig",
                       "contract": "CapivaraDSMReleaseProvenance/v1"})
        for kind, archive, manifest, checksum in [
                (AGENT_KIND, agent + ".tar.gz", agent + ".manifest.json",
                 agent + ".tar.gz.sha256")]:
            archive_bytes = _safe_file(dist / archive, 4 * 1024 * 1024 * 1024)
            manifest_bytes = _safe_file(dist / manifest, 1024 * 1024)
            checksum_bytes = _verify_checksum(dist, archive, archive_bytes)
            statement = {
            "kind": "CapivaraDSMPrivateCandidateProvenance",
            "schema_version": 1,
            "repository": REPOSITORY,
            "candidate_version": identity["version"],
            "approved_source_commit": identity["approved_source_commit"],
            "package_commit": identity["package_commit"],
            "artifact_kind": kind,
            "archive": archive,
            "archive_sha256": _sha256(archive_bytes),
            "manifest": manifest,
            "manifest_sha256": _sha256(manifest_bytes),
            "checksum": checksum,
            "checksum_sha256": _sha256(checksum_bytes),
            "publisher_public_key_sha256": public_key_sha256,
            "public_release": False,
            }
            data = (json.dumps(statement, sort_keys=True, separators=(",", ":")) + "\n").encode()
            prefix = archive.removesuffix(".tar.gz")
            statement_path = dist / f"{prefix}.private-candidate.json"
            signature_path = dist / f"{prefix}.private-candidate.sig"
            if statement_path.exists() or statement_path.is_symlink() or signature_path.exists() or signature_path.is_symlink():
                raise CandidateBlocked("candidate_metadata_exists")
            temporary = dist / f".{prefix}.private-candidate.tmp"
            temporary_sig = dist / f".{prefix}.private-candidate-signature.tmp"
            if any(path.exists() or path.is_symlink() for path in (temporary, temporary_sig)):
                raise CandidateBlocked("candidate_signing_temp_exists")
            _write_exclusive(temporary, data)
            _openssl("dgst", "-sha256", "-sign", str(private_key), "-out", str(temporary_sig), str(temporary))
            _openssl("dgst", "-sha256", "-verify", str(public_path),
                     "-signature", str(temporary_sig), str(temporary))
            _write_exclusive(statement_path, data)
            _write_exclusive(signature_path, temporary_sig.read_bytes())
            temporary.unlink()
            temporary_sig.unlink()
            signed.append({"kind": kind, "archive": archive,
                           "archive_sha256": statement["archive_sha256"],
                           "manifest": manifest, "private_metadata": statement_path.name,
                           "signature": signature_path.name,
                           "contract": "CapivaraDSMPrivateCandidateMetadata/v1"})
        # Verify the bytes now on disk, including the Agent sidecar, before
        # any later bundling or delivery to an updater.
        _verify_signed_outputs(identity, dist, public_path, public_key_sha256)
        dirfd = os.open(dist, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
        return {"status": "private_candidate_artifacts_signed", "version": identity["version"],
                "package_commit": identity["package_commit"],
                "approved_source_commit": identity["approved_source_commit"],
                "artifacts": signed, "public_release": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    validate = sub.add_parser("validate-commit")
    validate.add_argument("--repo", type=Path, required=True)
    validate.add_argument("--allowlist", type=Path, required=True)
    validate.add_argument("--package-commit", required=True)
    reference = sub.add_parser("create-reference")
    reference.add_argument("--repo", type=Path, required=True)
    reference.add_argument("--allowlist", type=Path, required=True)
    reference.add_argument("--package-commit", required=True)
    reference.add_argument("--dist", type=Path, required=True)
    reference.add_argument("--output", type=Path, required=True)
    verify = sub.add_parser("verify-packages")
    verify.add_argument("--repo", type=Path, required=True)
    verify.add_argument("--allowlist", type=Path, required=True)
    verify.add_argument("--package-commit", required=True)
    verify.add_argument("--dist", type=Path, required=True)
    sign = sub.add_parser("sign")
    sign.add_argument("--repo", type=Path, required=True)
    sign.add_argument("--allowlist", type=Path, required=True)
    sign.add_argument("--package-commit", required=True)
    sign.add_argument("--dist", type=Path, required=True)
    sign.add_argument("--private-key", type=Path, required=True)
    sign.add_argument("--public-key-sha256", required=True)
    bundle = sub.add_parser("bundle")
    bundle.add_argument("--dist", type=Path, required=True)
    bundle.add_argument("--output", type=Path, required=True)
    bundle.add_argument("--version", required=True)
    bundle.add_argument("--signed", action="store_true")
    unbundle = sub.add_parser("unbundle")
    unbundle.add_argument("--bundle", type=Path, required=True)
    unbundle.add_argument("--dist", type=Path, required=True)
    unbundle.add_argument("--version", required=True)
    unbundle.add_argument("--signed", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "validate-commit":
            result = validate_candidate_commit(args.repo, args.allowlist, args.package_commit)
        elif args.command == "create-reference":
            result = create_build_reference(args.repo, args.allowlist, args.package_commit,
                                            args.dist, args.output)
        elif args.command == "verify-packages":
            result = verify_packages(args.repo, args.allowlist, args.package_commit, args.dist)
        elif args.command == "bundle":
            result = bundle_artifacts(args.dist, args.output, args.version, args.signed)
        elif args.command == "unbundle":
            result = unbundle_artifacts(args.bundle, args.dist, args.version, args.signed)
        else:
            packages = verify_packages(args.repo, args.allowlist, args.package_commit, args.dist)
            result = sign_packages(packages, args.dist, args.private_key, args.public_key_sha256)
        print(json.dumps(result, sort_keys=True))
    except (CandidateBlocked, OSError, ValueError) as exc:
        print(f"Private candidate blocked: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
