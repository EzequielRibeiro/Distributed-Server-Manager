# Capivara DSM 2.0.133-rc.40

Private homologation candidate from integrated PR #1205; #1096 remains on HOLD.

Reviewed source: 369c2ddfb6fba8acaa2b410928f00eefd877801c
Source tree: 9ec1efa0d14380a42959802b1098676d40bc7516

- Fixes the read-only DayZ log-retention preview and generation diagnostic in the Hybrid Agent with a search-only private instance root (0710). Uses a pinned Linux O_PATH directory descriptor; the fixed profiles child retains its readable, non-following descriptor, existing permissions, and all log safety boundaries. No expansion of privileged helper actions, permission or ownership changes, or authorization to delete logs.
- PR #1205 CI: 17/19 workflows approved; Instance File and Log Safety passed 202 tests, including non-root access and symlink/permission guards. Both intentional failures assert release_authorized=true under #1096 HOLD. Post-merge CI is tracked before signing.
- Private homologation only. Actual authenticated preview remains pending a separately authorized deployment and test. No deployment, game restart, backup/log deletion, production permission change, or publication is authorized by this package. No automatic public release and no modification of #1096.
