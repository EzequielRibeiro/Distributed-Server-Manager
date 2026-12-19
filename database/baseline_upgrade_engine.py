#!/usr/bin/env python3
"""Versioned post-baseline upgrades for Database Baseline v2.

New installations still receive one consolidated Baseline v2. Existing
installations use this small, append-only upgrade ledger whenever a later
release adds an additive schema extension to that baseline. This avoids
turning every historical baseline checksum into a special-case migration.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable, Mapping

from activity_audit_schema import activity_audit_ddl
from agent_public_network_schema import ensure_agent_public_network_schema
from alert_event_action_schema import action_check_expression
from alert_scope_history_schema import alert_scope_history_ddl
from backend import DatabaseMigrationError
from discord_integration_schema import discord_integration_ddl
from content_contract_v2_schema import content_contract_v2_ddl
from content_bundle_schema import content_bundle_ddl
from dayz_native_restart_schema import dayz_native_restart_ddl
from dayz_management_schema import dayz_management_ddl
from database_intelligence_schema import database_intelligence_ddl
from native_restart_schema import native_restart_ddl
from maintenance_schema import maintenance_ddl
from notification_outbox_schema import notification_outbox_ddl
from operation_diagnostics_schema import operation_diagnostics_ddl
from server_update_schema import content_update_ddl, server_update_ddl


UpgradeApply = Callable[[Any, Any], None]


@dataclass(frozen=True)
class BaselineUpgrade:
    version: int
    name: str
    apply: UpgradeApply


DISCORD_TABLES = {
    "customer_discord_connections",
    "customer_discord_instance_bindings",
    "customer_discord_preferences",
    "customer_discord_oauth_states",
}

SERVER_UPDATE_TABLES = {
    "instance_update_policy",
    "instance_update_state",
    "instance_update_runs",
}

CONTENT_UPDATE_TABLES = {
    "content_update_policy",
    "content_update_state",
}

MAINTENANCE_TABLES = {
    "instance_maintenance_policy",
    "instance_maintenance_state",
    "instance_maintenance_runs",
}

CONTENT_CONTRACT_V2_COLUMNS = {
    "content_assignments": {
        "activation_state", "activation_order", "provenance_json", "metadata_json", "security_state"
    },
    "content_assignment_revisions": {
        "activation_state", "activation_order", "provenance_json", "metadata_json", "security_state"
    },
    "agent_content_state": {"security_state"},
}

# Compatibility bridge for installations created before the upgrade ledger
# existed. Once a database has baseline_upgrades, future releases progress by
# version number and no longer need historical checksum entries.
LEGACY_BASELINE_START_VERSION = {
    "1c5fbc4a59b4b42326ccbeaa6701aaa269f4b3841e654f5b94f2c7a9b8eb3fab": 0,
}


def _execute_script(backend: Any, connection: Any, sql: str) -> None:
    if backend.name == "sqlite":
        connection.executescript(sql)
        return
    if backend.name == "postgresql":
        connection.execute(sql)
        return
    if backend.name == "mysql":
        import mysql_engine

        mysql_engine._execute_script(connection, sql)
        return
    raise DatabaseMigrationError(f"unsupported baseline backend: {backend.name}")


def _execute(backend: Any, connection: Any, sql: str, params=()):
    if backend.name == "mysql":
        cursor = connection.cursor(dictionary=True)
        cursor.execute(sql, params)
        return cursor
    return connection.execute(sql, params)


def _row_value_ci(row: Mapping[str, Any], key: str) -> Any:
    """Read a row key case-insensitively across DB-API drivers."""
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        pass
    expected = key.lower()
    keys = getattr(row, "keys", None)
    if callable(keys):
        for candidate in keys():
            if str(candidate).lower() == expected:
                return row[candidate]
    raise KeyError(key)


def _table_names(backend: Any, connection: Any) -> set[str]:
    if backend.name == "postgresql":
        rows = connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
        ).fetchall()
    elif backend.name == "mysql":
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema=DATABASE()"
            )
            rows = cursor.fetchall()
        finally:
            cursor.close()
    else:
        rows = connection.execute(
            "SELECT name AS table_name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    return {str(_row_value_ci(row, "table_name")) for row in rows}


def _column_names(backend: Any, connection: Any, table: str) -> set[str]:
    if backend.name == "postgresql":
        rows = connection.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name=%s",
            (table,),
        ).fetchall()
    elif backend.name == "mysql":
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=DATABASE() AND table_name=%s",
                (table,),
            )
            rows = cursor.fetchall()
        finally:
            cursor.close()
    else:
        quoted = table.replace('"', '""')
        rows = connection.execute(f'PRAGMA table_info("{quoted}")').fetchall()
    key = "name" if backend.name == "sqlite" else "column_name"
    return {str(_row_value_ci(row, key)) for row in rows}


def _ledger_sql(backend_name: str) -> str:
    if backend_name == "postgresql":
        return """
CREATE TABLE IF NOT EXISTS baseline_upgrades (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""
    if backend_name == "mysql":
        return """
CREATE TABLE IF NOT EXISTS baseline_upgrades (
    version INTEGER PRIMARY KEY,
    name VARCHAR(191) NOT NULL UNIQUE,
    applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""
    return """
CREATE TABLE IF NOT EXISTS baseline_upgrades (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


def _ensure_ledger(backend: Any, connection: Any) -> None:
    _execute_script(backend, connection, _ledger_sql(backend.name))


def _insert_ledger(backend: Any, connection: Any, upgrade: BaselineUpgrade) -> None:
    if backend.name == "mysql":
        cursor = connection.cursor()
        try:
            cursor.execute(
                "INSERT INTO baseline_upgrades(version,name) VALUES (%s,%s)",
                (upgrade.version, upgrade.name),
            )
        finally:
            cursor.close()
    elif backend.name == "postgresql":
        connection.execute(
            "INSERT INTO baseline_upgrades(version,name) VALUES (%s,%s)",
            (upgrade.version, upgrade.name),
        )
    else:
        connection.execute(
            "INSERT INTO baseline_upgrades(version,name) VALUES (?,?)",
            (upgrade.version, upgrade.name),
        )


def _upgrade_discord(backend: Any, connection: Any) -> None:
    tables = _table_names(backend, connection)
    present = DISCORD_TABLES & tables
    if present and present != DISCORD_TABLES:
        missing = sorted(DISCORD_TABLES - present)
        raise DatabaseMigrationError(
            "partial Discord baseline upgrade; missing tables: " + ", ".join(missing)
        )
    if not present:
        _execute_script(backend, connection, discord_integration_ddl(backend.name))


def _upgrade_agent_public_network(backend: Any, connection: Any) -> None:
    if "agent_public_network_preconfiguration" in _table_names(backend, connection):
        return
    _execute_script(
        backend,
        connection,
        ensure_agent_public_network_schema("", backend.name),
    )


def _upgrade_activity_audit(backend: Any, connection: Any) -> None:
    if "activity_audit" in _table_names(backend, connection):
        return
    _execute_script(backend, connection, activity_audit_ddl(backend.name))


def _upgrade_resolved_alert_history_detach(backend: Any, connection: Any) -> None:
    ddl = alert_scope_history_ddl(backend.name)
    if ddl:
        _execute_script(backend, connection, ddl)


def _constraint_contains_note(backend: Any, connection: Any) -> bool:
    if backend.name == "postgresql":
        row = connection.execute(
            "SELECT pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid='public.alert_events'::regclass "
            "AND conname='alert_events_action_check'"
        ).fetchone()
        return bool(row and "NOTE" in str(row["definition"]).upper())
    if backend.name == "mysql":
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT CHECK_CLAUSE AS definition "
                "FROM information_schema.CHECK_CONSTRAINTS "
                "WHERE CONSTRAINT_SCHEMA=DATABASE() "
                "AND CONSTRAINT_NAME='chk_alert_events_action'"
            )
            row = cursor.fetchone()
        finally:
            cursor.close()
        return bool(row and "NOTE" in str(row["definition"]).upper())
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='alert_events'"
    ).fetchone()
    return bool(row and "NOTE" in str(row["sql"]).upper())


