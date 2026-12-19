# Capivara DSM 2.0.133-rc.34

Private homologation candidate for PR #1181. #1096 remains on HOLD.

Reviewed source: 5f18b0eecab6fd21aa44b07a39759aef99065ec5
Source tree: 2e10f813d7e8dc27ea7f309aec35861875905e68
CI: https://github.com/EzequielRibeiro/Distributed-Server-Manager/actions/runs/50491468367

- Correct DayZ Workshop projection storage validation for the root-owned sticky Hybrid runtime; retain standalone and private pool protections.
- Rotate the authenticated Hybrid backup helper during a conventional update from the independently reviewed signed payload; verify integration and retain the prior snapshot for rollback.
- Source CI: 69/71 workflows approved, including 18/18 disposable systemd tests on retest and actual ATM11 boot; two publication gates blocked by release_authorized=false.
- Official private signing requires the reviewed allowlist and protected signing environment. The Horizon backup/materializer operational acceptance and maintenance authorization remain pending.
- No public release, merge of #1181, no-drain execution or production deployment is authorized by this packaging step.
