# DayZ: interval policy and startup countdown (#1068)

Status: **draft, not deployable**. The Agent countdown and typed receipt contracts now include policy revision
and a Linux systemd process-start proof. Controller call sites are deliberately
not activated until atomic persistence and schedule reconciliation are wired.

## Acceptance

- For an interval policy of 28800 seconds, both Agents produce a shutdown
  deadline of 480 minutes; do not shorten the XML based on a stale due time.
- A fixed clock-time policy keeps the existing dynamic countdown. DayZ interval
  policies require whole-minute values; reject any unsupported interval rather
  than rounding it silently.
- Preserve existing customer messages and permissions, the stopped-state gate,
  preparation ownership, verified start, and fail-closed native shutdown.
- Anchor the effective scheduled due time to a fresh, verified actual startup
  plus the customer interval. Persist a durable binding between the prepared
  command, the policy revision, the actual startup identity and effective due.
  Receipt redelivery must be idempotent; a policy change or stale preparation
  must not silently arm an old interval.
- Wire this contract into authorized manual starts, maintenance restarts, and
  the host reboot/reconciliation path. Running instances are never edited or
  restarted automatically merely to synchronize a changed policy; report the
  pending next-start application in the client.
- Add Controller/Agent regressions for start proof, schedule updates, manual and
  planned starts, fixed mode, duplicate delivery, failed starts and reboot.
- No claim of working native shutdown on Linux until a physical isolated test
  proves it; Bohemia DZG-2653 and DZG-1473 remain independent. No fallback,
  release authorization, production deployment, restart, or direct XML edit.

## Second increment: preparation and startup evidence

- An explicit interval with missing or invalid seconds is rejected. A typed
  preparation can carry the policy revision; both Agents echo the exact policy.
- Active interval preparations cannot be reused under a different policy or
  command owner. The start guard verifies the local receipt, policy revision,
  deadline and existing XML rather than trusting a same-due command.
- Linux systemd reports MainPID, InvocationID, and ExecMainStartTimestampMonotonic.
  A non-idempotent fresh start with a verified stopped precondition can emit a
  pathless startup proof. The UTC estimate uses the Agent clock at observation;
  it is not evidence of DayZ loading or honoring the shutdown message.
- The pure Controller validator computes effective due from that correlated start
  and interval (480 minutes in the regression), rejecting stale or mismatched
  receipts. No database state is mutated by the validator.
- Windows does not yet provide equivalent process-start identity/timestamp; its
  interval receipt and stopped-state check are implemented, not its reanchor.

Remaining: issue the authoritative interval and revision from both Controller
call sites; persist authorization/start binding and effective due atomically;
consume it in the maintenance worker; reconcile host reboot, policy changes and
Windows startup evidence. Legacy flows remain unchanged. Keep Draft until
these paths and end-to-end tests are completed; no production deployment.

## Third increment: manual Controller startup transaction

The manual/admin start path now issues interval seconds and revision from the
stored DayZ policy. The provisional due is stable per start request; a unique
preparation owner prevents borrowing another request's receipt. The authorized
start records its exact preparation in the existing internal parameters slot.
Policy writes and run creation serialize on the instance while an authorized
start is pending. The first verified Linux start receipt atomically records
the Controller binding, effective due in the preparation index and maintenance
state, and the lifecycle result. The original Agent preparation receipt keeps
its provisional due. Duplicate, mismatched, missing or expired evidence cannot
move an already bound schedule. The worker rejects an unbound typed preparation
at the current due. This is not a schema migration.

SQLite transaction regressions cover binding, rollback, mismatched revision,
missing evidence and wrong ownership/active-run arbitration. Scheduled worker
issuance/start/finalization still uses the legacy path and must be integrated
before merge; host reboot and Windows startup proof also remain unresolved.
The Linux process identity must be reconciled at due time, including automatic
restarts and reboot. No live test or deployment was performed.

## Fourth increment: scheduled Controller startup

