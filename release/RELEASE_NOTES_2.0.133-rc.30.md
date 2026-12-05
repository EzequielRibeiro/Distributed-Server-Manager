# Capivara DSM 2.0.133-rc.30

Private homologation candidate for PR #1181. #1096 remains on HOLD.

Reviewed source for isolated homologation: 03cf9d71e52c1732b05f3c9209503f72df2466d6
Source tree: cb2af321c63ce92941064b8c5968cffbc8c54250

- Preserve application directory modes through the Controller compatibility bridge.
- Make Linux Agent package directory modes independent of the build umask.
- Validate packaged services and runtime permissions before private signing.
- No authorization for public release or production installation.