def _mysql_is_mariadb(connection: Any) -> bool:
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute("SELECT VERSION() AS version")
        row = cursor.fetchone()
    finally:
        cursor.close()
    return bool(row and "mariadb" in str(row["version"]).lower())


def _upgrade_alert_events_note_sqlite(connection: Any) -> None:
    if "alert_events__note_upgrade_new" in {
        str(row["name"])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }:
        raise DatabaseMigrationError(
            "stale alert_events__note_upgrade_new table blocks NOTE action upgrade"
        )

    objects = connection.execute(
        "SELECT type,name,sql FROM sqlite_master "
        "WHERE tbl_name='alert_events' "
        "AND type IN ('index','trigger') "
        "AND sql IS NOT NULL ORDER BY type,name"
    ).fetchall()

    connection.execute(
        """
CREATE TABLE alert_events__note_upgrade_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (
        action IN ('OPEN','REOPEN','ESCALATE','ACK','RESOLVE','SUPPRESS','NOTE')
    ),
    level TEXT NOT NULL CHECK (level IN ('INFO','WARNING','CRITICAL')),
    old_state TEXT,
    new_state TEXT NOT NULL CHECK (
        new_state IN ('OPEN','ACKNOWLEDGED','RESOLVED','SUPPRESSED')
    ),
    message TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (
        strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
    ),
    FOREIGN KEY (alert_id) REFERENCES alerts(id) ON DELETE CASCADE
)
"""
    )
    connection.execute(
        "INSERT INTO alert_events__note_upgrade_new("
        "id,alert_id,action,level,old_state,new_state,message,created_at"
        ") SELECT id,alert_id,action,level,old_state,new_state,message,created_at "
        "FROM alert_events"
    )
    connection.execute("DROP TABLE alert_events")
    connection.execute(
        "ALTER TABLE alert_events__note_upgrade_new RENAME TO alert_events"
    )
    for row in objects:
        connection.execute(str(row["sql"]))


def _upgrade_alert_events_note_action(backend: Any, connection: Any) -> None:
    if "alert_events" not in _table_names(backend, connection):
        raise DatabaseMigrationError("alert_events table is missing")
    if _constraint_contains_note(backend, connection):
        return

    expression = action_check_expression()
    if backend.name == "postgresql":
        connection.execute(
            "ALTER TABLE public.alert_events "
            "DROP CONSTRAINT IF EXISTS alert_events_action_check"
        )
        connection.execute(
            "ALTER TABLE public.alert_events "
            "ADD CONSTRAINT alert_events_action_check CHECK (" + expression + ")"
        )
        return

    if backend.name == "mysql":
        cursor = connection.cursor()
        try:
            if _mysql_is_mariadb(connection):
                cursor.execute(
                    "ALTER TABLE alert_events DROP CONSTRAINT chk_alert_events_action"
                )
            else:
                cursor.execute(
                    "ALTER TABLE alert_events DROP CHECK chk_alert_events_action"
                )
            cursor.execute(
                "ALTER TABLE alert_events "
                "ADD CONSTRAINT chk_alert_events_action CHECK (" + expression + ")"
            )
        finally:
            cursor.close()
        return

    if backend.name == "sqlite":
        _upgrade_alert_events_note_sqlite(connection)
        return

    raise DatabaseMigrationError(f"unsupported baseline backend: {backend.name}")


def _upgrade_server_update_schema(backend: Any, connection: Any) -> None:
    tables = _table_names(backend, connection)
    present = SERVER_UPDATE_TABLES & tables
    if present == SERVER_UPDATE_TABLES:
        return
    if present:
        missing = sorted(SERVER_UPDATE_TABLES - present)
        raise DatabaseMigrationError(
            "partial universal server update baseline upgrade; missing tables: "
            + ", ".join(missing)
        )
    _execute_script(backend, connection, server_update_ddl(backend.name))


def _upgrade_content_update_schema(backend: Any, connection: Any) -> None:
    tables = _table_names(backend, connection)
    present = CONTENT_UPDATE_TABLES & tables
    if present == CONTENT_UPDATE_TABLES:
        return
    if present:
        missing = sorted(CONTENT_UPDATE_TABLES - present)
        raise DatabaseMigrationError(
            "partial universal content update baseline upgrade; missing tables: "
            + ", ".join(missing)
        )
    _execute_script(backend, connection, content_update_ddl(backend.name))
    missing = sorted(CONTENT_UPDATE_TABLES - _table_names(backend, connection))
    if missing:
        raise DatabaseMigrationError(
            "universal content update baseline upgrade incomplete; missing tables: "
            + ", ".join(missing)
        )


def _upgrade_maintenance_schema(backend: Any, connection: Any) -> None:
    tables = _table_names(backend, connection)
    present = MAINTENANCE_TABLES & tables
    if present == MAINTENANCE_TABLES:
        return
    if present:
        missing = sorted(MAINTENANCE_TABLES - present)
        raise DatabaseMigrationError(
            "partial maintenance baseline upgrade; missing tables: "
            + ", ".join(missing)
        )
    _execute_script(backend, connection, maintenance_ddl(backend.name))
    missing = sorted(MAINTENANCE_TABLES - _table_names(backend, connection))
    if missing:
        raise DatabaseMigrationError(
            "maintenance baseline upgrade incomplete; missing tables: "
            + ", ".join(missing)
        )


