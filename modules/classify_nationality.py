"""Safely classify existing employees using the agreed name-based rule.

Run from the Telephone Allowance System project root:
    python scripts/classify_existing_employee_nationalities.py

A SQLite backup is created before any changes. Use --dry-run to preview the
classification counts without changing the database.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from database.database import DATABASE_PATH, get_connection, insert_audit_event
from modules.nationality_utils import classify_nationality


def create_backup() -> Path:
    """Create a consistent SQLite backup before the classification update."""
    if not DATABASE_PATH.exists():
        raise FileNotFoundError(f"Database not found: {DATABASE_PATH}")

    backup_dir = DATABASE_PATH.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backup_dir / f"company_database_before_nationality_update_{timestamp}.db"

    source = sqlite3.connect(DATABASE_PATH, timeout=30)
    destination = sqlite3.connect(backup_path)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return backup_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the expected Chinese/Ghanaian counts without updating the database.",
    )
    args = parser.parse_args()

    connection = get_connection()
    try:
        # The completion marker prevents this one-time bulk operation from
        # overwriting nationality corrections made manually after migration.
        already_applied = connection.execute(
            """
            SELECT COUNT(*)
            FROM audit_log
            WHERE entity_type = 'SYSTEM'
              AND action = 'NAME_BASED_NATIONALITY_CLASSIFICATION_COMPLETED'
            """
        ).fetchone()[0]
        if already_applied:
            print(
                "The one-time nationality classification has already been applied. "
                "No changes made; manual corrections are preserved."
            )
            return 0

        employees = connection.execute(
            "SELECT employee_id, full_name, nationality FROM employees ORDER BY employee_id"
        ).fetchall()

        changes = []
        counts = {"CHINESE": 0, "GHANAIAN": 0}
        for employee in employees:
            suggested = classify_nationality(employee["full_name"])
            counts[suggested] += 1
            old_value = employee["nationality"]
            if old_value != suggested:
                changes.append((employee["employee_id"], employee["full_name"], old_value, suggested))

        print(f"Employees found: {len(employees):,}")
        print(f"Classified Chinese: {counts['CHINESE']:,}")
        print(f"Classified Ghanaian: {counts['GHANAIAN']:,}")
        print(f"Records needing update: {len(changes):,}")

        if args.dry_run:
            print("Dry run only. No database records were changed.")
            return 0

        backup_path = create_backup() if changes else None
        try:
            for employee_id, full_name, old_value, new_value in changes:
                connection.execute(
                    "UPDATE employees SET nationality = ? WHERE employee_id = ?",
                    (new_value, employee_id),
                )
                insert_audit_event(
                    connection=connection,
                    entity_type="EMPLOYEE",
                    entity_id=employee_id,
                    action="NATIONALITY_AUTO_CLASSIFIED",
                    old_values={"nationality": old_value, "full_name": full_name},
                    new_values={"nationality": new_value, "full_name": full_name},
                    reason=(
                        "Bulk classification using the agreed rule: names containing "
                        "Chinese characters or the recognized romanized name Guan Zhi Hui "
                        "are CHINESE; all other names are GHANAIAN."
                    ),
                    changed_by="SYSTEM",
                )

            insert_audit_event(
                connection=connection,
                entity_type="SYSTEM",
                entity_id="EMPLOYEE_NATIONALITY",
                action="NAME_BASED_NATIONALITY_CLASSIFICATION_COMPLETED",
                old_values=None,
                new_values={
                    "employee_count": len(employees),
                    "chinese_count": counts["CHINESE"],
                    "ghanaian_count": counts["GHANAIAN"],
                    "updated_count": len(changes),
                },
                reason=(
                    "One-time bulk application of the agreed name-based nationality "
                    "classification rule. This marker prevents reruns from overwriting "
                    "subsequent manual corrections."
                ),
                changed_by="SYSTEM",
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        print(f"Updated employee records: {len(changes):,}")
        if backup_path is not None:
            print(f"Backup created: {backup_path}")
        else:
            print("No backup was needed because no employee values required changing.")
        print("Nationality classification completed successfully.")
        return 0
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
