# Customer-to-Agent latency (#1194)

Status: proposal, pending implementation and controlled validation. This document is not evidence of a deployed capability.

## Existing behavior

The customer instance workspace displays `telemetry.latency_ms`, which for DayZ and Minecraft Java is a local Agent-to-game query on loopback. The placement selector uses a geographic estimate, not a network probe. Historical samples retain their original meaning. See #173 and #569.

## Contract

| Metric | Source | Presentation |
| --- | --- | --- |
| Client-to-Agent | Direct HTTPS request from the browser to an explicitly configured public probe on the selected Agent host | Measured HTTPS response time, session-local, timestamped |
| Agent-to-game | Existing runtime telemetry | Internal game response; legacy `latency_ms` unchanged |
| Geographic | Existing geographic model | Estimated, never measured |
| Unavailable | No probe, failure, or insufficient valid samples | Unavailable; no implicit substitution with local or Controller latency |

The Controller resolves only an authorized instance or eligible public placement reference to an administrator-configured probe URL. Existing tenant and runtime eligibility rules remain authoritative. Do not use client-supplied latency for authorization. A public probe hostname is inherently visible to the browser; it must not expose internal hostnames, IDs, secrets or administrative API endpoints. Reconcile this with #173. Never route the measurement through the Controller or a CDN that terminates the measurement elsewhere.

The probe is opt-in, minimal, HTTPS-only and independent of the management API. No arbitrary destinations, credentials, redirects, or private address discovery. Validate configuration, restrict CORS to configured panel origins, bound request rate and work, return no sensitive data, use no-store. CORS is not authentication or rate limiting. Do not automatically modify production firewall/TLS or service permissions. Prefer existing primitives and platform parity for Linux, Windows, standalone and Hybrid.

The browser uses a monotonic clock, bounded requests (five samples, timeout, cancellation, bounded concurrency), a short session-local cache keyed by destination, and a documented minimum success threshold and median. Discard stale results when instance/runtime changes. Explicitly distinguish measured, estimated and unavailable values and disclose that HTTPS response time includes protocol/server overhead and is not native game ping. No shared historical storage for personal measurements. Geographic fallback remains explicitly estimated; never reinterpret legacy history. Placement ranking must preserve eligibility and capacity and handle missing measurements transparently.

## Implementation and acceptance

- [ ] Inspect current main and repository instructions; design the smallest compatible Controller/Agent contract and secure endpoint, with mixed-version fallback.
- [ ] Add direct browser measurement, separate labels and history, and eligible placement recommendation; avoid additional dependencies where possible.
- [ ] Add deterministic tests for distinct Agents, timing, timeout, cancellation, stale selection, missing data, endpoint and tenant isolation, TLS/CORS/rate limits, platform parity and legacy compatibility.
- [ ] Run focused CI and relevant security, placement, telemetry regressions; report exact commands/results.
- [ ] Controlled real-browser validation against Horizon and VPS, preserving game PID/starttime/InvocationID; no production changes or restarts without explicit authorization.

Keep PR in Draft pending review and validation. No release/tag/publication, no changes to active `/opt/dsm` or VPS, no expansion into DayZ shutdown or file management (#1192). Respect #1096 release HOLD.