def _upgrade_backup_job_retry_identity(backend: Any, connection: Any) -> None:
    """Make backup_id an artifact reference, not a unique job identity.

    command_id uniquely identifies each create/restore/delete operation. A failed
    restore must therefore be retryable with a new command_id while preserving
    the same backup_id and the previous failed job as audit history.
    """
    if "backup_jobs" not in _table_names(backend, connection):
        raise DatabaseMigrationError("backup_jobs table is missing")

    if backend.name == "sqlite":
        indexes = connection.execute(
            "PRAGMA index_list('backup_jobs')"
        ).fetchall()
        normal_backup_index = False
        for row in indexes:
            name = str(row["name"])
            quoted = name.replace('"', '""')
            columns = tuple(
                str(item["name"])
                for item in connection.execute(
                    f'PRAGMA index_info("{quoted}")'
                ).fetchall()
            )
            if columns != ("backup_id",):
                if name == "idx_backup_jobs_backup_id":
                    raise DatabaseMigrationError(
                        "idx_backup_jobs_backup_id exists with incompatible columns"
                    )
                continue
            if int(row["unique"] or 0):
                if name.startswith("sqlite_autoindex_"):
                    raise DatabaseMigrationError(
                        "backup_id unique constraint requires manual SQLite table repair"
                    )
                connection.execute(f'DROP INDEX "{quoted}"')
                continue
            normal_backup_index = True
        if not normal_backup_index:
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_backup_jobs_backup_id "
                "ON backup_jobs(backup_id)"
            )
        return

    if backend.name == "postgresql":
        rows = connection.execute(
            "SELECT c.conname, "
            "array_agg(a.attname ORDER BY k.ordinality) AS columns "
            "FROM pg_constraint c "
            "JOIN LATERAL unnest(c.conkey) WITH ORDINALITY "
            "AS k(attnum, ordinality) ON TRUE "
            "JOIN pg_attribute a ON a.attrelid=c.conrelid "
            "AND a.attnum=k.attnum "
            "WHERE c.conrelid='public.backup_jobs'::regclass "
            "AND c.contype='u' GROUP BY c.conname"
        ).fetchall()
        for row in rows:
            columns = tuple(row["columns"] or ())
            if columns != ("backup_id",):
                continue
            name = str(row["conname"])
            quoted = name.replace('"', '""')
            connection.execute(
                f'ALTER TABLE public.backup_jobs DROP CONSTRAINT "{quoted}"'
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_backup_jobs_backup_id "
            "ON public.backup_jobs(backup_id)"
        )
        return

    if backend.name == "mysql":
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT INDEX_NAME AS index_name, NON_UNIQUE AS non_unique, "
                "GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX SEPARATOR ',') "
                "AS columns_csv FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='backup_jobs' "
                "GROUP BY INDEX_NAME, NON_UNIQUE"
            )
            indexes = cursor.fetchall()
        finally:
            cursor.close()

        normal_backup_index = False
        for row in indexes:
            name = str(row.get("index_name") or "")
            columns = tuple(
                item.strip()
                for item in str(row.get("columns_csv") or "").split(",")
                if item.strip()
            )
            non_unique = int(row.get("non_unique") or 0)
            if columns != ("backup_id",):
                if name == "idx_backup_jobs_backup_id":
                    raise DatabaseMigrationError(
                        "idx_backup_jobs_backup_id exists with incompatible columns"
                    )
                continue
            if non_unique:
                normal_backup_index = True
                continue
            if name == "PRIMARY":
                raise DatabaseMigrationError(
                    "backup_id unexpectedly participates in the primary key"
                )
            quoted = name.replace("`", "``")
            drop = connection.cursor()
            try:
                drop.execute(f"ALTER TABLE backup_jobs DROP INDEX `{quoted}`")
            finally:
                drop.close()

        if not normal_backup_index:
            create = connection.cursor()
            try:
                create.execute(
                    "CREATE INDEX idx_backup_jobs_backup_id ON backup_jobs(backup_id)"
                )
            finally:
                create.close()
        return

    raise DatabaseMigrationError(f"unsupported baseline backend: {backend.name}")


def _upgrade_content_contract_v2(backend: Any, connection: Any) -> None:
    tables = _table_names(backend, connection)
    required_tables = set(CONTENT_CONTRACT_V2_COLUMNS)
    missing_tables = sorted(required_tables - tables)
    if missing_tables:
        raise DatabaseMigrationError(
            "Universal Content Contract v2 baseline upgrade missing tables: "
            + ", ".join(missing_tables)
        )

    present: set[tuple[str, str]] = set()
    expected: set[tuple[str, str]] = set()
    for table, required_columns in CONTENT_CONTRACT_V2_COLUMNS.items():
        columns = _column_names(backend, connection, table)
        expected.update((table, column) for column in required_columns)
        present.update((table, column) for column in required_columns if column in columns)

    if present == expected:
        return
    if present:
        missing = sorted(f"{table}.{column}" for table, column in expected - present)
        raise DatabaseMigrationError(
            "partial Universal Content Contract v2 baseline upgrade; missing columns: "
            + ", ".join(missing)
        )

    ddl = content_contract_v2_ddl(backend.name)
    if backend.name == "mysql":
        # LONGTEXT defaults are not portable across supported MySQL/MariaDB
        # versions. Add nullable JSON text columns first, backfill historical
        # rows, then make them NOT NULL to match the consolidated baseline.
        ddl = ddl.replace(
            "provenance_json LONGTEXT NOT NULL;", "provenance_json LONGTEXT NULL;"
        ).replace(
            "metadata_json LONGTEXT NOT NULL;", "metadata_json LONGTEXT NULL;"
        )
    _execute_script(backend, connection, ddl)

    if backend.name == "mysql":
        cursor = connection.cursor()
        try:
            for table in ("content_assignments", "content_assignment_revisions"):
                cursor.execute(
                    f"UPDATE {table} SET provenance_json='{{}}' WHERE provenance_json IS NULL"
                )
                cursor.execute(
                    f"UPDATE {table} SET metadata_json='{{}}' WHERE metadata_json IS NULL"
                )
                cursor.execute(
                    f"ALTER TABLE {table} MODIFY COLUMN provenance_json LONGTEXT NOT NULL"
                )
                cursor.execute(
                    f"ALTER TABLE {table} MODIFY COLUMN metadata_json LONGTEXT NOT NULL"
                )
        finally:
            cursor.close()

    missing_after: list[str] = []
    for table, required_columns in CONTENT_CONTRACT_V2_COLUMNS.items():
        columns = _column_names(backend, connection, table)
        missing_after.extend(
            f"{table}.{column}" for column in required_columns if column not in columns
        )
    if missing_after:
        raise DatabaseMigrationError(
            "Universal Content Contract v2 baseline upgrade incomplete; missing columns: "
            + ", ".join(sorted(missing_after))
        )


def _upgrade_content_bundle_schema(backend: Any, connection: Any) -> None:
    required = {"content_bundles", "content_bundle_revisions"}
    tables = _table_names(backend, connection)
    present = required & tables
    if present == required:
        return
    if present:
        raise DatabaseMigrationError(
            "partial Universal Content Bundle baseline upgrade; missing tables: "
            + ", ".join(sorted(required - present))
        )
    _execute_script(backend, connection, content_bundle_ddl(backend.name))
    missing = sorted(required - _table_names(backend, connection))
    if missing:
        raise DatabaseMigrationError(
            "Universal Content Bundle baseline upgrade incomplete; missing tables: "
            + ", ".join(missing)
        )


def _upgrade_datacenter_geography(backend: Any, connection: Any) -> None:
    """Add descriptive geographic metadata without inferring operator data."""
    if "datacenters" not in _table_names(backend, connection):
        raise DatabaseMigrationError("datacenters table is missing")

    required = {
        "country_name": "VARCHAR(191)" if backend.name == "mysql" else "TEXT",
        "state_code": "VARCHAR(32)" if backend.name == "mysql" else "TEXT",
        "state_name": "VARCHAR(191)" if backend.name == "mysql" else "TEXT",
    }
    existing = _column_names(backend, connection, "datacenters")
    for column, sql_type in required.items():
        if column in existing:
            continue
        _execute_script(
            backend,
            connection,
            f"ALTER TABLE datacenters ADD COLUMN {column} {sql_type};",
        )

    missing = sorted(set(required) - _column_names(backend, connection, "datacenters"))
    if missing:
        raise DatabaseMigrationError(
            "datacenter geography baseline upgrade incomplete; missing columns: "
            + ", ".join(missing)
        )


