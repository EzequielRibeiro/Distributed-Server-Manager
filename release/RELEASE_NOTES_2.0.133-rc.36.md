# Capivara DSM 2.0.133-rc.36

Private homologation candidate for PR #1181; #1096 remains on HOLD.

Reviewed source: 56b721180cedc84d5ee8be72808a7438f924802f
Source tree: 7a43278de48962073afe85b254798e70bd253f79
Backup CI: https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/51109514787
Server Update CI: https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/51109514831

- Retire newly managed pre-update checkpoints only after a persisted, successfully finalized game update or maintenance transaction and a later full, healthy, verified scheduled backup under simple retention (#1163/#1165/#1181).
- Preserve manual and historical unmarked archives, incomplete recovery, concurrent restore, protected retention and automatic-deletion opt-in. The Linux Agent must explicitly advertise checkpoint-retention support; verify identity, size, SHA-256 and replacement payload within existing admission gates. Older or Windows Agents do not receive the new cleanup command.
- Validation: 100 directed local tests passed; 69/71 source workflows passed. Release Readiness and M10 fail only because release_authorized=false. The historic VPS checkpoint is excluded until independent recovery-dependency verification; no manual deletion is authorized.
- Private packaging only; official signing requires exact allowlist admission and protected-environment approval. No public publication, release authorization, merge of #1181, production deployment, backup deletion or restart.
