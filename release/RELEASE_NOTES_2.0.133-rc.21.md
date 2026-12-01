# Capivara DSM 2.0.133-rc.21

Private homologation candidate. No public release or tag is authorized.

- Packaging-only revision of PR #1165 source commit `db50cf0c29e8ca7136557a968fd6f8a61188d82c` (48 technical workflows passed; two publication gates intentionally blocked).
- Includes the post-rc.20 changes to Python bytecode-disabled systemd entrypoints, bootstrap/admission, transaction recovery, local scope lease and operational diagnostics, with their regression tests.
- Operational acceptance of #928, #1161 and #1163 remains pending. Preserve game processes and use only the supported authenticated admission and rollback procedures. #1068 remains separate and #1096 remains on HOLD.
