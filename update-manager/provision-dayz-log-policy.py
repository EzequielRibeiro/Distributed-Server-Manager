#!/usr/bin/env python3
"""Explicit provisioning from a signed Controller archive, never an installed runtime.

The operator must execute this program and its sibling provenance verifier from
a separately authenticated, root-owned release staging tree. No auto-install.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import tarfile
import tempfile

DEST = Path("/usr/local/libexec/capivara-dayz-log-policy")
FILES = ("dayz_log_policy_helper.py", "dayz_log_retention.py",
         "dayz_log_diagnostics.py", "dayz_log_policy_store.py",
         "game_uptime_privileged_flock.py", "game_uptime_maintenance_hold.py")
MAX_SOURCE = 512 * 1024
MAX_MEMBERS = 200000


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _trusted(path, owner, *, directory=False):
    path = Path(path)
    if not path.is_absolute():
        raise PermissionError("absolute trusted path required")
    for parent in reversed(path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
            raise PermissionError("untrusted provisioning ancestor")
    info = path.lstat()
    if info.st_uid != owner or info.st_mode & 0o022:
        raise PermissionError("untrusted provisioning path")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise PermissionError("expected trusted directory")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError("expected trusted regular file")


def _archive_sources(archive, version, archive_sha256):
    if not isinstance(version, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,79}", version):
        raise ValueError("invalid signed version")
    wanted = {"capivara-dsm-" + version + "/agents/linux/runtime/" + name: name for name in FILES}
    found = {}
    # No extractall, no caller-selected archive paths, no executable archive data.
    with tarfile.open(archive, "r:gz") as package:
        for index, member in enumerate(package):
            if index >= MAX_MEMBERS:
                raise ValueError("archive member limit exceeded")
            if member.name not in wanted:
                continue
            name = wanted[member.name]
            if name in found or not member.isfile() or member.size <= 0 or member.size > MAX_SOURCE:
                raise ValueError("unsafe or duplicate helper member")
            stream = package.extractfile(member)
            if stream is None:
                raise ValueError("helper member unreadable")
            with stream:
                data = stream.read(MAX_SOURCE + 1)
            if len(data) != member.size:
                raise ValueError("helper member size mismatch")
            compile(data, name, "exec")
            found[name] = data
    if set(found) != set(FILES):
        raise ValueError("signed archive lacks complete helper bundle")
    # Recheck exact archive after reading. Production ancestors and owner are
    # checked before verification; no untrusted process can replace the source.
    with open(archive, "rb") as stream:
        h = hashlib.file_digest(stream, "sha256").hexdigest()
    if h != archive_sha256:
        raise ValueError("archive changed after verification")
    return found


def _publish(parent, dirname, sources, *, owner):
    """Install once, or verify identical existing bytes. Never replace drift."""
    parent = Path(parent)
    if set(sources) != set(FILES):
        raise ValueError("incomplete bundle")
    if dirname != "capivara-dayz-log-policy":
        raise ValueError("invalid fixed bundle name")
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
        raise PermissionError("unsafe bundle parent")
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        target = parent / dirname
        if os.path.lexists(target):
            meta = target.lstat()
            if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != owner or stat.S_IMODE(meta.st_mode) != 0o700:
                raise PermissionError("unsafe existing bundle")
            if set(p.name for p in target.iterdir()) != set(FILES):
                raise ValueError("existing bundle differs; reviewed replacement required")
            for name, data in sources.items():
                path = target / name
                meta = path.lstat()
                if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != owner or meta.st_nlink != 1
                        or stat.S_IMODE(meta.st_mode) != 0o600 or meta.st_size != len(data)
                        or path.read_bytes() != data):
                    raise ValueError("existing bundle differs; reviewed replacement required")
            return "already_installed"
        with tempfile.TemporaryDirectory(prefix=".dayz-policy-", dir=parent) as tmp:
            stage = Path(tmp) / "bundle"
            stage.mkdir(mode=0o700)
            for name, data in sources.items():
                path = stage / name
                item_fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(item_fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            stage_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(stage_fd)
            finally:
                os.close(stage_fd)
            os.rename(stage, target)
            os.fsync(fd)
        return "installed"
    finally:
        os.close(fd)


def provision(archive, manifest, statement, signature, *, expected_commit, verify, destination, owner):
    evidence = verify(archive, manifest, statement, signature, expected_commit=expected_commit)
    if (evidence.get("artifact_signature_verified") is not True
            or evidence.get("git_commit") != expected_commit
            or evidence.get("scope") != ("root_anchored_release_artifact_only" if owner == 0 else "disposable_fixture_only")):
        raise ValueError("signed release evidence insufficient")
    proof = json.loads(Path(statement).read_bytes())
    if proof["git_commit"] != expected_commit or proof["archive_sha256"] != evidence["artifact_sha256"]:
        raise ValueError("release evidence mismatch")
    sources = _archive_sources(archive, proof["version"], evidence["artifact_sha256"])
    status = _publish(destination.parent, destination.name, sources, owner=owner)
    return {"status": status, "git_commit": expected_commit,
            "archive_sha256": evidence["artifact_sha256"], "files": {k: _sha(v) for k,v in sources.items()},
            "execution_authorized": False, "transport_enabled": False, "timer_enabled": False}


def main():
    import sys
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("archive", "manifest", "statement", "signature"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--expected-commit", required=True)
    args = parser.parse_args()
    if os.geteuid() != 0 or not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        raise PermissionError("root and python -I -S -B required")
    own = Path(__file__).absolute()
    verifier = own.with_name("game-uptime-release-provenance.py")
    for path in (own, verifier, args.archive, args.manifest, args.statement, args.signature):
        _trusted(path, 0)
    _trusted(DEST.parent, 0, directory=True)
    # The provenance implementation invokes openssl by name; use only system paths.
    os.environ["PATH"] = "/usr/bin:/bin"
    os.environ.pop("OPENSSL_CONF", None)
    os.environ.pop("OPENSSL_MODULES", None)
    os.environ.pop("OPENSSL_ENGINES", None)
    verify = runpy.run_path(str(verifier))["verify_signed_release"]
    print(json.dumps(provision(args.archive,args.manifest,args.statement,args.signature,
                               expected_commit=args.expected_commit,verify=verify,destination=DEST,owner=0),
                     sort_keys=True))


if __name__ == "__main__":
    main()
