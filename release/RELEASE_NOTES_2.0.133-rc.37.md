# Capivara DSM 2.0.133-rc.37

Private homologation candidate for PR #1181; #1096 remains on HOLD.

Reviewed source: c09f063f7809ae9e602718998e2cd126912b9e46
Source tree: a10352a7eb8ea4eeb7212be48262d86528182c1d
Agent Instance Runtime CI: https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/51446405009
Game Uptime Preflight CI: https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/51446405276
Universal Smart Backup CI: https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/51446404443

- Fix Hybrid live backup for canonical systemd DayZ mod projections: admit only protected, exactly matched current-generation inode pairs, rechecking custody, identity, manifest and link count around archive streaming. Preserve fail-closed guards for arbitrary and cross-instance links and unsafe or changing sources (#1163/#1181).
- Retain the RC.36 checkpoint and simple-retention protections; no change to quota, permissions, restoration or prior archive preservation. The historic recovery checkpoint remains protected.
- Validation: 119 local regression tests passed before the fixture-only correction, 109 backup tests passed after it; latest CI 69/71 workflows approved, including both privileged UID 0 custody tests and isolated systemd backup/restore. The no-drain rehearsal passed on isolated retry; Release Readiness and M10 remain blocked by release authorization. Real DayZ 001 backup/retention still requires operational homologation.
- Private packaging only. Official signing requires exact allowlist admission and protected-environment approval. No public publication, release authorization, merge of #1181, production deployment, backup deletion or restart.
