# DayZ: interval policy and startup countdown (#1068)

Status: **draft, not deployable**. This first implementation establishes the shared
Agent countdown contract and typed transport; it deliberately does not enable
interval transport in production Controller call sites until the schedule anchor
and proof correlation are implemented in this same PR.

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

The optional transport parameter is not issued by Controller call sites yet.
The next commit must wire both the authoritative policy and the new due binding;
otherwise the PR must remain Draft and not be merged.
