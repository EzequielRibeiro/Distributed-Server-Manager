from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from release import private_candidate_signing as signing


def packaging_paths(version: str) -> list[str]:
    return [
        "version", "release/readiness-v2.json",
        f"release/RELEASE_NOTES_{version}.md",
        "release/private-candidate-source-map.json",
    ]


def run(*args, cwd: Path) -> str:
    return subprocess.run(args, cwd=cwd, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True).stdout.strip()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_repo(root: Path, version: str = "2.0.133-rc.15") -> tuple[str, str, Path]:
    run("git", "init", "-q", cwd=root)
    run("git", "config", "user.name", "DSM candidate fixture", cwd=root)
    run("git", "config", "user.email", "fixture@example.invalid", cwd=root)
    (root / "release").mkdir()
    (root / "version").write_text("2.0.133-rc.14\n", encoding="ascii")
    (root / "release/readiness-v2.json").write_text(json.dumps({
        "release_version": "2.0.133-rc.14", "tag_name": "v2.0.133-rc.14",
        "status": "candidate", "publish_release": False,
        "release_authorized": False,
    }) + "\n", encoding="utf-8")
    (root / "release/build_release.sh").write_text("trusted source\n", encoding="utf-8")
    run("git", "add", ".", cwd=root)
    run("git", "commit", "-qm", "approved source", cwd=root)
    source = run("git", "rev-parse", "HEAD", cwd=root)
    source_tree = run("git", "rev-parse", "HEAD^{tree}", cwd=root)
    (root / "version").write_text(version + "\n", encoding="ascii")
    readiness = {
        "release_version": version, "tag_name": f"v{version}",
        "status": "candidate", "publish_release": False,
        "release_authorized": False,
    }
    (root / "release/readiness-v2.json").write_text(json.dumps(readiness) + "\n", encoding="utf-8")
    (root / f"release/RELEASE_NOTES_{version}.md").write_text(
        "Private homologation candidate\n", encoding="utf-8")
    source_map = {
        "schema_version": 1, "kind": "CapivaraPrivateCandidateSourceMap",
        "candidate_version": version, "approved_source_commit": source,
        "approved_source_tree": source_tree, "packaging_only_paths": packaging_paths(version),
        "publish_release": False, "release_authorized": False,
    }
    (root / "release/private-candidate-source-map.json").write_text(
        json.dumps(source_map) + "\n", encoding="utf-8")
    run("git", "add", ".", cwd=root)
    run("git", "commit", "-qm", "private packaging revision", cwd=root)
    package = run("git", "rev-parse", "HEAD", cwd=root)
    allowlist = root / "private-candidate-allowlist.json"
    allowlist.write_text(json.dumps({
        "schema_version": 1, "kind": "CapivaraPrivateCandidateAllowlist",
        "candidates": [{"version": version, "package_commit": package,
                        "approved_source_commit": source, "approved_source_tree": source_tree,
                        "packaging_only_paths": packaging_paths(version)}],
    }), encoding="utf-8")
    return source, package, allowlist


def write_checksum(dist: Path, name: str, payload: bytes) -> None:
    path = dist / f"{name}.sha256"
    path.write_text(f"{sha(payload)}  {name}\n", encoding="ascii")
    path.chmod(0o644)


def add_bytes(tar: tarfile.TarFile, name: str, payload: bytes) -> None:
    import io
    info = tarfile.TarInfo(name)
    info.size = len(payload)
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(payload))


