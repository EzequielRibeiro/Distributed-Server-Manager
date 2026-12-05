# Capivara DSM 2.0.133-rc.30

Private homologation candidate for PR #1181. #1096 remains on HOLD.

Reviewed source for isolated homologation: a950b72ad8fc92e98fc1ea2d4d48bea77ae9d754
Source tree: 122a46d92d9ccb2a3b78de697df772e13c556824

- Preserve application directory modes through the Controller compatibility bridge.
- Make Linux Agent package directory modes independent of the build umask.
- Validate packaged services and runtime permissions before private signing.
- No authorization for public release or production installation.
