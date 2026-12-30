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
