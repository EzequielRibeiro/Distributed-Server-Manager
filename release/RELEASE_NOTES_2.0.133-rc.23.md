# Capivara DSM 2.0.133-rc.23

Private homologation candidate. Public release and tag authorization remain disabled.

- Packages PR #1165 source commit `51dd6871a3bd45b57a8774cfcc1097a544ef7f57` for conventional maintenance only.
- Includes native Minecraft Java console shutdown and verification of the configured JVM executable identity in the instance namespace; rejects unclean exit, timeout or inconclusive identity. Includes previous directory metadata and PostgreSQL recovery fixes.
- CI: 47 of 50 workflows approved; the two release authorization gates and the no-drain disposable systemd rehearsal failed. [CI Gate](https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/47087747379). The [no-drain rehearsal](https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/47087747747) blocked with `controller_agent_inventory_unverified`; no-drain operational authorization is not granted.
- Operational acceptance remains pending. #1096 remains on HOLD. #1165 remains Draft.
