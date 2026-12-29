# Capivara DSM 2.0.133-rc.43

Private homologation candidate from integrated PR #1213 (#1194). #1096 remains on HOLD.

Reviewed source: c8af3c6a8412a1a2faaaa3b29a9b8928a97957a7
Source tree: 7d9d26921e3711c224322b743bbf793788c1f945

- Corrects the intersection of redundant Content-Security-Policy headers on the two opt-in customer HTML pages, which previously prevented browser-to-Agent HTTPS measurements even when the direct Agent probe, TLS, allowlist and CORS were valid. The complete transport policy remains in force; unrelated routes and explicit restrictions are unchanged.
- PR #1213: 4 targeted local tests passed; 19/21 workflows passed, with two expected release authorization gates blocked. Real customer browser acceptance remains pending. No change to Agent endpoints, certificates, CORS, network configuration, game processes or runtime permissions.
- Private homologation only; no public release, tag, deployment, restart or deletion is authorized. Post-merge source CI and official protected signing workflow are required independently. #1096 remains HOLD.