The worker now emits the authoritative interval and policy revision using a
preparation owner unique to its maintenance run. The Controller requires the
active run's registered start command and exact completed preparation before
dispatch; a poll racing mark_start waits instead of creating another command.
The same transaction records the correlated startup, run ID and effective
due while retaining active-run ownership until readiness/finalization. A
successful readiness check must match the verified startup identity; the
worker uses effective_due_at, not the provisional preparation due. Legacy
fixed-clock scheduling retains its existing countdown. A separately registered
rollback recovery start remains unarmed and cannot bind a next interval.

The worker rejects legacy or unbound preparation for interval mode and blocks
a replacement/unverifiable process at preflight, shutdown status and fresh
offline verification. This is deliberately fail-closed: if systemd no longer
exposes the old InvocationID after exit, the current implementation does not
assert that the bound unit stopped natively. A journal-backed stopped identity
and boot/reboot reconciliation remain necessary for completion. Also outstanding:
Windows process-start evidence, full database/worker CI, and physical isolated
DayZ shutdown test (the upstream Linux messages.xml defect is not resolved here).

Local validation: 22 focused interval tests, 5 Agent parity tests and two
worker regressions with unavailable infrastructure imports stubbed; Python
compilation passed. Full worker suite could not import in the partial local
fixture (alert_repository missing); run the suite against the full repository
before merge. No release, deployment, live XML edit or game restart.

## Fifth increment: Linux boot and retained process identity

The Agent adds the kernel boot ID, ExecMainPID, ExecMainExitTimestampMonotonic
and observation monotonic timestamp to systemd state. Interval start receipts
must now contain a matching boot ID, retained PID and monotonic start. The
Controller persists both boot ID and process start identity. A replacement boot
is explicitly reported as native_interval_boot_changed, never inherited as
an armed countdown. A normal exit may be correlated even when systemd clears
InvocationID, but only with matching boot, retained ExecMainPID and start,
clean exit status, no live MainPID and a monotonic exit inside the configured
window (5 seconds early tolerance, existing shutdown + termination grace).
Fresh offline status and readiness retain the same checks.

This establishes process identity and clean exit, not proof that DayZ honored
its native message. If fields are unavailable after exit, the worker still
fails closed. A host reboot does not silently re-arm the old receipt: an
automatic boot-start policy/pre-start receipt and reconciliation are still
needed to re-anchor automatically; the current implementation requires a
fresh authorized DSM start. Windows equivalent startup proof and physical
Linux native shutdown are still outstanding. No production change.

Validation: 30 focused tests and 5 static Agent parity tests; 4 isolated
worker tests with infrastructure imports stubbed. Full CI and actual systemd
retained-field behavior remain to be verified.

## CI compatibility follow-up

The previous head had 25/30 workflows succeeded; two release authorization
gates remained blocked intentionally and three runtime/DayZ/arbitration
workflows exercised the old interval receipt and due semantics. Existing
integration tests now supply authenticated typed receipts and verify the
provisional request anchor, immutable redelivery with policy writes blocked,
and distinct fixed-mode/scheduled-start dispatch. The Controller preserves
Agent failure detail, explicit five-minute expiry and fails immediately on
conflicting preparation owners/due times. These are contract changes, not
relaxed validation. Await full CI at the updated head.

## Boot recovery contract and daemon E2E follow-up

CI on 969cf07 completed 27/30 workflows, with the two intentionally blocked
release_authorized gates and one DayZ daemon E2E failure. The daemon test had
looked for the preparation under the old schedule due, which is no longer
its durable identity. It now looks up the exact start-request owner, gates
the fixture start deterministically during the Agent A crash, simulates a
systemd-shaped fresh start without invoking systemctl, and asserts both XML
deadline=480 and effective due = startup + 480 minutes for both Agents.

