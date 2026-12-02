#!/usr/bin/env python3
"""PostgreSQL DatabaseBackend implementation for Capivara DSM."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4
from typing import Any, Iterator, Mapping, Sequence

import postgresql_engine

from backend import (
    DatabaseBackend,
    DatabaseConfig,
    DatabaseError,
)


def _subprocess_failure_detail(exc: Exception) -> str:
    """Return useful subprocess diagnostics without exposing command arguments."""
    if isinstance(exc, subprocess.CalledProcessError):
        stderr = str(exc.stderr or "").strip()
        if stderr:
            return stderr[:4000]
        return f"exit status {exc.returncode}"
    return str(exc)


class PostgreSQLBackend(DatabaseBackend):
    """PostgreSQL implementation of the Capivara database contract."""

    name = "postgresql"

    def __init__(
        self,
        config: DatabaseConfig,
    ):
        super().__init__(config)

        postgresql_engine.validate_config(
            config
        )

    # =========================================================
    # Connection
    # =========================================================

    @contextmanager
    def connect(
        self,
    ) -> Iterator[Any]:
        """Open a managed PostgreSQL connection."""

        connection = postgresql_engine.connect(
            self.config
        )

        try:
            yield connection

        finally:
            connection.close()

    # =========================================================
    # Transaction
    # =========================================================

    @contextmanager
    def transaction(
        self,
    ) -> Iterator[Any]:
        """Open an atomic PostgreSQL transaction."""

        connection = postgresql_engine.connect(
            self.config
        )

        try:
            with connection.transaction():
                yield connection

        finally:
            connection.close()

    # =========================================================
    # Initialization / migrations
    # =========================================================

    def initialize(
        self,
    ) -> Mapping[str, Any]:
        """Initialize PostgreSQL and apply pending migrations."""

        return postgresql_engine.initialize(
            self.config
        )

    def migrate(
        self,
    ) -> Mapping[str, Any]:
        """Apply pending PostgreSQL migrations."""

        return postgresql_engine.migrate(
            self.config
        )

    # =========================================================
    # Status
    # =========================================================

    def status(
        self,
    ) -> Mapping[str, Any]:
        """Return PostgreSQL status."""

        return postgresql_engine.database_status(
            self.config
        )

    # =========================================================
    # Health
    # =========================================================

    def health_check(
        self,
    ) -> Mapping[str, Any]:
        """Run PostgreSQL health checks."""

        return postgresql_engine.check_database(
            self.config
        )

    # =========================================================
    # Schema
    # =========================================================

    def current_schema_version(
        self,
    ) -> int:
        """Return the current PostgreSQL migration version."""

        status = self.status()

        return int(
            status.get(
                "current_migration",
                0,
            )
        )

    def applied_migrations(
        self,
    ) -> Sequence[Mapping[str, Any]]:
        """Return PostgreSQL migrations already applied."""

        status = self.status()

        migrations = status.get(
            "applied_migrations",
            [],
        )

        if not isinstance(
            migrations,
            list,
        ):
            raise DatabaseError(
                "invalid PostgreSQL "
                "applied_migrations payload"
            )

        return migrations

    # =========================================================
    # Backup
    # =========================================================

    def verify_recovery(self, application_user: str, source: str | None = None) -> dict:
        """Exercise an ownership-preserving clean restore in a private scratch database."""
        if not application_user or application_user == self.config.user:
            raise DatabaseError("PostgreSQL recovery requires a separate maintenance login")
        database = self.config.database
        if "=" in database or database.startswith(("postgresql://", "postgres://")):
            raise DatabaseError("PostgreSQL recovery requires a literal database name")

        environment = os.environ.copy()
        # Avoid inherited libpq settings that can override the authenticated role.
        environment.pop("PGOPTIONS", None)
        environment.pop("PGPASSWORD", None)
        password = postgresql_engine.read_password_file(self.config.password_file)
        if password is not None:
            environment["PGPASSWORD"] = password
        environment["PGSSLMODE"] = postgresql_engine.normalize_sslmode(self.config.tls_mode)
        environment["PGCONNECT_TIMEOUT"] = str(self.config.connect_timeout)

        def sql(statement: str) -> str:
            result = subprocess.run(
                [
                    "psql", "--no-psqlrc", "--no-password", "--no-align", "--tuples-only",
                    "--set", "ON_ERROR_STOP=1", "--host", str(self.config.host),
                    "--port", str(self.config.port), "--username", str(self.config.user),
                    "--dbname", database, "--command", statement,
                ],
                env=environment, check=True, capture_output=True, text=True, timeout=30,
            )
            return result.stdout.rstrip("\n")

        scratch_name = f"dsm_recovery_{uuid4().hex}"
        try:
            identity = sql(
                "SELECT session_user, current_user, rolsuper FROM pg_roles "
                "WHERE rolname = current_user"
            )
            if identity != f"{self.config.user}|{self.config.user}|t":
                raise DatabaseError(
                    "PostgreSQL recovery login must authenticate as the configured maintenance "
                    "superuser to clean objects owned by arbitrary roles"
                )

            with tempfile.TemporaryDirectory(prefix="dsm-postgresql-proof-") as temporary:
                if source is None:
                    source = str(Path(temporary) / "recovery.dump")
                    self.backup(source)
                scratch = PostgreSQLBackend(replace(self.config, database=scratch_name))
                sql(f'CREATE DATABASE "{scratch_name}" TEMPLATE template0 ALLOW_CONNECTIONS false')
                try:
                    sql(f'REVOKE CONNECT ON DATABASE "{scratch_name}" FROM PUBLIC')
                    sql(f'ALTER DATABASE "{scratch_name}" ALLOW_CONNECTIONS true')
                    scratch.restore(source, preserve_ownership=True)
                    # A second pass exercises CLEAN against objects now owned by
                    # their original roles, including grants and dependencies.
                    scratch.restore(source, preserve_ownership=True)
                except Exception as recovery_error:
                    try:
                        sql(f'DROP DATABASE "{scratch_name}"')
                    except (OSError, subprocess.SubprocessError) as cleanup_error:
                        raise DatabaseError(
                            f"{recovery_error}; scratch database cleanup failed for "
                            f"{scratch_name}: {_subprocess_failure_detail(cleanup_error)}"
                        ) from recovery_error
                    raise
                else:
                    sql(f'DROP DATABASE "{scratch_name}"')
        except (OSError, subprocess.SubprocessError) as exc:
            raise DatabaseError(
                f"PostgreSQL recovery proof failed ({scratch_name}): "
                f"{_subprocess_failure_detail(exc)}"
            ) from exc
        return {"kind": "PostgreSQLRecoveryVerified", "valid": True}

    def backup(
        self,
        destination: str,
    ) -> Mapping[str, Any]:
        """Create a consistent custom-format backup using pg_dump."""
        target = Path(destination).expanduser().resolve()
        if target.exists():
            raise DatabaseError(f"backup destination already exists: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        environment = os.environ.copy()
        environment.pop("PGOPTIONS", None)
        environment["PGCONNECT_TIMEOUT"] = str(self.config.connect_timeout)
        password = postgresql_engine.read_password_file(
            self.config.password_file
        )
        if password is not None:
            environment["PGPASSWORD"] = password
        environment["PGSSLMODE"] = postgresql_engine.normalize_sslmode(
            self.config.tls_mode
        )
        command = [
            "pg_dump", "--no-password", "--format=custom",
            "--host", str(self.config.host),
            "--port", str(self.config.port),
            "--username", str(self.config.user),
            "--file", str(target), "--dbname", str(self.config.database),
        ]
        try:
            subprocess.run(
                command, env=environment, check=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            if not target.is_file():
                raise DatabaseError("pg_dump did not create the backup")
        except (FileNotFoundError, subprocess.CalledProcessError, OSError) as exc:
            target.unlink(missing_ok=True)
            raise DatabaseError(
                f"PostgreSQL backup failed: {_subprocess_failure_detail(exc)}"
            ) from exc
        finally:
            environment.pop("PGPASSWORD", None)
        return {
            "schema_version": 1, "kind": "DatabaseBackup",
            "driver": self.name, "backup": str(target),
            "size": target.stat().st_size,
        }

    def restore(
        self, source: str, *, preserve_ownership: bool = False
    ) -> Mapping[str, Any]:
        """Restore a pg_dump custom-format backup using pg_restore."""
        backup = Path(source).expanduser().resolve()
        if not backup.is_file():
            raise DatabaseError(f"backup not found: {backup}")
        environment = os.environ.copy()
        environment.pop("PGOPTIONS", None)
        environment["PGCONNECT_TIMEOUT"] = str(self.config.connect_timeout)
        password = postgresql_engine.read_password_file(
            self.config.password_file
        )
        if password is not None:
            environment["PGPASSWORD"] = password
        environment["PGSSLMODE"] = postgresql_engine.normalize_sslmode(
            self.config.tls_mode
        )
        command = [
            "pg_restore", "--no-password", "--clean", "--if-exists",
            "--single-transaction", "--host", str(self.config.host),
            "--port", str(self.config.port), "--username", str(self.config.user),
            "--dbname", str(self.config.database),
        ]
        if not preserve_ownership:
            command.extend(("--no-owner", "--no-acl"))
        command.append(str(backup))
        try:
            subprocess.run(
                command, env=environment, check=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
        except (FileNotFoundError, subprocess.CalledProcessError, OSError) as exc:
            raise DatabaseError(
                f"PostgreSQL restore failed: {_subprocess_failure_detail(exc)}"
            ) from exc
        finally:
            environment.pop("PGPASSWORD", None)
        return {
            "schema_version": 1, "kind": "DatabaseRestore",
            "driver": self.name, "backup": str(backup),
        }

    # =========================================================
    # Lifecycle
    # =========================================================

    def close(
        self,
    ) -> None:
        """No persistent PostgreSQL pool exists at this stage."""

        return None
