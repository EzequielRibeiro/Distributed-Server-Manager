# Capivara DSM 2.0.133-rc.27

Private homologation candidate only. #1096 HOLD; PR #1181 remains Draft.

Approved source: 0bd411b755d0375e7d47dc03d34cbf6e0ed17693
Approved source tree: d18c7e27c4fe4f73d6edcab3bff8e480a77b6d25

## Scope
- Fix Linux DayZ managed Workshop runtime projection: writable service-private mod entry roots, read-only payload, protected canonical files, legacy alias migration only when stopped.
- Preserve distinct Agent/runtime ownership during backup restoration; retain the approved lowercase addons alias.
- Preserve game-agnostic runtime and systemd materialization boundaries.

## Evidence and operational admission
- GitHub Actions on approved source: 61/62 successful, including Agent Instance Runtime and B9; M10 fails on public release_authorized=false.
- Earlier local focused regression: 136 passed, 2 skipped; real disposable systemd and Linux ownership probes succeeded. Final source has not yet been installed.
- Verify official signature and provenance, rollback and stopped DayZ 002 before maintenance. Validate actual Namalsk mission readiness, persistence and read-only PBOs. No public release or automatic production deployment.