A Linux interval preparation now includes a pathless SHA-256 over resolved
mission, arguments, server config and messages.xml; authorized start rechecks
this exact configuration. The local pre-start ticket contract requires that
same digest and policy, the new boot and invocation IDs, and the monotonic
pre-start timestamp. The pure Controller validator rejects changed policy,
configuration, old boot, missing pre-start ticket, expired windows, stale
observations, and clock discontinuity. Its transaction helper preserves the
original prep receipt, serializes on current instance ownership and policy,
requires no active run or pending lifecycle mutation, and moves both due
indexes together only for an authenticated, current proof. Replays are no-ops.

These components are intentionally not wired into production boot yet.
A trusted systemd unit pre-start launcher must persist the ticket before
the game runs, correlate it with the actual process and current configuration,
then transport it through authenticated heartbeat and invoke the transaction.
Agent reconciliation must also avoid racing the scheduled offline window.
No proof is inferred from a post-boot running PID or unchanged XML alone.
The privileged unit hook/packaging, heartbeat integration, full CI and real
systemd/DayZ validation remain outstanding. No live change.

Local: 42 focused interval tests, including SQLite atomic boot recovery,
plus 5 static parity tests; full daemon test needs repository CI.

## Policy arbitration before preparation acknowledgement

The interval gate also covers the pending start before preparation is issued or
acknowledged. Under the existing instance lock, the policy API refuses writes
that enter, leave or modify enabled DayZ interval mode while a start is queued
or delivered. A final start releases this guard; fixed-time policy behavior and
active-maintenance fencing remain unchanged.

For defense in depth, manual dispatch resolves the existing native preparation
by the exact instance, Agent and immutable start-command owner, not by an old
or edited due. An out-of-band policy disable, revision change, mode switch,
duplicate owner or mismatched preparation fails closed, including before an
internal start authorization exists. The original preparation record is kept
for inspection; this does not claim its XML was automatically reverted.

Local validation on the corresponding base HEAD: 24 real SQLite lifecycle
regressions (including pending-start edits, disabled policy, unchanged-due
revision, terminal release and fixed mode) plus 42 interval/boot tests passed.
No activation of the pending systemd pre-start hook, no Windows proof, no
physical game test, and no merge, deployment, active XML edit or restart.

## Authenticated heartbeat transport

CI on 7745f92 completed 28/30 workflows, including DayZ Native Restart.
Only the two release readiness/final validation workflows failed; publication
remains held. Linux inventory now samples a running systemd process, reads
a bounded pre-start ticket from a root-owned non-writable-by-customer directory
(/var/lib/capivara-dayz-prestart/<instance_id>.json), rejects links and nonregular
files, and compares the boot/invocation IDs, process identity and current
configuration digest. An absent or invalid ticket produces no observation.
The authenticated active-Agent full heartbeat applies at most 64 unique
observations through the atomic recovery transaction; result flushes, wrong
owners, replay and non-current bindings do not rearm the interval. Database
errors are logged and reported as unavailable rather than successful recovery.
No ticket directory, hook, or service change is installed by this increment.

45 focused interval tests and 5 static parity tests passed in the local
fixture; CI now explicitly discovers all interval tests. The trusted
pre-start producer, package/unit integration and reconciliation arbitration
remain outstanding. Validate with real systemd/DayZ before enabling production.

## Reconciliation arbitration and durable authorized pre-start input

CI for caf6a37: 36/38 completed successfully (DayZ Native Restart included);
the two publication readiness gates remain failed under the release hold.
An Agent-local, fsynced per-instance interval fence now precedes XML
materialization and survives crashes and native process exit. The explicit
typed start updates the fence to authorized only after validating the
preparation receipt and stopped state. Neither elapsed wall time, a forced
reconcile, missing runtime materialization, nor a failed/malformed preparation
can implicitly release an existing fence. Normal reconciliation checks it
before migration/rematerialization and again immediately before adapter
start; direct materialization reconcile also observes the fence. An
observable stopped interval is reported as held, not retry failure.
An explicit successfully running non-interval start/restart clears it;
ordinary non-DayZ instances and requested stops are unaffected.

