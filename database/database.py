"""SQLite connection and safe database migration utilities.

The migration preserves existing employee, assignment, billing-period,
import-batch, billing-record and import-issue rows. Existing assignment start
and end dates are left NULL when they were not stored previously; the migration
does not invent historical dates.
"""

import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


BASE_DIR = Path(__file__).resolve().parent.parent
if getattr(sys, "frozen", False):
    # The installation directory contains only program files. Keep all user
    # data in LocalAppData so updates and uninstallers cannot overwrite it.
    RESOURCE_DIR = Path(sys._MEIPASS)
    LOCAL_APP_DATA = Path(
        os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
    )
    APP_DATA_DIR = LOCAL_APP_DATA / "NEX"
    DATABASE_PATH = APP_DATA_DIR / "data" / "company_database.db"
    SCHEMA_PATH = RESOURCE_DIR / "database" / "schema.sql"
else:
    APP_DATA_DIR = BASE_DIR
    DATABASE_PATH = BASE_DIR / "data" / "company_database.db"
    SCHEMA_PATH = BASE_DIR / "database" / "schema.sql"
SCHEMA_VERSION = 1


def migrate_legacy_database() -> bool:
    """Copy an older install-directory database into LocalAppData once.

    SQLite's backup API includes committed WAL contents and leaves the legacy
    source intact. The destination is installed atomically and is never
    replaced if a newer user-data database already exists.
    """
    if not getattr(sys, "frozen", False) or DATABASE_PATH.exists():
        return False

    legacy_path = (
        Path(sys.executable).resolve().parent / "data" / "company_database.db"
    )
    if not legacy_path.is_file() or legacy_path.resolve() == DATABASE_PATH.resolve():
        return False

    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = DATABASE_PATH.with_name(
        f".{DATABASE_PATH.stem}.{os.getpid()}.migrating{DATABASE_PATH.suffix}"
    )
    source = None
    destination = None
    try:
        source = sqlite3.connect(str(legacy_path), timeout=30)
        source.execute("PRAGMA busy_timeout = 30000")
        destination = sqlite3.connect(str(temporary_path), timeout=30)
        source.backup(destination)
        destination.commit()
        destination.close()
        destination = None

        check = sqlite3.connect(str(temporary_path), timeout=30)
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()
        finally:
            check.close()
        if not result or result[0] != "ok":
            raise sqlite3.DatabaseError(
                f"Legacy database integrity check failed: {result[0] if result else 'no result'}"
            )

        source.close()
        source = None
        try:
            # Path.rename does not replace an existing target on Windows.
            temporary_path.rename(DATABASE_PATH)
        except FileExistsError:
            # Another app instance completed the migration first.
            return False
        return True
    finally:
        if source is not None:
            source.close()
        if destination is not None:
            destination.close()
        if temporary_path.exists():
            temporary_path.unlink()