class PrivateCandidateSigningTests(unittest.TestCase):
    def test_validates_revision_packages_and_signs_both_artifacts(self):
        for version in ("2.0.133-rc.15", "2.0.133-rc.16"):
            with self.subTest(version=version):
                self._validate_sign_and_bundle(version)

    def _validate_sign_and_bundle(self, version):
        with tempfile.TemporaryDirectory(prefix="dsm-private-candidate-test-") as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            source, package, allowlist = make_repo(root, version)
            identity = signing.validate_candidate_commit(root, allowlist, package)
            self.assertEqual(identity["approved_source_commit"], source)
            self.assertEqual(identity["version"], version)

            dist = Path(tmp) / "dist"
            dist.mkdir(mode=0o700)
            source_map = (root / "release/private-candidate-source-map.json").read_bytes()
            controller_name = f"capivara-dsm-{version}.tar.gz"
            controller_manifest = {
                "schema_version": 1, "kind": "CapivaraReleaseManifest", "name": "capivara-dsm",
                "version": version, "git_commit": package, "archive": controller_name,
                "file_count": 2,
            }
            controller_manifest_bytes = (json.dumps(controller_manifest) + "\n").encode()
            with tarfile.open(dist / controller_name, "w:gz") as tar:
                add_bytes(tar, f"capivara-dsm-{version}/release-manifest.json", controller_manifest_bytes)
                add_bytes(tar, f"capivara-dsm-{version}/release/private-candidate-source-map.json", source_map)
            (dist / controller_name).chmod(0o644)
            controller_manifest_path = dist / f"capivara-dsm-{version}.manifest.json"
            controller_manifest_path.write_bytes(controller_manifest_bytes)
            controller_manifest_path.chmod(0o644)
            controller_bytes = (dist / controller_name).read_bytes()
            write_checksum(dist, controller_name, controller_bytes)

            agent_name = f"capivara-agent-linux-{version}.tar.gz"
            agent_payload = b"agent fixture\n"
            version_payload = (version + "\n").encode()
            files = {
                "VERSION": {"sha256": sha(version_payload), "size": len(version_payload)},
                "agent/runtime/agent.py": {"sha256": sha(agent_payload), "size": len(agent_payload)},
            }
            required = list(files)
            agent_manifest = {"schema_version": 1, "kind": "CapivaraAgentPackage",
                "platform": "linux", "version": version, "git_commit": package,
                "channel": "beta", "required_files": required, "files": files}
            agent_manifest_bytes = (json.dumps(agent_manifest) + "\n").encode()
            with tarfile.open(dist / agent_name, "w:gz") as tar:
                add_bytes(tar, f"capivara-agent-linux-{version}/VERSION", version_payload)
                add_bytes(tar, f"capivara-agent-linux-{version}/agent/runtime/agent.py", agent_payload)
                add_bytes(tar, f"capivara-agent-linux-{version}/manifest.json", agent_manifest_bytes)
            (dist / agent_name).chmod(0o644)
            agent_manifest_path = dist / f"capivara-agent-linux-{version}.manifest.json"
            agent_manifest_path.write_bytes(agent_manifest_bytes)
            agent_manifest_path.chmod(0o644)
            agent_bytes = (dist / agent_name).read_bytes()
            write_checksum(dist, agent_name, agent_bytes)

            signing.create_build_reference(
                root, allowlist, package, dist,
                dist / "private-candidate-build-reference.json")

            unsigned_bundle = Path(tmp) / "unsigned.tar.gz"
            signing.bundle_artifacts(dist, unsigned_bundle, version)
            unpacked = Path(tmp) / "unpacked"
            unpacked.mkdir(mode=0o700)
            signing.unbundle_artifacts(unsigned_bundle, unpacked, version)
            verified = signing.verify_packages(root, allowlist, package, unpacked)
            self.assertEqual([x["kind"] for x in verified["artifacts"]], ["controller", "agent-linux"])

            key = Path(tmp) / "publisher.pem"
            subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt",
                            "rsa_keygen_bits:2048", "-out", str(key)], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            key.chmod(0o600)
            public = subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout"],
                                    check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
            public_path = Path(tmp) / "publisher-public.pem"
            public_path.write_bytes(public)
            public_path.chmod(0o600)
            trusted_checkout = Path(__file__).resolve().parents[1]
            release_workflow = (trusted_checkout / ".github/workflows/release.yml").read_text(encoding="utf-8")
            self.assertIn(
                "python3 -m release.private_candidate_signing sign \\",
                release_workflow,
            )
            signer_job = release_workflow.split("  private_candidate_sign:\n", 1)[1]
            self.assertNotRegex(signer_job, r"--version\s+[\"']?2\.0\.133-rc\.")
            validation = signer_job.split(
                "- name: Fetch and independently validate the allowlisted candidate", 1
            )[1].split("\n      - name:", 1)[0]
            self.assertIn("id: identity", validation)
            self.assertIn('printf \'version=%s\\n\' "${VERSION}" >>"${GITHUB_OUTPUT}"', validation)
            self.assertLess(validation.index("validate-commit"), validation.index("VERSION=$(git"))
            for step_name in (
                "Decrypt recipient-bound build artifact after environment approval",
                "Store signed private candidate artifacts",
            ):
                step = signer_job.split("- name: " + step_name, 1)[1].split(
                    "\n      - name:", 1
                )[0]
                self.assertIn("VERSION: ${{ steps.identity.outputs.version }}", step)
                self.assertIn('--version "${VERSION}"', step)
            process = subprocess.run(
                [
                    "python3", "-m", "release.private_candidate_signing", "sign",
                    "--repo", str(root),
                    "--allowlist", str(allowlist),
                    "--package-commit", package,
                    "--dist", str(unpacked),
                    "--private-key", str(key),
                    "--public-key-sha256", sha(public),
                ],
                cwd=trusted_checkout,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            result = json.loads(process.stdout)
            self.assertEqual(result["status"], "private_candidate_artifacts_signed")
            self.assertEqual(
                signing._verify_signed_outputs(
                    verified, unpacked, public_path, sha(public))["status"],
                "signed_outputs_verified")
            agent_signature = unpacked / f"capivara-agent-linux-{version}.private-candidate.sig"
            original_agent_signature = agent_signature.read_bytes()
            agent_signature.write_bytes(original_agent_signature[:-1] + bytes([original_agent_signature[-1] ^ 1]))
            with self.assertRaisesRegex(signing.CandidateBlocked, "official_signer_failed"):
                signing._verify_signed_outputs(verified, unpacked, public_path, sha(public))
            agent_signature.write_bytes(original_agent_signature)
            for artifact in verified["artifacts"]:
                prefix = artifact["archive"].removesuffix(".tar.gz")
                suffix = "provenance" if artifact["kind"] == "controller" else "private-candidate"
                statement = unpacked / f"{prefix}.{suffix}.json"
                signature = unpacked / f"{prefix}.{suffix}.sig"
                public_path = Path(tmp) / "publisher-public.pem"
                public_path.write_bytes(public)
                subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(public_path),
                                "-signature", str(signature), str(statement)], check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            # Exercise the same installed Controller verifier and pinned-key
            # interface. The Controller sidecar must use its established schema.
            verifier_path = Path(__file__).resolve().parents[1] / "update-manager/game-uptime-release-provenance.py"
            spec = importlib.util.spec_from_file_location("dsm_release_provenance_test", verifier_path)
            verifier = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(verifier)
            public_path = Path(tmp) / "publisher-public.pem"
            public_path.write_bytes(public)
            verified_official = verifier.verify_signed_release(
                unpacked / controller_name,
                unpacked / f"capivara-dsm-{version}.manifest.json",
                unpacked / f"capivara-dsm-{version}.provenance.json",
                unpacked / f"capivara-dsm-{version}.provenance.sig",
                expected_commit=package, trusted_public_key=public_path,
                disposable_fixture=True)
            self.assertTrue(verified_official["artifact_signature_verified"])

            # The installed Agent updater consumes the unchanged official
            # manifest/checksum package contract; it does not consume signatures.
            agent_root = Path(tmp) / f"capivara-agent-linux-{version}"
            agent_root.mkdir()
            with tarfile.open(unpacked / agent_name, "r:gz") as archive:
                archive.extractall(Path(tmp))
            updater_path = Path(__file__).resolve().parents[1] / "agents/linux/updater/updater.py"
            updater_spec = importlib.util.spec_from_file_location("dsm_agent_updater_test", updater_path)
            updater = importlib.util.module_from_spec(updater_spec)
            updater_spec.loader.exec_module(updater)
            accepted_agent = updater._verify_package(
                Path(tmp) / f"capivara-agent-linux-{version}", version,
                "local/manual", json.loads((unpacked / f"capivara-agent-linux-{version}.manifest.json").read_text()))
            self.assertEqual(accepted_agent["git_commit"], package)

            signed_bundle = Path(tmp) / "signed.tar.gz"
            signing.bundle_artifacts(unpacked, signed_bundle, version, signed=True)
            signed_extract = Path(tmp) / "signed-extract"
            signed_extract.mkdir(mode=0o700)
            signing.unbundle_artifacts(signed_bundle, signed_extract, version, signed=True)
            self.assertTrue((signed_extract / f"capivara-dsm-{version}.provenance.sig").is_file())
            self.assertTrue((signed_extract / f"capivara-agent-linux-{version}.private-candidate.sig").is_file())

    def test_recalculated_self_hashes_do_not_override_independent_build_reference(self):
        with tempfile.TemporaryDirectory(prefix="dsm-private-candidate-source-bind-") as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _, package, allowlist = make_repo(root)
            dist = Path(tmp) / "dist"
            dist.mkdir(mode=0o700)
            version = "2.0.133-rc.15"
            source_map = (root / "release/private-candidate-source-map.json").read_bytes()
            controller_name = f"capivara-dsm-{version}.tar.gz"
            controller_manifest = {"schema_version": 1, "kind": "CapivaraReleaseManifest",
                "name": "capivara-dsm", "version": version, "git_commit": package,
                "archive": controller_name, "file_count": 2}
            controller_manifest_bytes = (json.dumps(controller_manifest) + "\n").encode()
            with tarfile.open(dist / controller_name, "w:gz") as tar:
                add_bytes(tar, f"capivara-dsm-{version}/release-manifest.json", controller_manifest_bytes)
                add_bytes(tar, f"capivara-dsm-{version}/release/private-candidate-source-map.json", source_map)
            (dist / f"capivara-dsm-{version}.manifest.json").write_bytes(controller_manifest_bytes)
            write_checksum(dist, controller_name, (dist / controller_name).read_bytes())

            agent_name = f"capivara-agent-linux-{version}.tar.gz"
            version_payload = (version + "\n").encode()
            agent_payload = b"approved agent fixture\n"
            def write_agent(payload: bytes) -> None:
                files = {"VERSION": {"sha256": sha(version_payload), "size": len(version_payload)},
                         "agent/runtime/agent.py": {"sha256": sha(payload), "size": len(payload)}}
                manifest = {"schema_version": 1, "kind": "CapivaraAgentPackage", "platform": "linux",
                    "version": version, "git_commit": package, "channel": "beta",
                    "required_files": list(files), "files": files}
                manifest_bytes = (json.dumps(manifest) + "\n").encode()
                with tarfile.open(dist / agent_name, "w:gz") as tar:
                    add_bytes(tar, f"capivara-agent-linux-{version}/VERSION", version_payload)
                    add_bytes(tar, f"capivara-agent-linux-{version}/agent/runtime/agent.py", payload)
                    add_bytes(tar, f"capivara-agent-linux-{version}/manifest.json", manifest_bytes)
                (dist / f"capivara-agent-linux-{version}.manifest.json").write_bytes(manifest_bytes)
                write_checksum(dist, agent_name, (dist / agent_name).read_bytes())
            write_agent(agent_payload)
            reference_dist = Path(tmp) / "reference"
            reference_dist.mkdir()
            for name in (controller_name, f"capivara-dsm-{version}.manifest.json",
                         f"{controller_name}.sha256", agent_name,
                         f"capivara-agent-linux-{version}.manifest.json", f"{agent_name}.sha256"):
                (reference_dist / name).write_bytes((dist / name).read_bytes())
            signing.create_build_reference(root, allowlist, package, reference_dist,
                dist / "private-candidate-build-reference.json")

            # Change executable bytes and recompute the internal manifest, external
            # manifest, and archive checksum. Only the clean-build reference reveals it.
            write_agent(b"tampered but self-consistent agent fixture\n")
            with self.assertRaisesRegex(signing.CandidateBlocked, "independent_build_reference_mismatch"):
                signing.verify_packages(root, allowlist, package, dist)

    def test_bundle_unpack_rejects_links_and_unexpected_members(self):
        with tempfile.TemporaryDirectory(prefix="dsm-private-candidate-bundle-") as tmp:
            root = Path(tmp)
            bundle = root / "unsafe.tar.gz"
            names = sorted(signing._package_names("2.0.133-rc.15", signed=False))
            with tarfile.open(bundle, "w:gz") as tar:
                for index, name in enumerate(names):
                    info = tarfile.TarInfo(name)
                    if index == 0:
                        info.type = tarfile.SYMTYPE
                        info.linkname = "../../outside"
                        tar.addfile(info)
                    else:
                        add_bytes(tar, name, b"fixture")
            bundle.chmod(0o644)
            extracted = root / "extracted"
            extracted.mkdir(mode=0o700)
            with self.assertRaisesRegex(signing.CandidateBlocked, "artifact_bundle_inventory_invalid"):
                signing.unbundle_artifacts(bundle, extracted, "2.0.133-rc.15")
            self.assertEqual(list(extracted.iterdir()), [])

    def test_unallowlisted_source_change_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="dsm-private-candidate-scope-") as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            source, package, allowlist = make_repo(root)
            run("git", "checkout", "--detach", source, cwd=root)
            (root / "agents").mkdir()
            (root / "agents/unauthorized.py").write_text("must not be signed\n", encoding="utf-8")
            run("git", "add", ".", cwd=root)
            run("git", "commit", "-qm", "unauthorized source change", cwd=root)
            malicious = run("git", "rev-parse", "HEAD", cwd=root)
            data = json.loads(allowlist.read_text())
            data["candidates"][0]["package_commit"] = malicious
            allowlist.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(signing.CandidateBlocked, "candidate_contains_non_packaging_changes"):
                signing.validate_candidate_commit(root, allowlist, malicious)

    def test_checksum_tampering_blocks_before_signing(self):
        with tempfile.TemporaryDirectory(prefix="dsm-private-candidate-hash-") as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _, package, allowlist = make_repo(root)
            dist = Path(tmp) / "dist"
            dist.mkdir(mode=0o700)
            name = "capivara-dsm-2.0.133-rc.15.tar.gz"
            payload = b"archive bytes"
            (dist / name).write_bytes(payload)
            (dist / name).chmod(0o644)
            checksum_path = dist / f"{name}.sha256"
            checksum_path.write_text(f"{'0'*64}  {name}\n", encoding="ascii")
            checksum_path.chmod(0o644)
            with self.assertRaisesRegex(signing.CandidateBlocked, "archive_checksum_mismatch"):
                signing._verify_checksum(dist, name, payload)


if __name__ == "__main__":
    unittest.main()