def _upgrade_yarax_admin_operations(backend: Any, connection: Any) -> None:
    """Add the YARA-X administrative operation queue to existing Baseline v2 databases."""
    if "yarax_admin_operations" in _table_names(backend, connection):
        return
    if "agents" not in _table_names(backend, connection):
        raise DatabaseMigrationError("agents table is missing")

    if backend.name == "mysql":
        ddl = """
CREATE TABLE yarax_admin_operations (
    operation_id VARCHAR(191) PRIMARY KEY,
    agent_id VARCHAR(191) NOT NULL,
    action VARCHAR(64) NOT NULL,
    instance_id VARCHAR(191),
    content_id VARCHAR(191),
    status VARCHAR(32) NOT NULL DEFAULT 'queued',
    requested_by VARCHAR(191),
    payload_json LONGTEXT NOT NULL,
    result_json LONGTEXT,
    last_error LONGTEXT,
    created_at VARCHAR(64) NOT NULL,
    delivered_at VARCHAR(64),
    completed_at VARCHAR(64),
    updated_at VARCHAR(64) NOT NULL,
    CONSTRAINT fk_yarax_admin_operations_agent
        FOREIGN KEY(agent_id) REFERENCES agents(id) ON DELETE CASCADE
);
CREATE INDEX idx_yarax_admin_operations_agent_status
    ON yarax_admin_operations(agent_id,status,created_at);
CREATE INDEX idx_yarax_admin_operations_created
    ON yarax_admin_operations(created_at);
"""
    elif backend.name == "postgresql":
        ddl = """
CREATE TABLE yarax_admin_operations (
    operation_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    action TEXT NOT NULL,
    instance_id TEXT,
    content_id TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    requested_by TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_yarax_admin_operations_agent_status
    ON yarax_admin_operations(agent_id,status,created_at);
CREATE INDEX idx_yarax_admin_operations_created
    ON yarax_admin_operations(created_at);
"""
    elif backend.name == "sqlite":
        ddl = """
CREATE TABLE yarax_admin_operations (
    operation_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    action TEXT NOT NULL,
    instance_id TEXT,
    content_id TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    requested_by TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(agent_id) REFERENCES agents(id) ON DELETE CASCADE
);
CREATE INDEX idx_yarax_admin_operations_agent_status
    ON yarax_admin_operations(agent_id,status,created_at);
CREATE INDEX idx_yarax_admin_operations_created
    ON yarax_admin_operations(created_at);
"""
    else:
        raise DatabaseMigrationError(f"unsupported baseline backend: {backend.name}")

    _execute_script(backend, connection, ddl)
    if "yarax_admin_operations" not in _table_names(backend, connection):
        raise DatabaseMigrationError(
            "YARA-X administrative operation baseline upgrade incomplete"
        )


def _upgrade_dayz_native_restart_commands(backend: Any, connection: Any) -> None:
    """Historical v15 compatibility for databases that predate the generic queue."""
    tables = _table_names(backend, connection)
    if "dayz_native_restart_commands" in tables or "native_restart_commands" in tables:
        return
    _execute_script(backend, connection, dayz_native_restart_ddl(backend.name))
    if "dayz_native_restart_commands" not in _table_names(backend, connection):
        raise DatabaseMigrationError(
            "DayZ native restart command baseline upgrade incomplete"
        )


def _upgrade_generic_native_restart_commands(backend: Any, connection: Any) -> None:
    """Move game-specific native restart state into the shared command queue."""
    tables = _table_names(backend, connection)
    if "native_restart_commands" not in tables:
        _execute_script(backend, connection, native_restart_ddl(backend.name))
    if "native_restart_commands" not in _table_names(backend, connection):
        raise DatabaseMigrationError("generic native restart baseline upgrade incomplete")

    if "dayz_native_restart_commands" not in _table_names(backend, connection):
        return

    result = _execute(
        backend,
        connection,
        "SELECT legacy.*, instances.game_id AS game_id, instances.runtime_id AS runtime_id "
        "FROM dayz_native_restart_commands legacy "
        "LEFT JOIN instances ON instances.id=legacy.instance_id "
        "ORDER BY legacy.created_at",
    )
    try:
        rows = result.fetchall()
    finally:
        try:
            result.close()
        except Exception:
            pass

    ph = "%s" if backend.name in {"postgresql", "mysql"} else "?"
    payload_json = '{"schema_version":1,"kind":"CapivaraDayZNativeRestart"}'
    for row in rows:
        command_id = str(_row_value_ci(row, "command_id"))
        existing = _execute(
            backend,
            connection,
            f"SELECT command_id FROM native_restart_commands WHERE command_id={ph}",
            (command_id,),
        )
        try:
            if existing.fetchone() is not None:
                continue
        finally:
            try:
                existing.close()
            except Exception:
                pass
        values = (
            command_id,
            _row_value_ci(row, "agent_id"),
            _row_value_ci(row, "instance_id"),
            str(_row_value_ci(row, "game_id") or "dayz").strip().lower() or "dayz",
            _row_value_ci(row, "runtime_id"),
            "dayz-shutdown-messages",
            _row_value_ci(row, "due_at"),
            _row_value_ci(row, "status"),
            _row_value_ci(row, "requested_by"),
            payload_json,
            _row_value_ci(row, "result_json"),
            _row_value_ci(row, "last_error"),
            _row_value_ci(row, "created_at"),
            _row_value_ci(row, "delivered_at"),
            _row_value_ci(row, "completed_at"),
            _row_value_ci(row, "updated_at"),
        )
        inserted = _execute(
            backend,
            connection,
            "INSERT INTO native_restart_commands("
            "command_id,agent_id,instance_id,game_id,runtime_id,strategy,due_at,status,"
            "requested_by,payload_json,result_json,last_error,created_at,delivered_at,"
            "completed_at,updated_at"
            f") VALUES ({','.join([ph] * 16)})",
            values,
        )
        try:
            inserted.close()
        except Exception:
            pass

    _execute_script(backend, connection, "DROP TABLE dayz_native_restart_commands;")
    if "dayz_native_restart_commands" in _table_names(backend, connection):
        raise DatabaseMigrationError("legacy DayZ native restart table was not retired")


def _upgrade_database_intelligence(backend: Any, connection: Any) -> None:
    """Add compact daily database intelligence snapshots for DB1-DB6."""
    if "database_metrics_daily" not in _table_names(backend, connection):
        _execute_script(backend, connection, database_intelligence_ddl(backend.name))
    if "database_metrics_daily" not in _table_names(backend, connection):
        raise DatabaseMigrationError("database intelligence baseline upgrade incomplete")


