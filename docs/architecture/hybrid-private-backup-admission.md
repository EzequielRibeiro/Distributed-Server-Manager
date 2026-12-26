# Hybrid private backup and telemetry admission

The protected instance root stays 0710. Backup payload follows the existing
Hybrid files_root/restore boundary; quota measures the complete private tree
and tracks archives separately. Storage telemetry uses a bounded, typed
storage_usage request with exact Agent and instance receipt binding. Neither
operation requires a game restart.

The new helper unit is optional and must fail closed until an independently
authenticated root-owned snapshot is admitted at
/usr/local/libexec/capivara-dsm-hybrid-private. The conventional installer
does not copy executable code from the mutable installed product. The new
snapshot provisioner uses the existing root-owned signed review verifier
and its reviewed-release payload, checks the complete source custody, and
refuses live provisioning while Controller/Worker/helper operations remain
active. It does not grant authorization for release publication or no-drain.
It refuses replacing a prior snapshot; retire it explicitly in the
authorized conventional maintenance window. The installer matches the
admitted release identity and renders the admitted unit template; the unit
checks admission again before executing. Rollback removes the new selector,
unit and dedicated Polkit rule before reconciling the restored package.
The historical no-drain inventory remains unchanged and rejects the new
helper rather than treating it as covered.

## Remaining release gates
- Actual signed candidate, root-owned reviewed payload, and a real isolated
  systemd rehearsal of provisioning, helper create/storage_usage, protected-v1,
  distinct identities, access failures, rollback/revocation and restore.
- Confirm all imported dependencies resolve inside the admitted snapshot.
- Review historical migration retention and physical vs contractual usage.
  Do not delete the current checkpoint or recovery tree, change the quota,
  or bypass the current quota gate. Minecraft005 currently exceeds it.
- Existing legacy Hybrid privileged helpers are outside this narrow new
  helper's custody change; do not claim the entire Hybrid is root-hardened.

## Migration history retention

The read-only retention preview requires a terminal outer operation, no active
migration/swap evidence, and a verified current archive checkpoint with its
rollback directory present. Preserve the current checkpoint and rollback in
place, together with recovered or ambiguous histories. Older committed
histories are review candidates only if the recorded independent backup
still exists as a regular, matching-size file. A recorded historical digest
or a size match is not proof of present restorability: verify SHA-256,
manifest identity, and an isolated restore before authorizing any cleanup.
Retain archived journals for finalization reconciliation; if exact rollback
payload must be preserved off-instance, verify a separate immutable copy
before any removal in a separately authorized maintenance window. No age-only
automatic purge and no quota exemption. Keep physical bytes visible and
charge the complete private tree under the existing contract. Retention
preview itself never changes files, schedules, or storage limits.
