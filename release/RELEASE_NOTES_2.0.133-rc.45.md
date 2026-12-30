# Capivara DSM 2.0.133-rc.45

Private homologation candidate from integrated PR #1217 (refs #1068). #1096 remains on HOLD.

Reviewed source: ede9278f3df5b1f59af02cebf1d8917c124cf721
Source tree: 812add4527650a13eb87d794ac5b5579acabf927

- Preserve abnormal shutdown evidence (timeout, SIGKILL, SIGSEGV/core-dump, nonzero or ambiguous exit) for verified native stop profiles instead of normalizing it to stopped. Validate residual stop state before projected-mod restart; leave generic stop compatibility unchanged.
- PR #1217: 19 focused simulated tests passed; 20/22 workflows passed, with the two failed checks attributable to the intentionally held public release authorization. Exact merged source tree matches the tested PR. Physical DayZ shutdown and persistence acceptance remains pending; this change does not fix an upstream engine crash.
- Private homologation only; no public release, tag, deployment, game restart, or backup deletion is authorized. Official protected signing and independent reference verification remain mandatory.
