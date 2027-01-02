# Interactive file exchange, protocol v1 (#1232)

## Motivation

The full remote heartbeat defaults to 30 seconds. File-list requests wait in
the same durable command queue until delivery, even when the filesystem
enumeration only takes a few hundred milliseconds. The December #1192
measurements (different conditions) established both observations. Keep the
existing 100-item UI page, filters, cache and filesystem guards unchanged.

## Initial implementation (not enabled)

The repository contains a serialized opt-in queue primitive, a transport-neutral
Controller exchange, and a shared Agent exchange for list/read_text only.
**Neither the HTTP route nor either Agent runtime is wired in this commit.**
The existing heartbeat and Hybrid worker have identical behavior to before.

- The durable instance-file command queue is still authoritative. Both
  negotiated paths must use the same serialized selector; the existing
  default legacy method is retained during transition.
- PostgreSQL/MySQL serialize on the Agent row, SQLite uses its immediate
  transaction. Both current transports of a negotiated Agent must call the
  same selector. This is not yet proven on the real SQL server backends.
- Select with the existing bounded usage fairness. A delivered write or
  ambiguous prior deliveries is a barrier, never a reason to dispatch out of
  order. A delivered interactive read can be returned with the **same ID**
  after a lost response; the sole Agent executor and its existing durable
  result history must prevent simultaneous execution. This is at-least-once
  delivery, not a claim of exactly-once filesystem reads after arbitrary crash.
- The fast exchange may report only previously delivered reads scoped to the
  authenticated Agent and instance. The result-only flush does not claim a
  command. Acknowledgement contains only ID/final state; a lost reply does not
  clear the Agent outbox. Preserve noninteractive results for legacy heartbeat.
- There is no database schema change. No production switch is provided yet.

## Required before enabling

* Design a bounded authenticated Agent→Controller HTTPS request, including
  permanent credential/fingerprint/host identity, version negotiation,
  admission/hold accounting on both Controller and Agent, hard timeouts,
  body limits, backoff and no new inbound Agent ports. Use a single Agent
  executor for file commands; never run a fast lane beside the unmodified
  legacy delivery path. A negotiated Agent that loses the fast transport must
  drain/reconcile outstanding delivery before fallback.
* Choose a demand-driven wake/long-poll or bounded scheduler that does not
  flood the Controller or block its heartbeat. A shared in-process condition
  alone is insufficient for cross-worker delivery; durable fallback and
  measured idle cost are required.
* Hybrid must keep its canonical local executor, use the same queue semantics
  as appropriate and avoid a duplicate remote delivery path. No game-specific
  checks, permissions, ACL or filesystem roots change.
* Validate the combined path with real HTTP and browser, Linux/Windows,
  Hybrid, PostgreSQL, mixed versions, lost claim/result/ACK, Agent restart,
  maintenance holds, writes, backup and usage contention. Document explicit
  recovery for stale delivered mutations (never auto-replay a mutation).
* Instrument queue wait/service/write-back/browser phases with non-sensitive
  p50/p95, and compare no-cache 100-entry and 5,000+ entry fixtures. Acceptance:
  p95 under 2s for a small directory in the declared healthy laboratory
  scenario; no material increase in idle load. This is a target, not a
  production SLA.

The new unit/integration fixture is SQLite-only and simulates transport using
function calls; it proves neither HTTP authentication nor a performance
improvement. Keep the draft unmerged until the full acceptance criteria are met.
No release signing, deployment, game restarts, file deletions or HOLD changes.
