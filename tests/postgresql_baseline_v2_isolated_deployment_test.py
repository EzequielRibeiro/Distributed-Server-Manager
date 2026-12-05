#!/usr/bin/env python3
"""Destructive bootstrap test for an explicitly isolated PostgreSQL database.

This test is intentionally guarded so it cannot be pointed casually at a live
Capivara database. CI runs it against an ephemeral PostgreSQL service.
"""
from __future__ import annotations

import os
import sys
import importlib.util
import json
import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "database", ROOT / "dashboard", ROOT / "core"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from admin_management_repository import AdminManagementRepository
from agent_admin_repository import AgentAdminRepository
from alert_repository import AlertRepository
from baseline_upgrade_engine import UPGRADES
from customer_management_repository import CustomerManagementRepository
from runtime_backend import backend_from_environment
from system_user_repository import SystemUserRepository
from users import hash_password


def require_isolated_target() -> None:
    if os.environ.get("CAPIVARA_ALLOW_ISOLATED_DB_TEST") != "1":
        raise RuntimeError("isolated database test requires CAPIVARA_ALLOW_ISOLATED_DB_TEST=1")
    if os.environ.get("DSM_DATABASE_DRIVER", "").strip().lower() not in {"postgres", "postgresql", "pgsql"}:
        raise RuntimeError("isolated deployment gate requires PostgreSQL")
    name = os.environ.get("DSM_DATABASE_NAME", "").strip().lower()
    if not name or "test" not in name:
        raise RuntimeError("DSM_DATABASE_NAME must contain 'test' for destructive isolated bootstrap")


