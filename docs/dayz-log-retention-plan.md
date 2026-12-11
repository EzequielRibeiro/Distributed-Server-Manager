# Issue #1192 — log lifecycle, increment 1

This increment provides a read-only Linux DayZ planner, not a production cleanup
service. It does not change startup options or implement a scheduler.

Suggested retention defaults for verified closed files: LOG 7 days / 100,
RPT 7 days / 50, ADM 30 days / no count ceiling, MDMP 3 days / 5.
ADM stays protected unless an explicit administrative policy permits planning.
Investigation holds and uncertain closure always take precedence.
Count applies only to verified closed and otherwise eligible files.
No arbitrary recursive extension-based cleanup is allowed.

The initial allowlist is restricted to timestamped DayZServer filenames in
the direct profiles directory; additional observed log families must be
confirmed before adding them. Directory symlinks, nonregular files and
multiply linked files are excluded. A bounded scan fails rather than
returning a partial plan. The planner is not wired into customer APIs or
privileged maintenance.

Remaining: inspect actual file families and generation flags on the VPS;
establish reliable trusted closure evidence for each platform and adapter;
integrate approved policy and holds, scheduled dry-run, audit, bounded
retention execution with race-safe revalidation, tests and homologation.
Do not change native logging flags without evidence and authorization.

## Increment 2 — read-only generation diagnostics

The Linux diagnostics group direct profiles log files by normalized filename,
extension, bytes and UTC modification day, including unrecognized families.
Unknown files remain outside the retention allowlist. Only recognized log flag
names are returned, not the complete startup command or file contents.
Modification dates cannot be treated as creation or restart evidence.
The separate retention preview reports protection reasons and never accepts
closure claims or permits execution. Neither component is yet wired to a live
Agent or scheduler. The live audit is blocked by remote host availability.

## Increment 3 — administrative Linux Agent CLI

After installation of a future authorized release, as root run:

    cap agent instance log-diagnostics INSTANCE_ID --json

The command requires root, checks local Agent ownership and the private DayZ
files root, and uses the configured instance arguments (not the live process
command line). It exposes no customer HTTP action, accepts no arbitrary path,
does not grant closure evidence and cannot delete files.

Read-only VPS observation (2026-12-09 BRT): 4473 direct log files, about
255 MiB. Families: RPT 1501, timestamped script LOG 1321, ADM 573,
timestamped error LOG 470, timestamped crash LOG 408, MDMP 199,
untimestamped error.log 1. The latter LOG families are diagnostic only and
remain outside the current retention allowlist pending lifecycle validation.
Journal records show 74 service starts on Dec 3 and 36 on Dec 4 (UTC);
20 main-process exits and failure records on Dec 4. The active process
had -adminlog, no -dologs or -netlog observed, and open ADM, RPT,
script and error logs. Startup cycles are a demonstrated contributor,
not a complete root cause. Preserve admin logs; investigate recurrent
starts and errors before changing native switches. No live deployment,
configuration mutation or deletion was performed.


## Increment 4 — explicit administrative policy preview

For a future authorized installation, an administrator may propose retention
per owned Linux DayZ instance, without applying or persisting it:

    cap agent instance log-retention-preview INSTANCE_ID --rpt-days 14 --rpt-count 50 --json

Optional --log-days, --log-count, --rpt-days, --rpt-count, --adm-days,
--mdmp-days, --mdmp-count and repeated --hold FILENAME use the planner's
validated limits. ADM cannot receive a count ceiling or be enabled for
deletion through this command. Holds use exact filenames and protect
matching entries in this preview only. Unknown families remain excluded.

The JSON receipt contains the effective proposal, deterministic SHA-256 of
the proposal, protection counts and bytes, policy_persisted=false,
closure_proven=false and execution_authorized=false. No candidate is
authorized by this receipt. No files, permissions or persistent policy
are modified; it is not a scheduler or a cleanup executor. Persistent
administrative policy, reliable closure evidence, authenticated UI,
scheduled audit and race-safe authorized execution remain separate gates.


## Increment 5 — persistent administrative dry-run policy

Only after an authorized installation, repeat the complete reviewed proposal
to save it. The preview itself remains nonpersistent.

    cap agent instance log-retention-preview INSTANCE_ID --rpt-days 14 --json
    cap agent instance log-retention-save INSTANCE_ID --rpt-days 14 --confirm INSTANCE_ID --expected absent --proposal-sha256 REVIEWED_SHA256 --json
    cap agent instance log-retention-show INSTANCE_ID --json