def _upgrade_operation_diagnostics(backend: Any, connection: Any) -> None:
    """Persist sanitized Agent operation diagnostics and attach them to alerts."""
    tables = _table_names(backend, connection)
    if "operation_diagnostics" not in tables:
        _execute_script(backend, connection, operation_diagnostics_ddl(backend.name))
    if "operation_diagnostics" not in _table_names(backend, connection):
        raise DatabaseMigrationError("operation diagnostics baseline upgrade incomplete")
    if "alerts" not in _table_names(backend, connection):
        raise DatabaseMigrationError("alerts table is missing")
    if "diagnostic_id" not in _column_names(backend, connection, "alerts"):
        sql_type = "VARCHAR(191)" if backend.name == "mysql" else "TEXT"
        _execute_script(backend, connection, f"ALTER TABLE alerts ADD COLUMN diagnostic_id {sql_type};")
    if "diagnostic_id" not in _column_names(backend, connection, "alerts"):
        raise DatabaseMigrationError("alerts diagnostic_id baseline upgrade incomplete")


def _upgrade_alert_customer_identity(backend: Any, connection: Any) -> None:
    """Attach Customer health incidents to a valid controller-scoped alert."""
    if "alerts" not in _table_names(backend, connection):
        raise DatabaseMigrationError("alerts table is missing")
    if "customer_id" not in _column_names(backend, connection, "alerts"):
        sql_type = "BIGINT" if backend.name in {"postgresql", "mysql"} else "INTEGER"
        _execute_script(backend, connection, f"ALTER TABLE alerts ADD COLUMN customer_id {sql_type};")
    if "customer_id" not in _column_names(backend, connection, "alerts"):
        raise DatabaseMigrationError("alerts customer_id baseline upgrade incomplete")


_MINECRAFT_MODIFIED_ONLY_RUNTIMES = {
    "minecraft.java.paper",
    "minecraft.java.purpur",
    "minecraft.java.folia",
    "minecraft.java.fabric",
    "minecraft.java.forge",
    "minecraft.java.neoforge",
    "minecraft.java.quilt",
    "minecraft.java.spongevanilla",
    "minecraft.java.arclight",
    "minecraft.java.youer",
}

_MINECRAFT_MODIFIED_ENTITLEMENTS = {
    "mods": True,
    "plugins": True,
    "workshop": True,
    "external_upload": True,
    "custom_runtime": False,
}


