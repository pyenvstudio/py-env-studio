"""SQLite lifecycle manager for Py Env Studio."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import schema as sql
from .runtime import get_runtime_config


class DatabaseError(Exception):
    """Custom exception for DB initialization or access failures."""


class DatabaseManager:
    """Manages SQLite lifecycle, schema creation, and basic migration."""

    def __init__(self, db_path: Path | None = None):
        runtime = get_runtime_config()
        self.db_path = Path(db_path or runtime.db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        try:
            # Runtime metadata is read by the UI while a refresh worker may be
            # replacing it.  Give SQLite time to acquire its short write lock
            # instead of failing an otherwise healthy cache lookup.
            conn = sqlite3.connect(self.db_path, timeout=30)
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute(sql.get("schema_core", "enable_foreign_keys"))
            return conn
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to connect to DB: {exc}") from exc

    def initialize_database(self) -> None:
        try:
            with self.connect() as conn:
                cur = conn.cursor()

                # DDL lives in core/schema/*.sql; executed in file order.
                # enable_foreign_keys is a connection PRAGMA, not DDL: skip it.
                for name in sql.available("schema_core"):
                    if name == "enable_foreign_keys":
                        continue
                    cur.execute(sql.get("schema_core", name))
                for statement in sql.statements("schema_runtime_cache"):
                    cur.execute(statement)
                self._migrate_runtime_cache_schema(cur)
                for name in sql.available("package_updates"):
                    if name.startswith("create_"):
                        cur.execute(sql.get("package_updates", name))
                for name in sql.available("environment_locks"):
                    if name.startswith("create_"):
                        cur.execute(sql.get("environment_locks", name))
                for name in sql.available("vulnerability_intelligence"):
                    if name.startswith("create_"):
                        cur.execute(sql.get("vulnerability_intelligence", name))
                observation_columns = {
                    row[1]
                    for row in cur.execute(
                        "PRAGMA table_info(vulnerability_intelligence_observations)"
                    ).fetchall()
                }
                for column in (
                    "aliases_json", "published_at", "modified_at", "withdrawn_at",
                    "cvss_json", "cwe_ids_json", "advisory_status",
                    "affected_release_count",
                ):
                    if column not in observation_columns:
                        cur.execute(sql.get(
                            "vulnerability_intelligence",
                            f"migrate_vulnerability_intelligence_add_{column}",
                        ))
                package_update_columns = {
                    row[1]
                    for row in cur.execute("PRAGMA table_info(package_update_cache)").fetchall()
                }
                if "outdated_packages" not in package_update_columns:
                    cur.execute(sql.get("package_updates", "add_outdated_packages_column"))
                # project_contract.sql mixes DDL with DML templates: only the
                # create_* statements are schema, the rest are fetched by name
                # at the call site (see ProjectContractRepository).
                for name in sql.available("project_contract"):
                    if name.startswith("create_"):
                        cur.execute(sql.get("project_contract", name))

                self._migrate_legacy_schema(cur)
                conn.commit()
        except sqlite3.Error as exc:
            raise DatabaseError(f"SQLite initialization error: {exc}") from exc
        except Exception as exc:
            raise DatabaseError(f"Unexpected error initializing DB: {exc}") from exc

    #: Columns the legacy table may use for the scan payload. Identifiers
    #: cannot be bound parameters, so the template is formatted only with
    #: a value from this whitelist (see core/schema/migration.sql).
    _LEGACY_PAYLOAD_COLUMNS = ("vulnerabilities", "vulneribilities")

    @staticmethod
    def _migrate_runtime_cache_schema(cur: sqlite3.Cursor) -> None:
        """Upgrade the runtime cache key so distinct builds are not discarded.

        Earlier releases keyed rows by provider/version only.  Rebuild this
        isolated cache table when necessary; its data is disposable metadata,
        but copying it makes the upgrade offline-safe.
        """
        columns = {
            row[1] for row in cur.execute("PRAGMA table_info(python_runtime_metadata)")
        }
        if "variant" in columns:
            return
        cur.execute("ALTER TABLE python_runtime_metadata RENAME TO python_runtime_metadata_legacy")
        cur.execute("""CREATE TABLE python_runtime_metadata (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider TEXT NOT NULL, version TEXT NOT NULL,
            release_status TEXT, architecture TEXT, implementation TEXT,
            variant TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL,
            last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(provider, version, architecture, implementation, variant))""")
        cur.execute("""INSERT INTO python_runtime_metadata
            (provider, version, release_status, architecture, implementation, variant, metadata_json, last_updated)
            SELECT provider, version, release_status, architecture, implementation, '', metadata_json, last_updated
            FROM python_runtime_metadata_legacy""")
        cur.execute("DROP TABLE python_runtime_metadata_legacy")

    def _migrate_legacy_schema(self, cur: sqlite3.Cursor) -> None:
        migrated = cur.execute(sql.get("migration", "select_migration_flag")).fetchone()
        if migrated and migrated[0] == "1":
            return

        legacy_table = cur.execute(sql.get("migration", "select_legacy_table")).fetchone()
        if not legacy_table:
            cur.execute(sql.get("migration", "mark_migrated"))
            return

        columns = {
            row[1]
            for row in cur.execute(sql.get("migration", "pragma_legacy_table_info")).fetchall()
        }
        source_col = "vulnerabilities" if "vulnerabilities" in columns else "vulneribilities"
        if source_col not in self._LEGACY_PAYLOAD_COLUMNS:  # pragma: no cover - defensive
            raise DatabaseError(f"Unexpected legacy column: {source_col!r}")

        cur.execute(sql.get("migration", "copy_legacy_scans").format(source_col=source_col))

        cur.execute(sql.get("migration", "mark_migrated"))

    def db_exists(self) -> bool:
        return self.db_path.exists()

    def get_db_path(self) -> Path:
        return self.db_path
