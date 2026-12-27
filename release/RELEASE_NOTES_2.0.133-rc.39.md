# Capivara DSM 2.0.133-rc.39

Private homologation candidate from integrated PR #1203; #1096 remains on HOLD.

Reviewed source: f9498e7f029cd10eca972c07e000ac037757bf06
Source tree: 447a21e82242054081fe53b87306663a23c1a4a2

- Restores Controller instance workspace initialization and administrative DayZ dry-run log policy controls in the actual shared served asset; preserves the Customer workspace and both backup schedule controls.
- Includes the integrated Controller TLS administration changes in #1202 since the RC.38 source; operational TLS acceptance remains separate.
- PR #1203 CI: 25/27 workflows approved, including Instance File and Log Safety, Customer Instance Workspace v2, Customer Workspace Functional Deployment and Browser Session Security. The two red workflows assert release_authorized=true, intentionally false under #1096 HOLD. Post-merge CI is tracked separately before signing.
- Private homologation only. No deployment, game restart, backup/log deletion, production permission change or publication is authorized. Authenticated browser validation remains pending. No automatic public release and no modification of #1096.
