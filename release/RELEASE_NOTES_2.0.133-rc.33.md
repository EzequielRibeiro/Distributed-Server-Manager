# Capivara DSM 2.0.133-rc.33

Private homologation candidate for PR #1181, including #1193 and #1195. #1096 remains on HOLD.

Reviewed source: b43d502d5f51d32ffb695e7d971046a3545e0fb5
Source tree: ba0eb49f4f9c557e4a6792ca3945f3add59578ef
CI: https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/49024380895

- Preserve RC.32 recovery, permission, TLS, storage and backup contracts.
- Integrate file pagination and opt-in dry-run DayZ log policy administration; actual log cleanup is not authorized.
- Integrate direct client-to-Agent HTTPS latency, eligible placement and receipt-only heartbeat compatibility.
- Source CI: 69/71 workflows; two publication gates blocked by release_authorized=false. The prior Hybrid identity fixture failure reproduced on its baseline remains a recorded caveat.
- Official private signing requires the reviewed allowlist and protected environment approval. Recovery evidence, operational acceptance and authorized maintenance window remain pending.
- No public release or production deployment is authorized by this packaging step.
