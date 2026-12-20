
"""Telephone assignment and allowance limit management."""

import sqlite3

from modules.phone_utils import normalize_phone_number
from database.database import get_connection


def assign_telephone_number(
    telephone_number,
    employee_id,
    monthly_limit_pesewas,
    limit_type
):
    # Validate telephone number.
    if not isinstance(telephone_number, str) or not telephone_number.strip():
        raise ValueError("Telephone number cannot be empty.")

    telephone_number = normalize_phone_number(telephone_number)

    # Validate employee ID.
    if (
        not isinstance(employee_id, int)
        or isinstance(employee_id, bool)
        or employee_id <= 0
    ):
        raise ValueError("Invalid employee ID.")

    # Validate limit type.
    if not isinstance(limit_type, str):
        raise ValueError("Invalid limit type.")

    limit_type = limit_type.strip().upper()

    if limit_type not in {
        "FIXED",
        "UNLIMITED",
        "REVIEW_REQUIRED"
    }:
        raise ValueError("Invalid limit type.")

    # Validate monthly limit.
    if limit_type == "FIXED":
        if (
            not isinstance(monthly_limit_pesewas, int)
            or isinstance(monthly_limit_pesewas, bool)
            or monthly_limit_pesewas < 0
        ):
            raise ValueError(
                "FIXED limit requires a non-negative integer in pesewas."
            )

    elif monthly_limit_pesewas is not None:
        raise ValueError(
            f"{limit_type} must have a monthly limit of None."
        )

    connection = get_connection()

    try:
        # Confirm employee exists.
        employee = connection.execute("""
            SELECT employee_id
            FROM employees
            WHERE employee_id = ?
        """, (employee_id,)).fetchone()

        if employee is None:
            raise ValueError("Employee does not exist.")

        # Create assignment.
        cursor = connection.execute("""
            INSERT INTO telephone_assignments (
                telephone_number,
                employee_id,
                monthly_limit_pesewas,
                limit_type
            )
            VALUES (?, ?, ?, ?)
        """, (
            telephone_number,
            employee_id,
            monthly_limit_pesewas,
            limit_type
        ))

        assignment_id = cursor.lastrowid
        connection.commit()

        return assignment_id

    except sqlite3.IntegrityError as exc:
        connection.rollback()
        raise ValueError(
            f"Telephone assignment failed: {exc}"
        ) from exc

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()
