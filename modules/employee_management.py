
"""Employee registration and management."""

import sqlite3

from database.database import get_connection


def register_employee(full_name, department_id=None):
    """Register an employee and optionally assign a department."""

    if not isinstance(full_name, str) or not full_name.strip():
        raise ValueError("Employee name cannot be empty.")

    if department_id is not None:
        if (
            not isinstance(department_id, int)
            or isinstance(department_id, bool)
            or department_id <= 0
        ):
            raise ValueError("Invalid department ID.")

    connection = get_connection()

    try:
        # Confirm that the department exists.
        if department_id is not None:
            department = connection.execute("""
                SELECT department_id
                FROM departments
                WHERE department_id = ?
            """, (department_id,)).fetchone()

            if department is None:
                raise ValueError("Department does not exist.")

        cursor = connection.execute("""
            INSERT INTO employees (
                full_name,
                department_id
            )
            VALUES (?, ?)
        """, (full_name.strip(), department_id))

        employee_id = cursor.lastrowid
        connection.commit()

        return employee_id

    except sqlite3.IntegrityError as exc:
        connection.rollback()
        raise ValueError(
            f"Employee registration failed: {exc}"
        ) from exc

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()
