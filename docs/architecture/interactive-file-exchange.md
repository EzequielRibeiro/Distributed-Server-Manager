# Interactive file exchange, protocol v1 (#1232)

## Motivation and pilot status

The full remote heartbeat defaults to 30 seconds. File-list requests wait in
the durable command queue until delivery, even when filesystem enumeration
takes only hundreds of milliseconds. The December #1192 measurements were
historical, taken in different conditions. Preserve the existing 100-entry
page, filters, cache and filesystem guards.

**Disabled by default. No production pilot or enablement is authorized by this PR.**

## Design

- The Controller's existing queue remains authoritative. For an explicitly
  allowlisted remote Agent, **both** heartbeat and the fast exchange use the
  same serialized selector, even for a legacy Agent or unavailable fast lane.
  PostgreSQL/MySQL serialize on the Agent row, SQLite uses its immediate
  transaction. No schema change. Do not switch a pilot Agent back to the
  ordinary selector while delivery is outstanding.
- Only list/read_text are accepted by the fast exchange. Existing bounded
  usage fairness and all non-read barriers apply. A delivered read can be
  returned with the same ID after response loss; the existing durable Agent
  outbox/history handles replay. This is at-least-once delivery, not a claim
  of exactly-once filesystem reads after arbitrary crashes. Ambiguous prior
  deliveries or a delivered mutation block further dispatch. Stale mutations
  require explicit operator recovery, never automatic replay.
- The Agent starts a single background **wake observer** after the normal
  authenticated heartbeat has offered protocol 1. It only waits for a
  non-claiming readiness hint, never executes an operation. Both the heartbeat
  and dedicated v1 exchange run the canonical file handler on the same main
  loop (Linux within the existing tracked operation/maintenance admission).
  Each cycle executes at most one file read; it reports immediately to the
  dedicated endpoint. On fast-transport failure it backs off, while heartbeat
  remains able to deliver/ack through the same serialized selector.
- The Controller wake registers one bounded waiter per Agent (64 globally),
  checks durable queue state before waiting, and rechecks after a notification
  or 8-second timeout. Queue enqueue and result commit notify the process-local
  waiter. No transaction or mutation fence is held while waiting. A separate
  producer process may not notify this registry; the timeout is the durable
  fallback, with higher latency in that case. Do not treat wake as a claim or
  distributed quiescence ACK. The dedicated exchange holds the existing
  Controller Agent mutation fence and checks maintenance admission.
- Both endpoints require permanent authenticated Agent credential and explicit
  fingerprint. Linux bound host identity must match; Windows legacy agents
  without a binding must have the enrolled fingerprint and Windows runtime
  inventory. Auth for wake is SELECT-only; it does not refresh health or
  credentials. The exchange uses ordinary credential authentication. No raw
  file content, paths or secrets in new transport logs. Body and time bounds;
  Agent HTTPS only, with redirects rejected.
- Hybrid keeps its sole existing local worker and is ineligible for the remote
  pilot route. An explicit Hybrid pilot flag selects the serialized local queue;
  existing configurable local cadence is retained. The Customer and Controller
  read status checks are faster only for the initial 1.6 seconds, then use
  existing one-second cadence. No change to file policy, ACL, roots, retention
  or game operations.

## Laboratory setup only

Controller: set DSM_FILE_INTERACTIVE_REMOTE_AGENTS to the comma-separated
exact IDs of explicitly approved standalone Agents, consistently in **all**
Controller processes, never include a Hybrid identity. No wildcard. For a
matched Agent's local config set interactive_file_exchange to boolean true.
A new Agent with an old Controller receives no offer and never starts the
observer; an old Agent on an allowlisted new Controller continues via
heartbeat. On a Hybrid laboratory host, DSM_FILE_INTERACTIVE_HYBRID=1 enables
serialized local queue and DSM_HYBRID_CUSTOMER_WORKSPACE_SECONDS=1 is an
available existing cadence adjustment. Do not configure these in production
without explicit authorization, full qualification and rollback review.

Rollback: first stop newly negotiated fast exchange (disable Agent flag,
wait for full heartbeat / process stop), ensure no delivered or queued
interactive commands and no in-flight file operation, then remove Controller
allowlist / Hybrid flag. Never automatically replay unresolved mutations or
drop history. A failed fast request does not authorize a drain or restart.
The heartbeat remains a safe serialized fallback while the allowlist is held.

## Validation and remaining release gates

The initial SQLite queue/contract and authenticated loopback route tests
simulate permanent credentials, hold, wake, claim, result, ACK and scheduler
ownership. They do not substitute for a fully packaged Controller, real remote
TLS, Windows/Hybrid executable verification, PostgreSQL/MySQL row-lock behavior
or a browser benchmark. Real long work can postpone the single executor's
dispatch; no claim of nonblocking heartbeat under arbitrary workload.
Before enablement, compare baseline and candidate no-cache 100-entry and
5,000+ entry fixtures; instrument and report p50/p95 queue/service/UI phases,
RTT, idle database/HTTP load, fallback, mixed versions, failure/replay, backup
and mutation barriers. Acceptance: p95 <2s in the declared healthy
small-directory scenario, no material idle load increase, and no access or
maintenance regressions. The numerical target is not yet an achieved SLA.

No release signing, deployment, game restarts, file deletions or HOLD changes.
