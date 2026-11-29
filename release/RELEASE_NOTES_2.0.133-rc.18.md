# Capivara DSM 2.0.133-rc.18

Private homologation candidate. No public release or tag is authorized.

- Packaging-only revision of PR #1165 source commit `0d881f458bfd4160805575afee46be4cd4466bf5` (48 technical workflows passed; two publication gates intentionally blocked).
- Closes new shared finalization admission during maintenance, bounds kernel lock acquisition for the legacy Agent, and supports request-only bootstrap cancellation.
- Pins reviewed Steam and backup-selector drop-ins and disables bytecode generation in Agent service entrypoints.
- Operational acceptance is pending; preserve active game process identities and validate recovery and local Steam configuration. No live no-drain authorization is implied.
