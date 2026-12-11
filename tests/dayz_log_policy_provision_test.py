"""Actual signed-release fixture, no production key, installer or lock."""
from pathlib import Path
import hashlib
import io
import json
import os
import runpy
import subprocess
import tarfile
import pytest

ROOT = Path(__file__).resolve().parents[1]
P = runpy.run_path(str(ROOT / "update-manager/provision-dayz-log-policy.py"))
V = runpy.run_path(str(ROOT / "update-manager/game-uptime-release-provenance.py"))
COMMIT = "a" * 40
VERSION = "2.0.133-test"


@pytest.fixture
def signed(tmp_path):
    archive = tmp_path / "fixture.tar.gz"
    manifest = tmp_path / "release-manifest.json"
    statement = tmp_path / "statement.json"
    sig = tmp_path / "signature.bin"
    private = tmp_path / "private.pem"
    public = tmp_path / "public.pem"
    parent = tmp_path / "libexec"
    parent.mkdir(mode=0o700)
    target = parent / "capivara-dayz-log-policy"
    release = {"kind":"CapivaraReleaseManifest","git_commit":COMMIT,"version":VERSION,"archive":archive.name}
    manifest.write_text(json.dumps(release))
    prefix = "capivara-dsm-" + VERSION + "/"
    sources = {name: ("# fixture " + name + "\n").encode() for name in P["FILES"]}
    with tarfile.open(archive, "w:gz") as package:
        for name,data in [(prefix+"release-manifest.json",manifest.read_bytes()),*
                          [(prefix+"agents/linux/runtime/"+n,d) for n,d in sources.items()]]:
            item=tarfile.TarInfo(name)
            item.size=len(data)
            package.addfile(item,io.BytesIO(data))
    proof={"kind":"CapivaraDSMReleaseProvenance","schema_version":1,
           "repository":"EzequielRibeiro/Distributed-Server-Manager","git_commit":COMMIT,
           "version":VERSION,"archive":archive.name,
           "archive_sha256":hashlib.sha256(archive.read_bytes()).hexdigest(),
           "manifest_sha256":hashlib.sha256(manifest.read_bytes()).hexdigest()}
    statement.write_text(json.dumps(proof,sort_keys=True,separators=(",",":"))+"\n")
    subprocess.run(["openssl","ecparam","-name","prime256v1","-genkey","-noout","-out",str(private)],check=True,capture_output=True)
    subprocess.run(["openssl","pkey","-in",str(private),"-pubout","-out",str(public)],check=True,capture_output=True)
    subprocess.run(["openssl","dgst","-sha256","-sign",str(private),"-out",str(sig),str(statement)],check=True,capture_output=True)

    def verify(*args,**kwargs):
        return V["verify_signed_release"](*args,**kwargs,trusted_public_key=public,disposable_fixture=True)

    def install(commit=COMMIT):
        return P["provision"](archive,manifest,statement,sig,expected_commit=commit,verify=verify,
                              destination=target,owner=os.geteuid())
    return install,target,sources,archive,sig


def test_verified_atomic_install_and_replay(signed):
    install,target,sources,_,_=signed
    first=install()
    assert first["status"]=="installed" and first["execution_authorized"] is False
    assert target.stat().st_mode & 0o777 == 0o700
    before={p.name:(p.stat().st_ino,p.stat().st_mode,p.read_bytes()) for p in target.iterdir()}
    assert set(before)==set(sources)
    assert all(mode & 0o777==0o600 and data==sources[name] for name,(_,mode,data) in before.items())
    assert install()["status"]=="already_installed"
    assert before=={p.name:(p.stat().st_ino,p.stat().st_mode,p.read_bytes()) for p in target.iterdir()}


@pytest.mark.parametrize("damage",["signature","archive","commit"])
def test_signature_or_identity_failure_is_nonmutating(signed,damage):
    install,target,_,archive,sig=signed
    if damage=="signature":sig.write_bytes(b"invalid")
    if damage=="archive":
        with archive.open("ab") as stream:stream.write(b"tampered")
    with pytest.raises(V["ReleaseProvenanceBlocked"]):
        install("b"*40 if damage=="commit" else COMMIT)
    assert not target.exists()


def test_existing_drift_not_replaced(signed):
    install,target,sources,_,_=signed
    install()
    path=target/next(iter(sources))
    path.write_bytes(b"changed")
    inode=path.stat().st_ino
    with pytest.raises(ValueError,match="reviewed replacement"):
        install()
    assert path.read_bytes()==b"changed" and path.stat().st_ino==inode


def test_symlink_destination_rejected(signed,tmp_path):
    install,target,_,_,_=signed
    outside=tmp_path/"outside"
    outside.mkdir()
    target.symlink_to(outside)
    with pytest.raises(PermissionError):
        install()
    assert target.is_symlink() and not list(outside.iterdir())
