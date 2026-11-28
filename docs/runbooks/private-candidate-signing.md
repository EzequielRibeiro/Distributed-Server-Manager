# Private candidate packaging and signing

The `Release` workflow has a manual `private-candidate` mode. It builds only an
exact package commit listed in `release/private-candidate-allowlist.json` on
`main`; the allowlisted commit must be a direct child of its reviewed source
commit and may change only the four packaging metadata paths recorded there.
The source revision for rc.15 is
`8ab50248ef01c91b15d35f22addd48da746decb2`; the package-only revision is
`19f951ec4af5eae981c7a47f0c16d4adbe84d857`.

## One-time GitHub environment setup

Before dispatching, a repository administrator must configure the environment
`dsm-private-release-signing` in repository Settings:

- Require at least one designated reviewer before the signing job starts.
- Restrict deployments to the `main` branch.
- Add the official signing key as the environment secret
  `CAPIVARA_DSM_PRIVATE_CANDIDATE_SIGNING_PRIVATE_KEY_PEM`.
- Add the independently pinned public PEM fingerprint as the environment
  variable `CAPIVARA_DSM_PRIVATE_CANDIDATE_PUBLIC_KEY_SHA256`.
- Add the age recipient identity as the environment secret
  `CAPIVARA_DSM_PRIVATE_CANDIDATE_ARTIFACT_AGE_IDENTITY`. Keep a copy of that
  same identity with the operator who will decrypt the homologation package.
- Add the matching public age recipient as the repository variable
  `CAPIVARA_DSM_PRIVATE_CANDIDATE_ARTIFACT_AGE_RECIPIENT`. This public value
  lets the unprivileged build job encrypt its output without exposing a
  decryption identity.

These names are intentionally distinct from the existing repository-level
publisher secret. If the protected environment is not configured, signing
fails closed because the required environment secrets or fingerprint are
absent. Never put signing credentials in a PR workflow, candidate branch, build
job, or artifact.

The repository is public, so GitHub Actions artifacts themselves can be
downloaded by public readers. Both the unsigned handoff between jobs and the
signed homologation bundle are encrypted to the configured age recipient
before upload. Only the holder of the matching age identity can read their
contents; the public artifact contains ciphertext and a checksum only.
The recipient identity must be generated and transferred to its holders
securely outside this workflow; the workflow does not create or publish
decryption keys.

## Manual private run

After the infrastructure PR is reviewed and merged, open **Actions → Release →
Run workflow** on the `main` branch. Select `private-candidate` and enter the
exact package commit `19f951ec4af5eae981c7a47f0c16d4adbe84d857`.

The workflow builds the reference and primary Controller/Agent packages in
separate GitHub-hosted jobs, which receive separate ephemeral runners. Each job
has read-only repository access and no signing credentials. The reference job
publishes the SHA-256 of its reference JSON as a job output from a fresh trusted
step and uploads that JSON as a short-lived artifact. The primary build job
checks the downloaded reference against that output before comparing all six
package, manifest, and checksum hashes. The protected signer independently
checks the same job output before and after decrypting the primary handoff.
Thus a compromise of the primary build runner cannot rewrite the reference
used by the signer. Both builds use the exact allowlisted commit, whose parent
and source tree are pinned in the main allowlist.

The Controller provenance sidecar uses the existing
`CapivaraDSMReleaseProvenance/v1` contract and is exercised against the
installed #928 verifier with the configured public-key fingerprint. The Agent
updater has no provenance-signature verifier: its official contract is the
internal/external package manifest plus archive checksum. After signing, the
protected job reopens both persisted sidecars, validates the exact candidate
identity and artifact digests, and cryptographically verifies the Agent
signature against the pinned public-key fingerprint before creating or
delivering the signed bundle. The Agent's private-candidate attestation stays
in distinct `.private-candidate.json/.sig` files. The updater continues to
validate its established package contract; this route does not claim that it
consumes the supplemental signature sidecar.

The primary build job encrypts the unsigned bundle to the operator's public age
recipient before the Actions handoff. A separate runner in the protected
environment decrypts the handoff, repeats the source, reference, manifest and
checksum checks, then creates the official Controller provenance and the
separately named supplemental Agent candidate metadata with the pinned
official key. It
encrypts the signed bundle to the same recipient. The encrypted output is
available as the Actions artifact
`capivara-private-homologation-19f951ec4af5eae981c7a47f0c16d4adbe84d857` for
seven days. Download the `.tar.gz.age` and `.sha256` files, verify the checksum,
then decrypt with the matching age identity. The bundle contains the two
packages, manifests, checksums, the signed Controller provenance sidecar, and
separately named Agent candidate metadata.

This workflow does not create tags, GitHub Releases, deployment changes, or
modify `release_authorized`. The private artifact is for homologation only.