def main() -> int:
    require_isolated_target()
    backend = backend_from_environment()
    if backend.name != "postgresql":
        raise AssertionError(f"unexpected backend: {backend.name}")

    backend.initialize()
    # Reproduce the Horizon v22 ledger with a missing outbox on a disposable DB.
    with backend.transaction() as connection:
        connection.execute("DROP TABLE public.notification_outbox")
        connection.execute("DELETE FROM public.baseline_upgrades WHERE version>=23")
        connection.execute("UPDATE public.schema_baseline SET checksum='isolated-v22-missing-outbox'")
    repaired = backend.initialize()
    assert repaired["upgrade_version"] == 24, repaired
    assert repaired["upgraded_now"] == [23, 24], repaired
    assert backend.health_check()["valid"] is True

    admin = AdminManagementRepository(backend)
    customers = CustomerManagementRepository(backend)
    system_users = SystemUserRepository(backend)

    with admin.session() as session:
        baseline = session.execute("SELECT name,checksum FROM schema_baseline").fetchall()
        existing_customers = session.execute("SELECT COUNT(*) AS total FROM customers").fetchone()
        upgrades = session.execute("SELECT version,name FROM baseline_upgrades ORDER BY version").fetchall()
        tables = {
            str(row["table_name"])
            for row in session.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
            ).fetchall()
        }
        backup_unique_constraints = session.execute(
            "SELECT conname,pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid='public.backup_jobs'::regclass AND contype='u'"
        ).fetchall()
        backup_indexes = session.execute(
            "SELECT indexname,indexdef FROM pg_indexes "
            "WHERE schemaname='public' AND tablename='backup_jobs'"
        ).fetchall()
    if len(baseline) != 1:
        raise AssertionError(f"expected exactly one schema_baseline row, got {len(baseline)}")
    if int(existing_customers["total"] or 0) != 0:
        raise AssertionError("isolated database was not empty before bootstrap")
    ledger = [(int(row["version"]), str(row["name"])) for row in upgrades]
    expected_ledger = [(upgrade.version, upgrade.name) for upgrade in UPGRADES]
    if ledger != expected_ledger:
        raise AssertionError(
            f"Baseline v2 upgrade ledger mismatch: expected {expected_ledger}, got {ledger}"
        )
    if any(
        "UNIQUE (backup_id)" in str(row["definition"])
        for row in backup_unique_constraints
    ):
        raise AssertionError("backup_jobs.backup_id remained UNIQUE after upgrade 7")
    if not any(
        str(row["indexname"]) == "idx_backup_jobs_backup_id"
        and "(backup_id)" in str(row["indexdef"])
        for row in backup_indexes
    ):
        raise AssertionError("backup_jobs backup_id lookup index is missing after upgrade 7")
    required = {
        "customers", "dashboard_users", "service_contracts", "instances",
        "instance_permission_grants", "instance_file_commands",
        "instance_console_commands", "instance_resource_commands",
        "artifact_transfers", "deleted_instance_backups", "instance_backup_clones",
        "activity_audit", "universal_events", "alerts", "alert_events",
        "event_consumer_cursors", "notification_outbox",
        "instance_update_policy", "instance_update_state", "instance_update_runs",
        "content_bundles", "content_bundle_revisions",
        "database_metrics_daily",
    }
    missing = sorted(required - tables)
    if missing:
        raise AssertionError("Baseline v2 missing tables: " + ", ".join(missing))

    with admin.session(transaction=True) as session:
        session.execute(
            "INSERT INTO nodes(id,name,role,status) VALUES (%s,%s,%s,%s)",
            ("isolated-controller-node", "Isolated Controller", "controller", "active"),
        )
        session.execute(
            "INSERT INTO controllers(id,node_id,name,status) VALUES (%s,%s,%s,%s)",
            ("isolated-controller", "isolated-controller-node", "Isolated Controller", "active"),
        )
        session.execute(
            "INSERT INTO nodes(id,name,role,status) VALUES (%s,%s,%s,%s)",
            ("isolated-agent-node", "Isolated Agent Node", "agent", "active"),
        )
        session.execute(
            "INSERT INTO agents(id,controller_id,node_id,name,status) VALUES (%s,%s,%s,%s,%s)",
            (
                "isolated-agent",
                "isolated-controller",
                "isolated-agent-node",
                "Isolated Agent",
                "active",
            ),
        )

    alerts = AlertRepository(backend)
    common_alert = {
        "rule_id": "isolated-agent-removal-rule",
        "level": "CRITICAL",
        "scope": "agent",
        "controller_id": "isolated-controller",
        "agent_id": "isolated-agent",
        "node_id": "isolated-agent-node",
    }
    alerts.open_alert(alert_id="isolated-resolved-alert", message="historical", **common_alert)
    alerts.resolve_alert("isolated-resolved-alert")
    resolved_history_before = alerts.alert_history("isolated-resolved-alert")
    alerts.open_alert(alert_id="isolated-open-alert", message="active", **common_alert)
    alerts.note_alert("isolated-open-alert", "isolated PostgreSQL NOTE contract")

    removal = AgentAdminRepository(backend).remove(
        "isolated-agent",
        confirmation="isolated-agent",
        actor="isolated-ci",
    )
    if removal["alert_history"] != {"preserved": 2, "resolved": 1}:
        raise AssertionError(f"unexpected alert-history removal result: {removal['alert_history']}")
    resolved_alert = alerts.get_alert("isolated-resolved-alert")
    open_alert = alerts.get_alert("isolated-open-alert")
    for item in (resolved_alert, open_alert):
        if item is None or item["state"] != "RESOLVED":
            raise AssertionError("Agent removal did not preserve resolved alert history")
        if item["scope"] != "agent" or item["agent_id"] is not None or item["node_id"] is not None:
            raise AssertionError("resolved Agent alert was not historically detached")
    if alerts.alert_history("isolated-resolved-alert") != resolved_history_before:
        raise AssertionError("already-resolved alert history changed during Agent removal")
    open_history = alerts.alert_history("isolated-open-alert")
    if [item["action"] for item in open_history] != ["OPEN", "NOTE", "RESOLVE"]:
        raise AssertionError("open Agent alert did not preserve NOTE before RESOLVE history")

    system_users.save(
        username="isolated-admin",
        password_hash=hash_password("Temporary-Test-Password-Only"),
        role="admin",
        scope_id=None,
        active=True,
        full_name="Isolated Test Administrator",
        corporate_email="admin.isolated@example.invalid",
        job_title="Test Administrator",
        department="CI",
        require_functional_identity=True,
    )

    customer = customers.create_account(
        name="Customer Isolated Test",
        legal_name="Customer Isolated Test Ltda",
        document_type="cpf",
        document_number="12345678901",
        username="isolated-customer",
        email="customer.isolated@example.invalid",
        controller_id="isolated-controller",
        billing_provider="isolated-ci",
        billing_customer_id="billing-customer-1",
        billing_status="active",
    )
    if customer["id"] != 1 or customer["customer_code"] != "CLI-000001":
        raise AssertionError(f"unexpected Customer identity: {customer['id']} / {customer['customer_code']}")
    if not customer["must_change_password"] or not customer["temporary_password"]:
        raise AssertionError("Customer temporary-password bootstrap contract failed")

    contract = admin.create_contract(
        customer_id=customer["id"],
        game_id="minecraft",
        instance_limit=1,
        contract_id="isolated-minecraft-contract",
        resource_profile_id="standard",
        resource_profile_source="isolated-ci",
    )
    if contract["customer_id"] != 1 or contract["game_id"] != "minecraft":
        raise AssertionError("contract bootstrap failed")

    with admin.session() as session:
        stored_customer = session.execute(
            "SELECT id,customer_code,account_email,billing_provider,billing_customer_id "
            "FROM customers WHERE id=%s",
            (customer["id"],),
        ).fetchone()
        stored_user = session.execute(
            "SELECT username,role,full_name,corporate_email FROM dashboard_users WHERE username=%s",
            ("isolated-admin",),
        ).fetchone()
        stored_contract = session.execute(
            "SELECT id,customer_id,game_id FROM service_contracts WHERE id=%s",
            ("isolated-minecraft-contract",),
        ).fetchone()

    if int(stored_customer["id"]) != 1 or stored_customer["customer_code"] != "CLI-000001":
        raise AssertionError("stored Customer identity is not canonical")
    if stored_customer["account_email"] != "customer.isolated@example.invalid":
        raise AssertionError("Customer account email was not stored")
    if stored_customer["billing_provider"] != "isolated-ci" or stored_customer["billing_customer_id"] != "billing-customer-1":
        raise AssertionError("Customer billing identity was not stored")
    if stored_user["role"] != "admin" or stored_user["full_name"] != "Isolated Test Administrator":
        raise AssertionError("system administrator bootstrap failed")
    if int(stored_contract["customer_id"]) != 1 or stored_contract["game_id"] != "minecraft":
        raise AssertionError("stored service contract is invalid")

    # Exercise the actual installed-scope SQL on PostgreSQL, not a mock.
    scope_path = ROOT / "update-manager/game-uptime-local-scope-lease.py"
    spec = importlib.util.spec_from_file_location("dsm928_test_scope", scope_path)
    scope = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scope)
    expires = int(time.time()) + 900
    fixtures = (
        ("future", "queued", 3600, False, None),
        ("near", "queued", 1200, False, None),
        ("due", "queued", -60, False, None),
        ("delivered", "delivered", 3600, True, None),
        ("ambiguous", "queued", 3600, True, None),
        ("result", "queued", 3600, False, "{}"),
        ("done", "completed", 3600, True, "{}"),
    )
    with admin.session(transaction=True) as session:
        for label, status, delay, delivered, result in fixtures:
            session.execute(
                "INSERT INTO dayz_operations(operation_id,agent_id,instance_id,action,status,"
                "scheduled_at,payload_json,result_json,created_at,delivered_at,updated_at) "
                "VALUES (%s,'isolated-agent','isolated-instance','wipe',%s,"
                "to_timestamp(%s),'{}',%s,CURRENT_TIMESTAMP,"
                "CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END,CURRENT_TIMESTAMP)",
                ("scope-test-" + label, status, expires + delay - 900, result, delivered),
            )
        rows = session.execute(
            scope._job_inventory_sql(lease_expires_at=expires)
        ).fetchall()
        dayz = next(row for row in rows if row["queue"] == "dayz_operations")
        assert int(dayz["outstanding"]) == 5, dayz
        session.execute("DELETE FROM dayz_operations WHERE operation_id LIKE %s",
                        ("scope-test-%",))

    # Execute the reviewed reconciliation statement on real PostgreSQL.
    # No host locks or live Agent state are involved in this disposable fixture.
    spec = importlib.util.spec_from_file_location(
        "dsm928_yarax_test", ROOT / "update-manager/game-uptime-yarax-reconcile.py")
    reconcile = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reconcile)
    old = "2020-01-01T00:00:00Z"
    op_ids = ["yarax-" + letter * 32 for letter in ("a", "b")]
    def render(sql, variables):
        return re.sub(r":'([a-z]+)'",
                      lambda match: "'" + variables[match.group(1)].replace("'", "''") + "'", sql)

    with admin.session(transaction=True) as session:
        session.execute("INSERT INTO nodes(id,name,role,status) VALUES "
                        "('isolated-hybrid-node','Isolated Hybrid','hybrid','active')")
        session.execute("INSERT INTO agents(id,controller_id,node_id,name,status) VALUES "
                        "('isolated-hybrid','isolated-controller','isolated-hybrid-node','Hybrid','active')")
        for op_id in op_ids:
            session.execute(
                "INSERT INTO yarax_admin_operations(operation_id,agent_id,action,status,"
                "payload_json,created_at,delivered_at,updated_at) "
                "VALUES (%s,'isolated-hybrid','install_engine','delivered','{}',%s,%s,%s)",
                (op_id, old, old, old))
        select = render(reconcile._SELECT, {"agent":"isolated-hybrid","ids":json.dumps(op_ids)})
        report = next(iter(session.execute(select).fetchone().values()))
        if isinstance(report, str):
            report = json.loads(report)
        from datetime import datetime, timezone
        reviewed = reconcile.eligible(report, "isolated-hybrid", op_ids, datetime.now(timezone.utc))
        statement = reconcile._UPDATE[reconcile._UPDATE.index("WITH expected AS ("):
                                      reconcile._UPDATE.rindex("COMMIT;")]
        variables = {"agent":"isolated-hybrid","rows":json.dumps(reviewed),"stamp":old,
                     "actor":"isolated-ci","evidence":"isolated-fixture-review","digest":"a"*64}
        changed = dict(variables, rows=json.dumps([reviewed[0],dict(reviewed[1],updated_at="changed")]))
        def result(values):
            raw = next(iter(session.execute(render(statement,values)).fetchone().values()))
            return json.loads(raw) if isinstance(raw,str) else raw
        assert result(changed)["updated"] == []
        assert result(variables)["updated"] == op_ids
        assert result(variables)["updated"] == []
        rows = session.execute(
            "SELECT status,result_json FROM yarax_admin_operations WHERE agent_id='isolated-hybrid'"
        ).fetchall()
        assert len(rows) == 2
        assert all(row["status"] == "failed" and
                   json.loads(row["result_json"])["outcome"] == "unconfirmed" for row in rows)

    print("PostgreSQL Baseline v2 isolated deployment: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