On subsequent saves, use the previous stored proposal SHA-256 as --expected,
and repeat all desired settings and all existing holds. Omitting a setting
uses the default, not an implicit merge. Existing investigation holds cannot
be removed by this interface. Review the entire proposal before confirming.

The store is a separate root-owned 0700 directory under /etc with 0600 files
named by agent/instance identity. It uses no-follow opens, bounded reads,
revision checks, atomic replace and fsync. Unsafe existing modes are rejected,
not repaired. Only policy metadata is written; no instance files are edited.
Show evaluates the saved policy without accepting closure evidence. The mode
is always dry_run; execution_authorized is always false. This is a local CLI
increment, not yet a Controller UI, scheduler or cleanup executor.


## Increment 6 — bounded local audit entry point

After a future authorized install and explicit policy save:

    cap agent instance log-retention-audit INSTANCE_ID --json

This command records one latest dry-run receipt per instance, UTC day and
policy revision (replays return the same receipt). A changed revision on the
same day replaces the latest receipt; this is not an append-only history.
The receipt is root-owned 0600, atomically written in the existing protected
policy directory, carries the policy digest, its own SHA-256, protection
counts/bytes and execution_authorized=false. No policy means no scan or
receipt write. Unknown closure means zero candidates, not zero log usage.
Clock rollback across days and unsafe existing audit files fail closed.

The command is suitable for an explicitly authorized per-instance scheduler
outside the game service. Do not enable a timer until the installation's
standalone/Hybrid command and maintenance fencing have been verified; avoid
the backup window. No automatic timer installation, privileged web transport,
cleanup executor or production change is included.


## Increment 7 — optional standalone timer template

The repository includes opt-in standalone service/timer examples under
agents/linux/services. They are deliberately not added to automatic package
installation, updater unit mapping, polkit, or enablement. An administrator
must review the installed signed runtime, explicitly install the two units
and enable only an exact owned instance when operationally authorized.
The proposed 09:00 UTC (06:00 BRT) is not a confirmed backup-safe window;
check backup duration and maintenance windows first. Do not install these
examples on Hybrid without a separately reviewed signed-runtime mapping.

The local audit now acquires the existing nonblocking update-admission lock
without provisioning or repairing it and refuses active/uncertain maintenance
hold. Failure to obtain this existing lock fails closed. The timer does not
claim to serialize with backups; it runs at low CPU and IO priority with a
120-second timeout, and is not automatically replayed after a missed day.
Its writable systemd scope is the existing policy directory only. It does
not grant the Dashboard or Agent new polkit permissions.


## Increment 8 — Controller administrative proposal preparation

The Controller instance Files view offers a DayZ policy proposal form after
an authenticated global administrator Controller session is accepted by the
new endpoint. The endpoint deliberately has no generic-auth or Customer
fallback, validates instance identity, assigned Agent, game, all limits and
holds, and computes the exact Agent-compatible proposal digest. The defaults
are labelled as defaults, not the current saved host policy. The interface
shows a quoted standalone Linux preview command, not a save command.

This is not a remote policy editor, inventory, scheduling control or audit
reader. No policy is persisted by the endpoint; no filesystem access, Agent
command or deletion is authorized. Existing investigation holds must still
be checked locally before an administrator saves a policy. Controller and
Agent validation parity is tested. Remote privileged transport and Hybrid
mapping remain outstanding; never invoke an Agent/Controller-writable
runtime as root. No production installation or permission change.


## Increment 9 — unprivileged authenticated remote preview

The Controller global-admin form can submit the reviewed proposal to the
existing authenticated DayZ operations transport. The new typed action is
excluded from Customer operation lists and cancellation, gives ordinary
DayZ operations priority and rejects a second pending preview per instance.
The Agent and Hybrid worker use the same unprivileged Linux handler; no
permission repair, root helper, stored-policy access, or lifecycle action is
allowed. A missing permission or unsupported old Agent produces failure.
The Controller correlates instance, current Agent, operation and digest,
checks the aggregate-only receipt and rejects claims of authorized candidates.
Only supplied holds are evaluated; existing stored holds remain unknown and
all entries remain non-executable. Queue history records requester and result.
This is not remote policy save, timer control or trusted closure evidence.
The preview currently runs synchronously in the existing DayZ operation
cycle; the 50,000-entry bound is not a wall-time/heartbeat guarantee.
Full browser/HTTP, old-version handling and Hybrid operational testing remain
required; no production changes or automatic deletion.


