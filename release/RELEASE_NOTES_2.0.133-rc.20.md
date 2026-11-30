# Capivara DSM 2.0.133-rc.20

Private homologation candidate. No public release or tag is authorized.

- Packaging-only revision of PR #1165 source commit `9ace19d938c7b60a6f5059e15cfa51fdb8f78047` (48 technical workflows passed; two publication gates intentionally blocked).
- Corrects the scheduler parent command contract to match the signed worker launcher: bash scheduler_worker.sh daemon. Maintains exact argv, retained lock and process identity checks.
- Horizon observed the actual daemon argument; rc.19 failed closed and its Controller transaction was cancelled; the prepared VPS Agent was recovered. No bootstrap publication occurred.
- Retains rc.19 staging cancellation and scheduler gate coverage. Operational acceptance, distributed bootstrap and no-drain update remain pending. No live no-drain authorization is implied. DayZ scheduled restart acceptance remains under #1163.
