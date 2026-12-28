# Capivara DSM 2.0.133-rc.41

Private homologation candidate from integrated PR #1208, including the RC.40 DayZ correction (#1205). #1096 remains on HOLD.

Reviewed source: 0d9df36aaa1e245668d4316a557ce98a5c6c8f1e
Source tree: a1425bb27c4fd2b0a554b95214256e3a0e782305

- Includes the RC.40 Hybrid Agent correction to read-only DayZ log retention preview and generation diagnostic (search-only instance root), preserving all permissions and log safety boundaries.
- Adds explicit signed baseline reconciliation after conventional maintenance (#1207/#1208). Reuses the audited transaction owner, update mutex, exact version/digest and signed product inventory verification, reviewed local override rules, atomic exchange and retained baseline history. Refuses holds, recovery or unexpected drift; does not grant no-drain admission.
- PR #1208: 36 local tests passed; 13/14 workflows approved, including Game Uptime Preflight Diagnostics on retry without source changes. Only the release authorization HOLD gate failed by design. Post-merge CI and private signing are required separately.
- Private homologation only; RC.41 is not yet deployed. Signed baseline repair requires the independently audited published updater snapshot; the current signed release must match the installed version. No authorization to deploy, drain games, delete backups/logs, modify production permissions, or publish. No automatic public release and no modification of #1096.