def _upgrade_legacy_minecraft_contract_products(backend: Any, connection: Any) -> None:
    """Repair only legacy implicit Minecraft contracts already using modified runtimes.

    Contracts that explicitly declare product_variant or content_mode are never
    changed. This preserves an administrator's explicit commercial choice while
    repairing contracts created before the product selector existed.
    """
    required = {"service_contracts", "instance_contracts", "instances"}
    if not required.issubset(_table_names(backend, connection)):
        return

    result = _execute(
        backend,
        connection,
        "SELECT c.id AS contract_id,c.metadata_json AS metadata_json,"
        "i.runtime_id AS runtime_id "
        "FROM service_contracts c "
        "JOIN instance_contracts ic ON ic.contract_id=c.id "
        "JOIN instances i ON i.id=ic.instance_id "
        "WHERE LOWER(c.game_id)='minecraft' "
        "ORDER BY c.id,i.id",
    )
    try:
        rows = result.fetchall()
    finally:
        try:
            result.close()
        except Exception:
            pass

    contracts: dict[str, dict[str, Any]] = {}
    for row in rows:
        contract_id = str(_row_value_ci(row, "contract_id") or "").strip()
        runtime_id = str(_row_value_ci(row, "runtime_id") or "").strip()
        if not contract_id or not runtime_id:
            continue
        entry = contracts.setdefault(
            contract_id,
            {
                "metadata_json": _row_value_ci(row, "metadata_json"),
                "runtime_ids": set(),
            },
        )
        entry["runtime_ids"].add(runtime_id)

    ph = "%s" if backend.name in {"postgresql", "mysql"} else "?"
    for contract_id, entry in contracts.items():
        raw_metadata = entry.get("metadata_json")
        try:
            metadata = json.loads(raw_metadata or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}

        explicit_variant = str(metadata.get("product_variant") or "").strip().lower()
        explicit_mode = str(metadata.get("content_mode") or "").strip().lower()
        if explicit_variant or explicit_mode:
            continue

        runtime_ids = {
            str(value).strip()
            for value in entry.get("runtime_ids") or set()
            if str(value).strip()
        }
        if not (runtime_ids & _MINECRAFT_MODIFIED_ONLY_RUNTIMES):
            continue

        metadata["product_variant"] = "modified"
        metadata["content_mode"] = "modified"
        entitlements = metadata.get("entitlements")
        if not isinstance(entitlements, dict):
            entitlements = {}
        entitlements.update(_MINECRAFT_MODIFIED_ENTITLEMENTS)
        metadata["entitlements"] = entitlements
        encoded = json.dumps(
            metadata,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        updated = _execute(
            backend,
            connection,
            f"UPDATE service_contracts SET metadata_json={ph} WHERE id={ph}",
            (encoded, contract_id),
        )
        try:
            updated.close()
        except Exception:
            pass


def _upgrade_dayz_management(backend: Any, connection: Any) -> None:
    """Add queued DayZ map discovery/change and scheduled wipe operations."""
    if "dayz_operations" in _table_names(backend, connection):
        return
    _execute_script(backend, connection, dayz_management_ddl(backend.name))
    if "dayz_operations" not in _table_names(backend, connection):
        raise DatabaseMigrationError("DayZ management baseline upgrade incomplete")



def _upgrade_instance_evidence_parameters(backend: Any, connection: Any) -> None:
    """Upgrade evidence command parameters without weakening unknown constraints.

    SQLite legacy CHECK tables require an isolated transaction so foreign keys
    can be disabled before the table swap and restored after commit.
    """
    import re

    table = "agent_instance_commands"
    if table not in _table_names(backend, connection):
        raise DatabaseMigrationError("agent_instance_commands table is missing")
    if backend.name == "sqlite":
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        definition = str(row[0] or "") if row else ""
        old_check = "CHECK (action IN ('status','doctor','start','stop','restart','remove'))"
        # An existing evidence literal is not proof that its CHECK allows
        # evidence: a second predicate may still prohibit the new action.
        if "CHECK" in definition.upper() and "systemd_lifecycle_evidence" in definition:
            expected = (
                "CHECK (action IN ('status','doctor','save','start','stop',"
                "'restart','remove','systemd_lifecycle_evidence'))"
            )
            known_status_check = (
                "CHECK (status IN ('queued','delivered','completed','failed'))"
            )
            # The canonical table also has an independent status CHECK.
            # Allow only that known extra predicate; fail closed for any
            # other CHECK, including a second predicate on action.
            if definition.count(expected) != 1:
                raise DatabaseMigrationError("unknown SQLite evidence action constraint")
            remaining = definition.replace(expected, "", 1)
            remaining = remaining.replace(known_status_check, "", 1)
            if re.search(r"\bCHECK\b", remaining, flags=re.IGNORECASE):
                raise DatabaseMigrationError("unknown SQLite evidence action constraint")
        if "CHECK" in definition.upper() and "systemd_lifecycle_evidence" not in definition:
            if old_check not in definition:
                raise DatabaseMigrationError("unknown SQLite command action constraint")
            if connection.in_transaction:
                raise DatabaseMigrationError(
                    "SQLite evidence table rebuild requires a separate transaction"
                )
            if connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                (table,),
            ).fetchone()[0]:
                raise DatabaseMigrationError("SQLite command triggers require manual review")
            indexes = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND tbl_name=? AND sql IS NOT NULL", (table,)
            ).fetchall()
            original_fk = connection.execute("PRAGMA foreign_keys").fetchone()[0]
            new_definition = definition.replace(
                old_check,
                "CHECK (action IN ('status','doctor','save','start','stop',"
                "'restart','remove','systemd_lifecycle_evidence'))",
                1,
            )
            new_definition, count = re.subn(
                r'^(CREATE\s+TABLE\s+)(?:"agent_instance_commands"|agent_instance_commands)',
                r'\1"agent_instance_commands_v22_new"',
                new_definition,
                count=1,
                flags=re.IGNORECASE,
            )
            if count != 1:
                raise DatabaseMigrationError("unsupported SQLite command table DDL")
            columns = [row[1] for row in connection.execute(
                "PRAGMA table_info(agent_instance_commands)"
            )]
            if "parameters_json" not in columns:
                new_definition = new_definition.rstrip()
                if not new_definition.endswith(")"):
                    raise DatabaseMigrationError("unsupported SQLite command table layout")
                # SQLite requires columns before table-level FOREIGN KEY,
                # UNIQUE and CHECK constraints. Insert the new column ahead
                # of the first table constraint rather than after it.
                constraint = re.search(
                    r",\s*(?=(?:CONSTRAINT\s+[^\s]+\s+)?"
                    r"(?:FOREIGN\s+KEY|PRIMARY\s+KEY|UNIQUE\s*\(|CHECK\s*\())",
                    new_definition,
                    flags=re.IGNORECASE,
                )
                if constraint:
                    at = constraint.start()
                    new_definition = (
                        new_definition[:at] + ", parameters_json TEXT"
                        + new_definition[at:]
                    )
                else:
                    new_definition = new_definition[:-1] + ", parameters_json TEXT)"
            quoted = ",".join('"' + name.replace('"', '""') + '"' for name in columns)
            try:
                if original_fk:
                    connection.execute("PRAGMA foreign_keys=OFF")
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(new_definition)
                connection.execute(
                    f'INSERT INTO "agent_instance_commands_v22_new" ({quoted}) '
                    f'SELECT {quoted} FROM "agent_instance_commands"'
                )
                connection.execute('DROP TABLE "agent_instance_commands"')
                connection.execute(
                    'ALTER TABLE "agent_instance_commands_v22_new" '
                    'RENAME TO "agent_instance_commands"'
                )
                for index in indexes:
                    connection.execute(index[0])
                violations = connection.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseMigrationError("SQLite evidence rebuild foreign key violations")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                if original_fk:
                    connection.execute("PRAGMA foreign_keys=ON")
            return
    if backend.name == "postgresql":
        # PostgreSQL installations can retain the original action CHECK even
        # after adding parameters_json. Replace only the recognized legacy
        # allowlist; unknown policies require explicit operator review.
        constraints = connection.execute(
            "SELECT conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid = 'public.agent_instance_commands'::regclass "
            "AND contype = 'c'"
        ).fetchall()
        legacy_actions = {"status", "doctor", "start", "stop", "restart", "remove"}
        supported_actions = legacy_actions | {"save", "systemd_lifecycle_evidence"}
        action_constraints = []
        for constraint in constraints:
            definition = str(constraint["definition"])
            # Do not infer allowlist compatibility from the presence of
            # action names alone: a compound CHECK may prohibit evidence.
            if not re.search(r"\baction\b", definition, re.IGNORECASE):
                continue
            without_literals = re.sub(r"'(?:''|[^'])*'", "''", definition)
            if re.search(r"\b(?:AND|OR|NOT)\b", without_literals, re.IGNORECASE):
                raise DatabaseMigrationError(
                    "compound PostgreSQL command action constraint requires review"
                )
            found = set(re.findall(r"'([a-z_]+)'(?:::character varying|::text)?", definition))
            if "systemd_lifecycle_evidence" in found:
                if not supported_actions.issubset(found):
                    raise DatabaseMigrationError("incomplete PostgreSQL evidence action constraint")
                continue
            if found != legacy_actions and found != legacy_actions | {"save"}:
                raise DatabaseMigrationError("unknown PostgreSQL command action constraint")
            action_constraints.append(str(constraint["conname"]))
        if len(action_constraints) > 1:
            raise DatabaseMigrationError("multiple legacy PostgreSQL action constraints")
        for name in action_constraints:
            quoted_name = '"' + name.replace('"', '""') + '"'
            connection.execute(
                f"ALTER TABLE {table} DROP CONSTRAINT {quoted_name}"
            )
        if action_constraints:
            connection.execute(
                f"ALTER TABLE {table} ADD CONSTRAINT "
                "agent_instance_commands_action_evidence_check "
                "CHECK (action IN ('status','doctor','save','start','stop',"
                "'restart','remove','systemd_lifecycle_evidence'))"
            )
        # Preserve existing TEXT action columns; widen legacy VARCHAR columns.
        action_column = connection.execute(
            "SELECT data_type, character_maximum_length "
            "FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name=%s AND column_name='action'",
            (table,),
        ).fetchone()
        if action_column is None:
            raise DatabaseMigrationError("PostgreSQL evidence action column is missing")
        action_type = str(action_column["data_type"]).lower()
        if action_type not in ("character varying", "character", "text"):
            raise DatabaseMigrationError("unsupported PostgreSQL evidence action column type")
        if action_type in ("character varying", "character"):
            length = action_column["character_maximum_length"]
            # PostgreSQL VARCHAR without a declared limit reports NULL;
            # unlike CHAR(n), this is an unbounded, valid text column.
            if length is None and action_type == "character":
                raise DatabaseMigrationError("PostgreSQL evidence action width is unknown")
            if length is not None and int(length) < len("systemd_lifecycle_evidence"):
                connection.execute(
                    f"ALTER TABLE {table} ALTER COLUMN action TYPE TEXT"
                )
    if backend.name == "mysql":
        # Do not silently record v22 as applied on installations whose
        # action column cannot store the evidence action. MySQL DDL can
        # auto-commit, so validate this before any schema modifications.
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(
                "SELECT DATA_TYPE AS data_type, CHARACTER_MAXIMUM_LENGTH AS max_length "
                "FROM information_schema.columns "
                "WHERE table_schema=DATABASE() AND table_name=%s AND column_name='action'",
                (table,),
            )
            action_column = cursor.fetchone()
            cursor.execute(
                "SELECT tc.CONSTRAINT_NAME AS constraint_name, "
                "cc.CHECK_CLAUSE AS check_clause "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.check_constraints cc "
                "ON cc.CONSTRAINT_SCHEMA=tc.CONSTRAINT_SCHEMA "
                "AND cc.CONSTRAINT_NAME=tc.CONSTRAINT_NAME "
                "WHERE tc.TABLE_SCHEMA=DATABASE() AND tc.TABLE_NAME=%s "
                "AND tc.CONSTRAINT_TYPE='CHECK'",
                (table,),
            )
            checks = cursor.fetchall()
        finally:
            cursor.close()
        if action_column is None:
            raise DatabaseMigrationError("MySQL evidence action column is missing")
        action_type = str(action_column["data_type"]).lower()
        # A NULL maximum length on a non-text type does not mean unlimited
        # capacity. Reject unsupported types before assessing their width.
        if action_type == "enum":
            raise DatabaseMigrationError(
                "MySQL evidence action ENUM requires a reviewed migration"
            )
        if action_type not in (
            "varchar", "char", "text", "tinytext", "mediumtext", "longtext"
        ):
            raise DatabaseMigrationError(
                "unsupported MySQL evidence action column type"
            )
        max_length = action_column["max_length"]
        if action_type in ("varchar", "char") and max_length is None:
            raise DatabaseMigrationError("MySQL evidence action width is unknown")
        needs_action_widening = (
            action_type in ("varchar", "char")
            and int(max_length) < len("systemd_lifecycle_evidence")
        )
        action_checks = [
            row for row in checks
            if re.search(r"\baction\b", str(row["check_clause"]), re.IGNORECASE)
        ]
        # Only replace the exact legacy DSM allowlist. MySQL/MariaDB may
        # add quoting and parentheses when exposing CHECK_CLAUSE.
        legacy_actions = ("status", "doctor", "start", "stop", "restart", "remove")
        supported_actions = legacy_actions + ("systemd_lifecycle_evidence",)

        def check_actions(clause):
            value = re.sub(r"[`\s]", "", str(clause)).lower()
            value = value.replace("\\'", "'")
            value = re.sub(r"_utf8mb4(?=')", "", value)
            while value.startswith("(") and value.endswith(")"):
                value = value[1:-1]
            match = re.fullmatch(r"actionin\((.*)\)", value)
            if not match:
                return None
            action_values = match.group(1)
            while action_values.startswith("(") and action_values.endswith(")"):
                action_values = action_values[1:-1]
            tokens = action_values.split(",")
            if not all(re.fullmatch(r"'[a-z_]+?'", token) for token in tokens):
                return None
            return tuple(token[1:-1] for token in tokens)

        legacy_checks = []
        for row in action_checks:
            actions = check_actions(row["check_clause"])
            normalized_clause = re.sub(r"[`\s]", "", str(row["check_clause"])).lower()
            normalized_clause = normalized_clause.replace("\\'", "'")
            normalized_clause = re.sub(r"_utf8mb4(?=')", "", normalized_clause)
            name = str(row["constraint_name"])
            if (
                actions not in (legacy_actions, supported_actions)
                or not re.fullmatch(r"chk_agent_instance_commands_(?:v3_)?action", name)
            ):
                raise DatabaseMigrationError(
                    "MySQL action CHECK requires explicit review before v22: "
                    f"{name}={str(row['check_clause'])[:500]}; parsed={actions!r}; "
                    f"normalized={normalized_clause!r}"
                )
            if actions == legacy_actions:
                legacy_checks.append(name)
        if len(action_checks) > 1:
            raise DatabaseMigrationError(
                "multiple MySQL action CHECK constraints require explicit review"
            )
        if needs_action_widening:
            # Only the known legacy short string types are widened. Keep
            # NOT NULL and avoid touching unreviewed action CHECK policies.
            _execute_script(
                backend, connection,
                f"ALTER TABLE {table} MODIFY COLUMN action VARCHAR(64) NOT NULL;",
            )
            cursor = connection.cursor(dictionary=True)
            try:
                cursor.execute(
                    "SELECT DATA_TYPE AS data_type, "
                    "CHARACTER_MAXIMUM_LENGTH AS max_length "
                    "FROM information_schema.columns "
                    "WHERE table_schema=DATABASE() AND table_name=%s "
                    "AND column_name='action'",
                    (table,),
                )
                widened = cursor.fetchone()
            finally:
                cursor.close()
            if (
                widened is None
                or str(widened["data_type"]).lower() != "varchar"
                or widened["max_length"] is None
                or int(widened["max_length"]) < len("systemd_lifecycle_evidence")
            ):
                raise DatabaseMigrationError(
                    "MySQL evidence action width upgrade incomplete"
                )
        if legacy_checks:
            # Widen first, then replace the CHECK in one DDL statement.
            # Avoid leaving an unguarded table between DDL statements.
            name = legacy_checks[0]
            allowed = ",".join(f"'{action}'" for action in supported_actions)
            cursor = connection.cursor(dictionary=True)
            try:
                cursor.execute("SELECT VERSION() AS version")
                server_version = str(cursor.fetchone()["version"]).lower()
            finally:
                cursor.close()
            drop_keyword = "CONSTRAINT" if "mariadb" in server_version else "CHECK"
            _execute_script(
                backend, connection,
                f"ALTER TABLE {table} DROP {drop_keyword} {name}, "
                f"ADD CONSTRAINT {name} CHECK (action IN ({allowed}));",
            )
            cursor = connection.cursor(dictionary=True)
            try:
                cursor.execute(
                    "SELECT cc.CHECK_CLAUSE AS check_clause "
                    "FROM information_schema.table_constraints tc "
                    "JOIN information_schema.check_constraints cc "
                    "ON cc.CONSTRAINT_SCHEMA=tc.CONSTRAINT_SCHEMA "
                    "AND cc.CONSTRAINT_NAME=tc.CONSTRAINT_NAME "
                    "WHERE tc.TABLE_SCHEMA=DATABASE() AND tc.TABLE_NAME=%s "
                    "AND tc.CONSTRAINT_NAME=%s AND tc.CONSTRAINT_TYPE='CHECK'",
                    (table, name),
                )
                verified = cursor.fetchone()
            finally:
                cursor.close()
            if verified is None or check_actions(verified["check_clause"]) != supported_actions:
                raise DatabaseMigrationError("MySQL evidence action CHECK upgrade incomplete")
    if "parameters_json" not in _column_names(backend, connection, table):
        column_type = "LONGTEXT" if backend.name == "mysql" else "TEXT"
        _execute_script(
            backend, connection,
            f"ALTER TABLE {table} ADD COLUMN parameters_json {column_type};",
        )
    if "parameters_json" not in _column_names(backend, connection, table):
        raise DatabaseMigrationError("instance evidence parameters column upgrade incomplete")


