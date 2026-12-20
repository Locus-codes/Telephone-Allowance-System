
"""Department registration and retrieval."""

import sqlite3

from database.database import get_connection


def register_department(department_name):
    """Register a new department and return its ID."""

    if not isinstance(department_name, str) or not department_name.strip():
        raise ValueError("Department name cannot be empty.")

    department_name = department_name.strip()

    connection = get_connection()

    try:
        cursor = connection.execute("""
            INSERT INTO departments (department_name)
            VALUES (?)
        """, (department_name,))

        department_id = cursor.lastrowid
        connection.commit()

        return department_id

    except sqlite3.IntegrityError as exc:
        connection.rollback()
        raise ValueError(
            f"Department registration failed: {exc}"
        ) from exc

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


def get_all_departments():
    """Retrieve all registered departments."""

    connection = get_connection()

    try:
        rows = connection.execute("""
            SELECT department_id, department_name, created_at
            FROM departments
            ORDER BY department_name
        """).fetchall()

        return [dict(row) for row in rows]

    finally:
        connection.close()


def get_department_by_id(department_id):
    """Retrieve a department using its ID."""

    if (
        not isinstance(department_id, int)
        or isinstance(department_id, bool)
        or department_id <= 0
    ):
        raise ValueError("Invalid department ID.")

    connection = get_connection()

    try:
        row = connection.execute("""
            SELECT department_id, department_name, created_at
            FROM departments
            WHERE department_id = ?
        """, (department_id,)).fetchone()

        return dict(row) if row else None

    finally:
        connection.close()
