# Capivara DSM 2.0.133-rc.38

Private homologation candidate from integrated PR #1181; #1096 remains on HOLD.

Reviewed source: 95933763af33aa878be2b123185efe9ed9111083
Source tree: e0fd9a62eaf4d226c33b897f8ea9fb74bc55f987

- Incorporates the RC.37 source changes and integrated signed-baseline lifecycle correction. Advance a signed baseline only after the bounded transaction has a verified outcome, preserve the previous reference and reviewed configuration overrides, and do not promote the reference on rollback.
- Validation: 106 focused local tests approved; PR #1181 CI 69/71 approved, and merged source push CI 60/61 approved. Remaining failures are the expected release authorization gate.
- The candidate requires a separately authorized maintenance window. Signing does not regularize the current installed reference, deploy the candidate, restart games, delete backups, authorize a public release, or modify #1096.