The authorized fence and matching completed receipt now form the local input
for a pre-start ticket. The helper rejects merely prepared or superseded
commands and delegates to exact digest/mission/XML verification. It must be
called in a trusted real pre-start execution context; it does not itself
install a privileged hook or write the root-owned heartbeat ticket.
The privileged producer/install path and physical systemd/DayZ reboot test
remain outstanding. A genuine unexpected crash of a fenced game intentionally
requires Controller-authorized startup; an uncontrolled auto-start would
invalidate the countdown. No VPS modification, restart or release.

Local: 47 focused tests and 5 static parity tests passed; 2 additional
runtime reconciliation cases are wired into the existing full-repository
CI suite (cannot execute them locally with the partial fixture).

## Reconciler arbitration when a new boot invalidates the old countdown

The scheduler and authenticated heartbeat now serialize finalization and
reanchoring on the same instance lock. If the scheduler first observes a
changed boot during a read-only phase of the old run, it fails that run but
preserves the scheduled due and preparation index. The durable
`native_interval_boot_recovery_pending` hold suppresses new scheduled runs
until a valid, current new-boot proof atomically replaces both due indexes.
Invalid observations and duplicate/stale worker completions do not alter the
held/recovered state. If the heartbeat wins first, ensure_run rechecks the
new schedule under the lock.

Only explicitly read-only stages with no dispatched lifecycle mutation,
no activated/dispatched work, no next preparation or rollback record, and
no outstanding lifecycle mutation qualify. Otherwise the confirmed reboot
sets `native_interval_boot_recovery_unsafe` and blocks automatic recovery,
including an otherwise valid heartbeat. Explicit operator reconciliation
is required before rearming. No schema migration or new service is required.
Other failure codes retain their existing behavior; a timeout without a
verified boot change is not treated as a recovery ticket. Trusted pre-start
installation and actual systemd/DayZ validation remain separate gates.


## Profile-owned start hold and privileged ticket publication boundary

The automatic-start hold is now a runtime-profile hook dispatched by the
canonical game identity. Both generic materialization and reconciliation
consume a reason and a generic held result, not a DayZ module directly.
Unrelated runtimes and environment aliases do not inherit or bypass the
DayZ fence. The existing static game-agnostic materializer contract remains
unchanged.

The root-side ticket publisher independently samples the real systemd unit,
requires the exact activating/start-pre invocation with a live ControlPID
and no MainPID, checks boot and clock freshness, verifies the root-owned
Capivara fragment and Agent/instance owner, then rechecks systemd identity
before atomic directory-relative publication. The ticket is bounded, fsynced,
root-owned and readable by the existing authenticated heartbeat reader;
links and writable/untrusted directories are refused. The publisher is
not an entry point for game users and does not read game-controlled XML as
root. Its input must come from the trusted Agent-side fence/history and
configuration validator in a blocking pre-start protocol.

NOT INSTALLED: the dedicated blocking systemd helper, its root-owned
code snapshot, narrowly scoped activation authorization and Agent/Hybrid
identity configuration still need integration. In particular do not attach
a root ExecStartPre command to a game unit with an environment controlled
by its runtime. Installation, actual PID/InvocationID admission and
physical startup/reboot remain unverified. No service or game changed.

## Blocking pre-start broker (isolated opt-in staging)

CI for 621b7b1: 46/48 workflows successful, including DayZ Native Restart
and the full CI workflow. Both release gates remained failed.

