# Capivara DSM 2.0.133-rc.35

Private homologation candidate for PR #1181. #1096 remains on HOLD.

Reviewed source: 2b3e090c739ebbdce257038b85823f6e96f2332d
Source tree: df0e396fe600857256f59d3f976ab35a973699e2
CI: https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/50620421149

- Correct single-copy automatic backup retention after confirmed replacement (#1163/#1066). Preserve the last valid backup, manual backups, active restores, explicit deletion opt-in and protected-mode retention. Existing policies are not silently migrated.
- Correct Linux DayZ Workshop content projection using protected private copies for incompatible inodes; retain the privileged materialization gate and existing production permissions (#1178).
- Source CI: 69/71 completed workflows succeeded. The two publication gates intentionally remain blocked by release_authorized=false. Operational backup retention and DayZ 001 rematerialization remain pending.
- Official private signing requires reviewed allowlist admission and protected environment approval. This packaging step authorizes no public release, merge of #1181, no-drain execution, production deployment, deletion or restart.
