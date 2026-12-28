# Capivara DSM 2.0.133-rc.42

Private homologation candidate from integrated PR #1210 (#1207). #1096 remains on HOLD.

Reviewed source: 437dc63c47847656cb08c13e8a0ea9e0e5e19608
Source tree: b7e4915c3822aa7165cafea75888c6d5232a11f3

- Fixes the RC.41 signed baseline reconciliation blocker caused by the package-only legacy `bin/dsm` compatibility marker, which the official installer deliberately removes. Only the exact unchanged non-executable marker (mode 0644 and pinned SHA-256) is normalized in the installed comparison. The signed transport inventory, pristine archive, manifest and prior baseline stay intact; arbitrary missing, changed, executable or unexpectedly retained CLI members remain blocking.
- Retains RC.41's audited explicit baseline reconciliation and RC.40's unprivileged DayZ log preview correction. No privilege change, policy enrollment or no-drain admission is granted.
- PR #1210: 41 local tests passed; 13/14 workflows passed (including the selective retry of the unrelated native Minecraft shutdown timing failure). Only the intended release authorization gate failed. Post-merge source CI and trusted private candidate signing are required independently.
- Private homologation only; RC.42 is not installed. No approval to deploy, restart games or services, delete backups/logs, change production permissions, or publish a public release. #1096 remains HOLD.
