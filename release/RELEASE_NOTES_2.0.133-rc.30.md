# Capivara DSM 2.0.133-rc.30

Private homologation candidate for PR #1181. #1096 remains on HOLD.

Reviewed source for isolated homologation: 277fac633cbcad14e9dc6c686fd64d9196f6cf47
Source tree: 8c39d0917ce6c53de804b3f43be5049992654298

- Preserve application directory modes through the Controller compatibility bridge.
- Make Linux Agent package directory modes independent of the build umask.
- Validate packaged services and runtime permissions before private signing.
- No authorization for public release or production installation.