## Increment 10 — remote preview recovery

Identical pending preview proposals for the same assigned Agent and instance
reuse their operation ID. Different proposals conflict while one is pending.
Read-only previews expire after 300 seconds from creation when the queue is
next processed, a new proposal is submitted, or a result arrives. Late results
cannot reopen expired rows; ordinary lifecycle operations are not expired.
This does not cancel an already executing read-only scan or guarantee Agent
wall time. The Controller can retrieve the latest preview for the currently
assigned Agent after reload, with its operation ID and digest shown separately
from any edited form. No browser-local persistent storage is used. No stored
policy or remote privileged write is authorized.


## Increment 11 — dedicated protected policy helper

The root-only protocol supports show, save and audit-show for one identity
(agent ID and instance ID pinned by the trusted local caller). It accepts
bounded JSON over stdin, rejects duplicate keys/unknown fields, correlates a
request ID, and never accepts filesystem paths or game commands. Save requires
exact instance confirmation, reviewed digest, previous revision, mandatory
existing update-admission lock (no provisioning) and inactive maintenance
hold. The existing 0700/0600 store and monotonic investigation holds remain
unchanged. Audit-show reads the last existing receipt and labels whether it
matches the observed policy revision; it is not a transaction across two files.

For standalone and Hybrid, the same helper source must be provisioned from a
verified signed release into /usr/local/libexec/capivara-dayz-log-policy by
root, with root-owned non-writable ancestors and regular single-link source
files. The bundle comprises dayz_log_policy_helper.py plus the five named
MODULES in that file. Invoke only with /usr/bin/python3 -I -S -B and the
root-pinned --agent-id/--instance-id arguments. The helper refuses execution
from the ordinary checkout/runtime and loads the named source files directly,
not Python cache or customer-writable paths. Ownership is a runtime boundary,
not a substitute for verification of the signed release.

This increment intentionally does not install the bundle, grant polkit/sudo
permissions, expose stdin to the Agent, or connect the web UI to a root
process. Such transport needs separate reviewed identity enrollment and
correlated request/response custody. Do not invoke the existing Hybrid
writable runtime as root. No game file, service or permission is changed.


## Increment 12 — explicit signed provisioning

The optional update-manager/provision-dayz-log-policy.py uses the existing
CapivaraDSMReleaseProvenance verifier and fixed publisher trust anchor. An
administrator must independently authenticate the provisioner and its sibling
verifier before executing them from a root-owned staging tree, with the
reviewed commit and the signed Controller archive, manifest, provenance
statement and signature. Neither the existing updater checksum alone nor
the writable Hybrid runtime is an acceptable source. The same signed
Controller archive contains the Linux runtime source for both deployment
modes. Only six exact regular Python members are read; no archive extraction,
shell execution from archive or arbitrary destination is allowed. The archive
hash is checked again after reading. The fixed bundle is published atomically
as root-only 0700 directory with 0600 source files, identical replay preserves
inodes; differing existing bundles fail closed pending reviewed replacement.
No automatic replacement/upgrade, installation hook, polkit grant, timer
enablement or remote transport is introduced. The provisioner is deliberately
manual until its signed release and operational admission are authorized.


## Increment 13 — optional local privileged transport

The same six-file signed helper bundle now supports a single-request Unix
socket mode. An explicit root-owned 0600 enrollment file at
/etc/capivara-dsm/dayz-log-policy-transport.json pins service UID to one Agent
ID and per-instance allowed actions (show/save/audit-show). Kernel SO_PEERCRED
is used; a caller cannot supply UID. The client checks root socket ownership
and root peer UID, correlates request/response IDs and rejects non-dry-run
results. Input/output and deadlines are bounded. No path or lifecycle
command is accepted. The service peer is trusted as an administrative
transport, not proof of an end-user admin session: the Controller must still
enforce global-admin authentication before queueing operations.

