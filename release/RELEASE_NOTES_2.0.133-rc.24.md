# Capivara DSM 2.0.133-rc.24

Private homologation candidate — not a public release.

Source: 5d56543b2148b4635a13c51c69167e706d48f89b (tree 96b9f8bd62fd6fb6c6ddd1c66dd90d561edaa4b2), PR #1181, stacked on #1165.

Scope: permission policy, conventional backup lock cutover and rollback, permission ADM audit and eligible reconciliation, permission alerts and preventive access checks. Includes the legacy updater call correction at the reviewed source HEAD.

Evidence: 49 of 51 workflows succeeded on the source HEAD. Agent Instance Runtime and readonly-preflight succeeded. Known blockers: controller_agent_inventory_unverified in the disposable no-drain rehearsal and release_authorized=false in M10. No live no-drain or release authorization.

Before installation: verify authenticated Controller and Agent Linux packages and version progression, validate current host state and rollback (especially the prior VPS Agent update failure), drain all consumers, follow docs/architecture/agent-permission-policy.md, and obtain separate operational admission. The protected-v1 cutover and real service sandbox, backup/restore, content and notification checks remain pending on Horizon and VPS. Roll back the namespace before running incompatible older software. Preserve private 0710 storage and #1096 HOLD.

No release, tag, merge or deployment is authorized by this packaging metadata.