def _upgrade_notification_outbox(backend: Any, connection: Any) -> None:
    """Repair pre-outbox Baseline v2 installations without resetting a queue."""
    table = "notification_outbox"
    if table not in _table_names(backend, connection):
        _execute_script(backend, connection, notification_outbox_ddl(backend.name))
    required = {
        "notification_id", "event_id", "alert_id", "channel", "recipient",
        "subject", "message", "status", "attempts", "next_attempt_at",
        "delivered_at", "last_error", "created_at", "updated_at",
    }
    if (table not in _table_names(backend, connection)
            or not required <= _column_names(backend, connection, table)):
        raise DatabaseMigrationError("notification outbox baseline upgrade incomplete")


def _upgrade_backup_retention_modes(backend: Any, connection: Any) -> None:
    table = "instance_backup_policy"
    if table not in _table_names(backend, connection):
        return  # Workspace schema creation already includes both columns.
    columns = _column_names(backend, connection, table)
    for name, kind in (("retention_mode", "VARCHAR(16)"), ("retention_changed_at", "VARCHAR(191)")):
        if name not in columns:
            _execute_script(backend, connection, f"ALTER TABLE {table} ADD COLUMN {name} {kind};")


UPGRADES = (
    BaselineUpgrade(1, "discord_integration", _upgrade_discord),
    BaselineUpgrade(2, "agent_public_network", _upgrade_agent_public_network),
    BaselineUpgrade(3, "activity_audit", _upgrade_activity_audit),
    BaselineUpgrade(4, "resolved_alert_history_detach", _upgrade_resolved_alert_history_detach),
    BaselineUpgrade(5, "alert_events_note_action", _upgrade_alert_events_note_action),
    BaselineUpgrade(6, "universal_server_update", _upgrade_server_update_schema),
    BaselineUpgrade(7, "backup_job_retry_identity", _upgrade_backup_job_retry_identity),
    BaselineUpgrade(8, "universal_content_contract_v2", _upgrade_content_contract_v2),
    BaselineUpgrade(9, "backup_job_retry_identity_repair", _upgrade_backup_job_retry_identity),
    BaselineUpgrade(10, "universal_content_bundles", _upgrade_content_bundle_schema),
    BaselineUpgrade(11, "datacenter_geography_metadata", _upgrade_datacenter_geography),
    BaselineUpgrade(12, "universal_content_update", _upgrade_content_update_schema),
    BaselineUpgrade(13, "maintenance_restart_framework", _upgrade_maintenance_schema),
    BaselineUpgrade(14, "yarax_admin_operations", _upgrade_yarax_admin_operations),
    BaselineUpgrade(15, "dayz_native_restart_commands", _upgrade_dayz_native_restart_commands),
    BaselineUpgrade(16, "generic_native_restart_commands", _upgrade_generic_native_restart_commands),
    BaselineUpgrade(17, "database_intelligence", _upgrade_database_intelligence),
    BaselineUpgrade(18, "operation_diagnostics", _upgrade_operation_diagnostics),
    BaselineUpgrade(19, "alert_customer_identity", _upgrade_alert_customer_identity),
    BaselineUpgrade(20, "legacy_minecraft_contract_products", _upgrade_legacy_minecraft_contract_products),
    BaselineUpgrade(21, "dayz_management_operations", _upgrade_dayz_management),
    BaselineUpgrade(22, "instance_evidence_parameters", _upgrade_instance_evidence_parameters),
    BaselineUpgrade(23, "notification_outbox", _upgrade_notification_outbox),
    BaselineUpgrade(24, "backup_retention_modes", _upgrade_backup_retention_modes),
)