The optional systemd integration now renders an unprivileged Python
ExecStartPre client after normal preparation commands, using the canonical
DayZ game identity and an explicitly staged root-owned enable marker. It
orders the game unit after a dedicated Unix socket, not a privileged command
in the game unit. Only the instance ID is accepted over that socket. The
snapshot must identify the peer's exact kernel SO_PEERCRED PID as ControlPID,
with the actual runtime UID, activating/start-pre, no MainPID and valid
InvocationID. The broker's fixed validator runs as the configured nonroot
Agent identity, with a clean environment, bounded request/result and timeout.
It validates the Agent-owned fence, history and game configuration; the
privileged publisher checks the same systemd context and unit fragment again
before atomic root-owned publication. The root snapshot does not import
Agent-writable Python modules. No path, command, username, ticket or digest
is accepted from the game socket peer.

The socket has 0666 connection access because instances use isolated runtime
UIDs; this grants no Agent file/group access and never authorizes a ticket.
Systemd bounds concurrent clients to 16, the request is <=512 bytes, and
the broker service has a 25-second lifetime. An unavailable or invalid
broker does not prevent legacy game starts (the hook is advisory and failed
proof means no rearming). A game user could still attempt socket denial of
service; this is a remaining operational hardening/availability consideration.

The root-only, explicit stage.py copies fixed files from an already verified
root-owned release source, creates the root ticket directory, and refuses
to overwrite an enabled integration. It does not create the enable marker,
reload systemd, start a service, or modify a game unit. The broker now selects exactly one configured standalone/Hybrid scope using
the canonical Agent from the root-owned unit fragment. Each configured
validator runs separately under its fixed nonroot control UID and group,
distinct from the peer game UID. Missing, duplicate or malformed ownership
proof cannot authorize rearming. Explicit noninterval start/restart revokes
any existing interval authorization before invoking the adapter.

The standalone Agent release package, installer and updater now carry
the fixed staging assets without activating the privileged snapshot. An
older installed updater may require staging directly from the verified
release artifact on its first upgrade. Stage from the protected installed
Agent tree or a verified, root-owned full release tree outside writable
ancestors. For Hybrid supply --role hybrid, --state-dir, --config-path and
--control-user explicitly for the actual local Hybrid identity. Stage both
scopes before activation if they coexist. The installation gate requires
the immutable snapshot and at least one trusted scope descriptor. Operator
activation, uninstall and active-snapshot upgrade/rollback are still
separate, unvalidated lifecycle operations.
Do not activate in production until isolated real systemd socket/peer,
permission, boot recovery and DayZ native-shutdown tests pass.

Local: 55 interval tests + 5 parity tests, syntax compilation, and
systemd-analyze verify of both socket/service units and ExecStartPre syntax
passed. The added materializer regression is pending complete CI.
No deployment or restart.

## Explicit socket activation, reversal and role retirement

The signed package includes the lifecycle CLI in `agent/prestart/stage.py`;
installed standalone path is `/opt/capivara-agent/prestart/stage.py`. From
verified root-owned staged code, the operator may run `--action activate` only
after the separate activation decision. It validates staged scopes and unit
assets, reloads systemd and starts only the attestation socket, then publishes
the root-owned marker. Nothing rewrites or restarts a game unit. Game units
receive the optional hook only through subsequent authorized materialization.

`--action deactivate` first removes the marker, then stops only the socket.
An already materialized game unit may still pull in the socket, but the broker
refuses new attestations without the marker. A stable root-owned lock serializes
staging, activation, reversal and role retirement against broker publication;
a busy lock fails closed and requires retry later. Prior valid tickets are
preserved as historical process evidence; neither Controller bindings nor
fences are reset by reversing this integration.

`--action retire --role standalone` (also called by the standalone uninstaller)
or `--role hybrid` removes only that scope; if it is the last one the marker is
removed and socket stopped first. Shared root-owned snapshot, unit definitions,
lock and tickets remain inert when no scope exists. They are deliberately not
removed automatically because already materialized game units can still refer
to them. Full physical removal requires a separately authorized verification of
all persistent and loaded unit references after rematerialization. This is not
an automatic migration or a native DayZ shutdown correction. Activation,
reversal, reboot and socket peer checks still require real isolated systemd
homologation before any production authorization.