The socket/service templates are examples only, not included in automatic
installation or enabled. Default socket 0600 root:root is inaccessible to
the unprivileged service; an explicitly reviewed service-group mapping and
enrollment would be required. The existing policy store must already exist
for the sandbox writable path; no permissions are automatically repaired.
No polkit/sudo grant or runtime execution from writable Hybrid code.
The new unprivileged client is not yet called by the DayZ operation handler
or UI. Do not activate until signed bundle, identities, service mapping,
Controller authorization and mixed-version handling have been homologated.


## Increment 14 — remote policy operation API

The global-administrator Controller endpoint now accepts typed show, save
and audit-show actions through the authenticated DayZ operations channel.
All three are excluded from Customer history and cancellation. Save checks
reviewed proposal digest, exact instance confirmation and expected revision;
the Agent rejects a first delivery more than 300s after its scheduled time.
The Controller deliberately does not expire pending writes as failed, since
a lost response may hide a committed metadata change. Consult the actual
stored policy before repeating a save. Pending offline operations may need
reconciliation. Responses are correlated to Agent, instance, action and
operation ID, with digest and dry-run validation. No permission to delete.
The endpoint requires an explicitly enrolled local socket/helper for real
operations. UI buttons, capability negotiation, signed installation, actual
systemd/HTTP/browser and Hybrid proof remain pending. No activation.

The Controller instance Files panel exposes policy and audit requests, result retrieval and explicit dry-run save. Save requires a requested show receipt, a prepared proposal and exact instance confirmation plus a confirmation dialog. Historical result retrieval does not unlock save. A lost save response invalidates the observed revision. No provisioning or capability negotiation is performed by these controls.


## Increment 15 — offline read expiry and reassignment

Administrative show and audit-show requests expire after the existing 300-second
read deadline, including when polled while the Agent is offline. Retire pending
reads whose assigned Agent or game no longer matches the instance; late results
cannot revive a retired read. Further policy delivery is restricted to the current
assignment. A pending save from a previous Agent remains an unconfirmed write,
blocks a new save and requires administrative reconciliation; reads on the new
Agent remain available. This does not establish a distributed reassignment fence
or prove that a previously dispatched write was not committed. No service or
permissions are enabled; version negotiation and isolated systemd/Hybrid
acceptance remain separate gates.


## Increment 16 — mixed-version contract gate

Linux advertises integer dayz_log_policy_contract=1 as a protocol marker,
not a claim of socket readiness, enrollment or permission. New policy requests
require a matching stored Agent inventory; delivery additionally requires the
exact marker in the current authenticated heartbeat or embedded Hybrid runtime.
Missing, malformed, boolean, string or unknown versions fail closed for these
three actions only; ordinary DayZ operations and existing remote preview are
unchanged. Pending saves are retained and late results still accepted for
reconciliation, including during a downgrade. No service activation or access
grant is implied. A fresh inventory after upgrade is required for new requests.


## Increment 17 — uncertain save reconciliation

A failed or structurally invalid save receipt is acknowledged to the Agent outbox
without releasing the pending write in the database. A valid original receipt
can still complete it. After the 300-second dispatch deadline or an ambiguous
receipt, further save dispatch is suppressed; reads take precedence. A global
admin may explicitly reconcile a desired revision using a fresh, completed show
from the same current Agent and instance, created at least 330 seconds after
the original scheduled delivery and no more than 300 seconds ago. The exact
proposal and digest must match; differing/absent revisions, old reads and
reassigned Agents cannot release the block. A reconciled row records the
observation and prior receipt, not a fabricated original save receipt. The
30-second grace is an operational bound, not distributed fencing; clock sync
and real systemd/socket acceptance remain required. For an unmatched or former
Agent write, retain the block pending authenticated original evidence; do not
force a new save. No new helper action, privilege or cleanup authorization.


## Increment 18 — delivery recheck and Hybrid receipt recovery

The policy delivery update now rechecks active status, current assignment and
read/write deadline in its SQL predicate. Uncertain saves are not admitted.
Both callers suppress a policy command if the delivery update did not succeed.
The Hybrid worker flushes persisted policy receipts before selecting a command,
including expired writes that are no longer redispatched. The receipt is removed
only after acknowledgement; history remains. No additional privilege or
distributed reassignment fence is implied. A crash before a receipt is durably
recorded still requires reconciliation.