def get_connection():
    """Create and return a connection with row access and FK checks enabled."""
    connection = sqlite3.connect(DATABASE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


def _backup_existing_database_if_needed() -> Path | None:
    """Create a one-time safety backup before the first schema migration."""
    if not DATABASE_PATH.exists() or DATABASE_PATH.stat().st_size == 0:
        return None

    probe = sqlite3.connect(DATABASE_PATH, timeout=30)
    try:
        migrations_table = probe.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if migrations_table:
            completed = probe.execute(
                "SELECT 1 FROM schema_migrations WHERE version >= ? LIMIT 1",
                (SCHEMA_VERSION,),
            ).fetchone()
            if completed:
                return None

        existing_tables = probe.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone()
        if not existing_tables:
            return None

        backup_dir = DATABASE_PATH.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = backup_dir / f"company_database_before_migration_{timestamp}.db"

        destination = sqlite3.connect(backup_path)
        try:
            probe.backup(destination)
        finally:
            destination.close()
        return backup_path
    finally:
        probe.close()


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _view_exists(connection: sqlite3.Connection, view_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'view' AND name = ?",
        (view_name,),
    ).fetchone()
    return row is not None


def _table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    return {
        row["name"]
        for row in connection.execute(f'PRAGMA table_info("{table_name}")')
    }


def _has_unique_single_column_index(
    connection: sqlite3.Connection,
    table_name: str,
    column_name: str,
) -> bool:
    """Return True when a unique index contains only the given column."""
    for index_row in connection.execute(f'PRAGMA index_list("{table_name}")'):
        if not index_row["unique"] or index_row["partial"]:
            # The partial unique index limiting current assignments is desired.
            continue

        index_name = index_row["name"].replace('"', '""')
        indexed_columns = [
            row["name"]
            for row in connection.execute(f'PRAGMA index_info("{index_name}")')
        ]
        if indexed_columns == [column_name]:
            return True

    return False


def _create_number_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS telephone_numbers (
            number_id INTEGER PRIMARY KEY,
            telephone_number TEXT NOT NULL UNIQUE,
            service_status TEXT NOT NULL DEFAULT 'UNKNOWN'
                CHECK (service_status IN (
                    'ACTIVE', 'INACTIVE', 'SUSPENDED', 'RETIRED', 'UNKNOWN'
                )),
            notes TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK (length(trim(telephone_number)) > 0)
        )
        """
    )


def _add_column_if_missing(
    connection: sqlite3.Connection,
    table_name: str,
    column_name: str,
    column_definition: str,
) -> None:
    if not _table_exists(connection, table_name):
        return
    if column_name not in _table_columns(connection, table_name):
        # Table/column names and definitions are fixed by this module, not user input.
        connection.execute(
            f'ALTER TABLE "{table_name}" ADD COLUMN "{column_name}" {column_definition}'
        )


def _populate_number_inventory(connection: sqlite3.Connection) -> None:
    """Register every known number without guessing its network status."""
    if not _table_exists(connection, "telephone_numbers"):
        _create_number_table(connection)

    if _table_exists(connection, "telephone_assignments"):
        columns = _table_columns(connection, "telephone_assignments")
        if "telephone_number" in columns:
            connection.execute(
                """
                INSERT OR IGNORE INTO telephone_numbers (telephone_number)
                SELECT DISTINCT trim(telephone_number)
                FROM telephone_assignments
                WHERE telephone_number IS NOT NULL
                  AND length(trim(telephone_number)) > 0
                """
            )

    if _table_exists(connection, "billing_records"):
        columns = _table_columns(connection, "billing_records")
        if "telephone_number" in columns:
            connection.execute(
                """
                INSERT OR IGNORE INTO telephone_numbers (telephone_number)
                SELECT DISTINCT trim(telephone_number)
                FROM billing_records
                WHERE telephone_number IS NOT NULL
                  AND length(trim(telephone_number)) > 0
                """
            )

    # Existing employees/assignments are not proof of current network status.
    # Keep the service status UNKNOWN until an authorized user verifies it.
    connection.execute(
        """
        UPDATE telephone_numbers
        SET service_status = 'UNKNOWN'
        WHERE service_status IS NULL OR trim(service_status) = ''
        """
    )


def _rebuild_assignments_if_needed(connection: sqlite3.Connection) -> None:
    """Remove the old one-row-per-number constraint and add history fields."""
    if not _table_exists(connection, "telephone_assignments"):
        return

    columns = _table_columns(connection, "telephone_assignments")
    required_columns = {
        "assignment_id",
        "telephone_number",
        "employee_id",
        "monthly_limit_pesewas",
        "limit_type",
        "assigned_from",
        "assigned_to",
        "assignment_date_basis",
        "created_at",
    }

    has_obsolete_unique_phone_constraint = _has_unique_single_column_index(
        connection,
        "telephone_assignments",
        "telephone_number",
    )

    if required_columns.issubset(columns) and not has_obsolete_unique_phone_constraint:
        return

    if not {"telephone_number", "employee_id"}.issubset(columns):
        raise RuntimeError(
            "Cannot safely migrate telephone_assignments: required legacy "
            "columns telephone_number and employee_id were not found."
        )

    # Support both the schema supplied by the user and the earlier valid_from /
    # valid_to naming used in previous development iterations.
    start_expression = (
        '"assigned_from"' if "assigned_from" in columns
        else '"valid_from"' if "valid_from" in columns
        else "NULL"
    )
    end_expression = (
        '"assigned_to"' if "assigned_to" in columns
        else '"valid_to"' if "valid_to" in columns
        else "NULL"
    )
    basis_expression = (
        "CASE WHEN assignment_date_basis IN ('ASSUMED', 'CONFIRMED') "
        "THEN assignment_date_basis ELSE 'ASSUMED' END"
        if "assignment_date_basis" in columns
        else "'ASSUMED'"
    )
    created_expression = (
        '"created_at"' if "created_at" in columns else "CURRENT_TIMESTAMP"
    )
    assignment_id_expression = (
        '"assignment_id"' if "assignment_id" in columns else "NULL"
    )
    limit_expression = (
        '"monthly_limit_pesewas"'
        if "monthly_limit_pesewas" in columns else "NULL"
    )
    limit_type_expression = (
        '"limit_type"' if "limit_type" in columns else "'REVIEW_REQUIRED'"
    )

    # SQLite may block a table rebuild while a view references the old table.
    # The canonical view is recreated by schema.sql later in this transaction.
    connection.execute("DROP VIEW IF EXISTS v_telephone_number_inventory")
    connection.execute("DROP TABLE IF EXISTS telephone_assignments_new")
    connection.execute(
        """
        CREATE TABLE telephone_assignments_new (
            assignment_id INTEGER PRIMARY KEY,
            telephone_number TEXT NOT NULL,
            employee_id INTEGER NOT NULL,
            monthly_limit_pesewas INTEGER,
            limit_type TEXT NOT NULL DEFAULT 'REVIEW_REQUIRED'
                CHECK (limit_type IN ('FIXED', 'UNLIMITED', 'REVIEW_REQUIRED')),
            assigned_from TEXT,
            assigned_to TEXT,
            assignment_date_basis TEXT NOT NULL DEFAULT 'ASSUMED'
                CHECK (assignment_date_basis IN ('ASSUMED', 'CONFIRMED')),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (telephone_number)
                REFERENCES telephone_numbers(telephone_number)
                ON DELETE RESTRICT,
            FOREIGN KEY (employee_id)
                REFERENCES employees(employee_id)
                ON DELETE RESTRICT,
            CHECK (length(trim(telephone_number)) > 0),
            CHECK (monthly_limit_pesewas IS NULL OR monthly_limit_pesewas >= 0),
            CHECK (
                (limit_type = 'FIXED' AND monthly_limit_pesewas IS NOT NULL)
                OR
                (limit_type IN ('UNLIMITED', 'REVIEW_REQUIRED')
                    AND monthly_limit_pesewas IS NULL)
            ),
            CHECK (assigned_from IS NULL OR date(assigned_from) IS NOT NULL),
            CHECK (assigned_to IS NULL OR date(assigned_to) IS NOT NULL),
            CHECK (
                assigned_from IS NULL
                OR assigned_to IS NULL
                OR date(assigned_from) <= date(assigned_to)
            )
        )
        """
    )

    connection.execute(
        f"""
        INSERT INTO telephone_assignments_new (
            assignment_id,
            telephone_number,
            employee_id,
            monthly_limit_pesewas,
            limit_type,
            assigned_from,
            assigned_to,
            assignment_date_basis,
            created_at
        )
        SELECT
            {assignment_id_expression},
            trim(telephone_number),
            employee_id,
            {limit_expression},
            CASE
                WHEN {limit_type_expression} IN ('FIXED', 'UNLIMITED', 'REVIEW_REQUIRED')
                    THEN {limit_type_expression}
                ELSE 'REVIEW_REQUIRED'
            END,
            {start_expression},
            {end_expression},
            {basis_expression},
            {created_expression}
        FROM telephone_assignments
        """
    )

    connection.execute("DROP TABLE telephone_assignments")
    connection.execute(
        "ALTER TABLE telephone_assignments_new RENAME TO telephone_assignments"
    )


def _execute_sql_script(connection: sqlite3.Connection, script: str) -> None:
    """Execute a SQL file statement-by-statement inside the caller's transaction."""
    statement = ""
    for line in script.splitlines():
        statement += line + "\n"
        if sqlite3.complete_statement(statement):
            if statement.strip():
                connection.execute(statement)
            statement = ""

    if statement.strip():
        raise RuntimeError("The SQL schema file contains an incomplete statement.")


def create_database() -> None:
    """Create a new database or safely migrate the existing database in place."""
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)

    if not SCHEMA_PATH.exists():
        raise FileNotFoundError(f"Database schema file was not found: {SCHEMA_PATH}")

    backup_path = _backup_existing_database_if_needed()

    connection = sqlite3.connect(DATABASE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row

    try:
        # Foreign keys must be disabled before the transaction while rebuilding
        # the old assignment table. They are checked before the transaction commits.
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("BEGIN IMMEDIATE")

        # Additive employee/department changes. Defaults preserve existing rows.
        if _table_exists(connection, "departments"):
            _add_column_if_missing(
                connection,
                "departments",
                "sort_order",
                "INTEGER NOT NULL DEFAULT 100",
            )
            connection.execute(
                """
                UPDATE departments
                SET sort_order = 0
                WHERE lower(trim(department_name)) = 'management'
                  AND sort_order = 100
                """
            )

        if _table_exists(connection, "employees"):
            _add_column_if_missing(
                connection,
                "employees",
                "nationality",
                "TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (nationality IN ('CHINESE', 'GHANAIAN', 'OTHER', 'UNKNOWN'))",
            )
            _add_column_if_missing(
                connection,
                "employees",
                "is_active",
                "INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))",
            )

        _create_number_table(connection)
        _populate_number_inventory(connection)
        _rebuild_assignments_if_needed(connection)

        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        _execute_sql_script(connection, schema_sql)

        connection.execute(
            """
            INSERT OR IGNORE INTO schema_migrations (version, description)
            VALUES (?, ?)
            """,
            (
                SCHEMA_VERSION,
                "Telephone number inventory, assignment history and audit foundation",
            ),
        )

        # Verify referential integrity before committing the migration.
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            details = [tuple(row) for row in violations[:10]]
            raise RuntimeError(
                "Database migration would leave foreign-key violations. "
                f"First violations: {details}"
            )

        connection.commit()
        connection.execute("PRAGMA foreign_keys = ON")

    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    # Verify the partial unique index exists and the database can be reopened.
    check_connection = get_connection()
    try:
        duplicate_current = check_connection.execute(
            """
            SELECT telephone_number, COUNT(*) AS assignment_count
            FROM telephone_assignments
            WHERE assigned_to IS NULL
            GROUP BY telephone_number
            HAVING COUNT(*) > 1
            """
        ).fetchall()
        if duplicate_current:
            raise RuntimeError(
                "More than one current assignment exists for at least one "
                "telephone number. Resolve these records before continuing."
            )
    finally:
        check_connection.close()

    print("Database created/migrated successfully.")
    if backup_path is not None:
        print(f"Pre-migration backup created: {backup_path}")


def insert_audit_event(
    connection: sqlite3.Connection,
    entity_type: str,
    entity_id: Any,
    action: str,
    old_values: dict | list | None = None,
    new_values: dict | list | None = None,
    reason: str | None = None,
    changed_by: str = "SYSTEM",
) -> int:
    """Insert an audit event using the caller's existing transaction."""
    if not entity_type or not entity_type.strip():
        raise ValueError("entity_type is required.")
    if not action or not action.strip():
        raise ValueError("action is required.")
    if not changed_by or not changed_by.strip():
        raise ValueError("changed_by is required.")

    old_json = (
        json.dumps(old_values, ensure_ascii=False, sort_keys=True)
        if old_values is not None else None
    )
    new_json = (
        json.dumps(new_values, ensure_ascii=False, sort_keys=True)
        if new_values is not None else None
    )

    cursor = connection.execute(
        """
        INSERT INTO audit_log (
            entity_type, entity_id, action, old_values, new_values, reason, changed_by
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entity_type.strip(),
            str(entity_id) if entity_id is not None else None,
            action.strip(),
            old_json,
            new_json,
            reason,
            changed_by.strip(),
        ),
    )
    return int(cursor.lastrowid)


def record_audit_event(
    entity_type: str,
    entity_id: Any,
    action: str,
    old_values: dict | list | None = None,
    new_values: dict | list | None = None,
    reason: str | None = None,
    changed_by: str = "SYSTEM",
) -> int:
    """Write an audit entry on a dedicated connection and return its ID."""
    connection = get_connection()
    try:
        audit_id = insert_audit_event(
            connection=connection,
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            old_values=old_values,
            new_values=new_values,
            reason=reason,
            changed_by=changed_by,
        )
        connection.commit()
        return audit_id
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
