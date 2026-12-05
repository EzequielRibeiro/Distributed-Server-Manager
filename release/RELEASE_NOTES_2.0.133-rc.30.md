# Capivara DSM 2.0.133-rc.30

Private homologation candidate for PR #1181. #1096 remains on HOLD.

Reviewed source for isolated homologation: d1e81407ab65bff44db46d8f350f200717a68df0
Source tree: e475e29b5551b307ea1bcca2bace52fc376cd36a

- Preserve application directory modes through the Controller compatibility bridge.
- Make Linux Agent package directory modes independent of the build umask.
- Validate packaged services and runtime permissions before private signing.
- No authorization for public release or production installation.