def latest_upgrade_version() -> int:
    return UPGRADES[-1].version if UPGRADES else 0


def _read_applied(backend: Any, connection: Any) -> dict[int, str]:
    if "baseline_upgrades" not in _table_names(backend, connection):
        return {}
    result = _execute(
        backend,
        connection,
        "SELECT version,name FROM baseline_upgrades ORDER BY version",
    )
    try:
        rows = result.fetchall()
    finally:
        try:
            result.close()
        except Exception:
            pass
    return {int(row["version"]): str(row["name"]) for row in rows}


def _validate_ledger(applied: Mapping[int, str]) -> None:
    registered = {upgrade.version: upgrade.name for upgrade in UPGRADES}
    for version, name in applied.items():
        expected = registered.get(version)
        if expected is None:
            raise DatabaseMigrationError(
                f"database contains unknown Baseline v2 upgrade version: {version}"
            )
        if expected != name:
            raise DatabaseMigrationError(
                f"Baseline v2 upgrade {version} name mismatch: {name} != {expected}"
            )
    if applied:
        maximum = max(applied)
        missing = [version for version in range(1, maximum + 1) if version not in applied]
        if missing:
            raise DatabaseMigrationError(
                "non-contiguous Baseline v2 upgrade ledger; missing versions: "
                + ", ".join(map(str, missing))
            )


def seed_current_upgrades(backend: Any, connection: Any) -> None:
    """Reconcile and record extensions already represented by the current baseline.

    Exact-checksum databases may predate the upgrade ledger or may have been
    partially materialized by an older release. Every registered upgrade is
    therefore idempotently reconciled before its ledger entry is recorded.
    """
    _ensure_ledger(backend, connection)
    applied = _read_applied(backend, connection)
    _validate_ledger(applied)
    for upgrade in UPGRADES:
        if upgrade.version not in applied:
            if upgrade.version == 22 and backend.name == "sqlite" and connection.in_transaction:
                # The v22 SQLite table swap must disable foreign keys before
                # BEGIN IMMEDIATE. Commit earlier ledger/schema upgrades first.
                connection.commit()
            upgrade.apply(backend, connection)
            _insert_ledger(backend, connection, upgrade)


def upgrade_status(backend: Any, connection: Any) -> dict[str, Any]:
    tables = _table_names(backend, connection)
    ledger_present = "baseline_upgrades" in tables
    applied = _read_applied(backend, connection) if ledger_present else {}
    _validate_ledger(applied)
    pending = [
        {"version": upgrade.version, "name": upgrade.name}
        for upgrade in UPGRADES
        if upgrade.version not in applied
    ]
    return {
        "ledger_present": ledger_present,
        "current_version": max(applied, default=0),
        "latest_version": latest_upgrade_version(),
        "pending": pending,
    }


def apply_pending_upgrades(
    backend: Any,
    connection: Any,
    *,
    installed_checksum: str,
) -> list[int]:
    """Apply pending registered upgrades and return versions applied now.

    Databases with a ledger advance solely by the ledger. Pre-ledger databases
    are admitted only through the finite compatibility bridge above; after this
    first reconciliation they become ordinary versioned-upgrade databases.
    """
    tables = _table_names(backend, connection)
    ledger_present = "baseline_upgrades" in tables

    if ledger_present:
        applied = _read_applied(backend, connection)
        _validate_ledger(applied)
    else:
        start_version = LEGACY_BASELINE_START_VERSION.get(installed_checksum)
        if start_version is None:
            raise DatabaseMigrationError(
                "pre-upgrade-ledger Database Baseline v2 checksum is not recognized; "
                "refusing an unsafe automatic upgrade"
            )
        _ensure_ledger(backend, connection)
        applied = {}
        for upgrade in UPGRADES:
            if upgrade.version <= start_version:
                _insert_ledger(backend, connection, upgrade)
                applied[upgrade.version] = upgrade.name

    completed: list[int] = []
    for upgrade in UPGRADES:
        if upgrade.version in applied:
            continue
        if upgrade.version == 22 and backend.name == "sqlite" and connection.in_transaction:
            # SQLite PRAGMA foreign_keys cannot change inside a transaction.
            # Commit completed lower-version upgrades before the v22 swap.
            connection.commit()
        upgrade.apply(backend, connection)
        _insert_ledger(backend, connection, upgrade)
        applied[upgrade.version] = upgrade.name
        completed.append(upgrade.version)

    _validate_ledger(applied)
    return completed


__all__ = [
    "UPGRADES",
    "apply_pending_upgrades",
    "latest_upgrade_version",
    "seed_current_upgrades",
    "upgrade_status",
]
