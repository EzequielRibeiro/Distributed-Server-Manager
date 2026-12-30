# Capivara DSM 2.0.133-rc.44

Private homologation candidate from integrated PR #1215 (#1174; outstanding console evidence for #1161). #1096 remains on HOLD.

Reviewed source: 59d782341f24201197c5af022a23c972d0a0ef1e
Source tree: 3860c5af936c142800479ad804e7ef0e0b067bb2

- Restores up to 200 retained journal lines per Linux game instance, resumes live followers by cursor, and reaps journalctl subprocesses when their Unix socket closes. Agent recovers the bounded history after Controller restart and preserves interrupted microbatches; Controller maintains deduplication and chronological display. Existing permission and ownership boundaries remain unchanged.
- PR #1215: 15 local focused tests passed; 22/24 workflows passed, with two expected release authorization gates blocked. Exact merged source tree matches the tested PR. Real Horizon/VPS console acceptance remains pending; native log files are not included in this change.
- Private homologation only; no public release, tag, deployment, game restart, backup deletion, or certificate rotation is authorized. Official protected signing and independent reference verification remain mandatory.
