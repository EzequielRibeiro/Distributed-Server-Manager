# Capivara DSM 2.0.133-rc.46

Private homologation candidate from reviewed main after #1222 (refs #1068), including integrated changes since RC.45. #1096 remains on HOLD.

Reviewed source: 672637f43e389c50f9bf5a11879eccfb307a7f36
Source tree: 3ab6c1fbc8ff89d7d68f617d988ff5103f5bc3fb

- Preserve the configured DayZ interval: 8 hours produces exactly 480 minutes, not the remaining minutes until the previous schedule. Correlate the next due to verified startup and preserve customer messages and permissions.
- Keep automatic-start fences in the relevant game profile; no privileged prestart broker included. Native engine shutdown and automatic recovery on reboot remain unproven (#1219); unverified recovery fails closed and may require authorized start.
- #1222 CI: 46/48 workflows passed, two release authorization gates intentionally held. Horizon: 62 isolated integration tests passed (simulated game adapters). Post-merge main push: 46/47 workflows passed, remaining release authorization gate held.
- Private candidate only. No public release or tag; protected signing, independent reference verification and explicit operational admission required. No automatic game restart or backup deletion.
