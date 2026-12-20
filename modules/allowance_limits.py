"""Effective-dated telephone assignment allowance limits.

Legacy assignment limit columns remain the fallback for months before the
first effective-dated limit row. New changes are appended, never overwritten.
"""
from __future__ import annotations

from datetime import date
import re
import sqlite3
from typing import Any


def next_billing_month(today: date | None = None) -> str:
    """Return the month immediately following the current calendar month."""
    today = today or date.today()
    year = today.year + (1 if today.month == 12 else 0)
    month = 1 if today.month == 12 else today.month + 1
    return f"{year:04d}-{month:02d}"


def validate_effective_month(value: str) -> str:
    value = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
        raise ValueError("Effective month must use YYYY-MM format.")
    return value


def normalize_limit(limit_type: str, monthly_limit_pesewas: int | None):
    limit_type = str(limit_type or "").strip().upper()
    if limit_type not in {"FIXED", "UNLIMITED", "REVIEW_REQUIRED"}:
        raise ValueError("Select Fixed, Unlimited or Requires Review.")

    if limit_type == "FIXED":
        if monthly_limit_pesewas is None:
            raise ValueError("A fixed limit requires a monthly amount.")
        if isinstance(monthly_limit_pesewas, bool) or int(monthly_limit_pesewas) < 0:
            raise ValueError("The monthly limit must be a non-negative amount.")
        amount = int(monthly_limit_pesewas)
        # Existing business rule: GHS 0 in the roster means Unlimited.
        if amount == 0:
            return "UNLIMITED", None
        return "FIXED", amount

    if monthly_limit_pesewas not in (None, 0):
        raise ValueError("Unlimited and Review Required limits must not have a monetary amount.")
    return limit_type, None


def ensure_limit_history_table(connection: sqlite3.Connection) -> None:
    """Create the limit history table/index when the migration has been applied."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS telephone_assignment_limits (
            limit_change_id INTEGER PRIMARY KEY,
            assignment_id INTEGER NOT NULL,
            effective_from_month TEXT NOT NULL,
            limit_type TEXT NOT NULL
                CHECK (limit_type IN ('FIXED', 'UNLIMITED', 'REVIEW_REQUIRED')),
            monthly_limit_pesewas INTEGER,
            reason TEXT NOT NULL,
            roster_import_id INTEGER,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (assignment_id)
                REFERENCES telephone_assignments(assignment_id) ON DELETE RESTRICT,
            FOREIGN KEY (roster_import_id)
                REFERENCES employee_roster_imports(roster_import_id) ON DELETE RESTRICT,
            CHECK (length(effective_from_month) = 7),
            CHECK (monthly_limit_pesewas IS NULL OR monthly_limit_pesewas >= 0),
            CHECK (
                (limit_type = 'FIXED' AND monthly_limit_pesewas IS NOT NULL)
                OR
                (limit_type IN ('UNLIMITED', 'REVIEW_REQUIRED') AND monthly_limit_pesewas IS NULL)
            ),
            CHECK (length(trim(reason)) > 0),
            UNIQUE (assignment_id, effective_from_month)
        )
        """
    )
    connection.execute(
        """CREATE INDEX IF NOT EXISTS idx_assignment_limit_month
           ON telephone_assignment_limits(assignment_id, effective_from_month)"""
    )


def get_effective_assignment_limit(
    connection: sqlite3.Connection,
    assignment_id: int,
    period_month: str,
    fallback_limit_type: str,
    fallback_monthly_limit_pesewas: int | None,
) -> tuple[str, int | None, str | None]:
    """Return the most recent limit effective by period_month, or legacy value."""
    try:
        row = connection.execute(
            """
            SELECT limit_type, monthly_limit_pesewas, effective_from_month
            FROM telephone_assignment_limits
            WHERE assignment_id = ? AND effective_from_month <= ?
            ORDER BY effective_from_month DESC, limit_change_id DESC
            LIMIT 1
            """,
            (assignment_id, period_month),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).casefold():
            return fallback_limit_type, fallback_monthly_limit_pesewas, None
        raise
    if row is None:
        return fallback_limit_type, fallback_monthly_limit_pesewas, None
    return row["limit_type"], row["monthly_limit_pesewas"], row["effective_from_month"]


def add_assignment_limit_change(
    connection: sqlite3.Connection,
    assignment_id: int,
    limit_type: str,
    monthly_limit_pesewas: int | None,
    effective_from_month: str,
    reason: str,
    roster_import_id: int | None = None,
) -> int:
    """Append an effective-dated limit change without modifying legacy fields."""
    effective_from_month = validate_effective_month(effective_from_month)
    limit_type, monthly_limit_pesewas = normalize_limit(
        limit_type, monthly_limit_pesewas
    )
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("A reason is required for every allowance limit change.")

    ensure_limit_history_table(connection)
    existing = connection.execute(
        """
        SELECT limit_change_id, limit_type, monthly_limit_pesewas
        FROM telephone_assignment_limits
        WHERE assignment_id = ? AND effective_from_month = ?
        """,
        (assignment_id, effective_from_month),
    ).fetchone()
    if existing:
        if (
            existing["limit_type"] == limit_type
            and existing["monthly_limit_pesewas"] == monthly_limit_pesewas
        ):
            return int(existing["limit_change_id"])
        raise ValueError(
            f"A limit change already exists for {effective_from_month}. "
            "Choose another effective month or review the existing change."
        )

    cursor = connection.execute(
        """
        INSERT INTO telephone_assignment_limits (
            assignment_id, effective_from_month, limit_type,
            monthly_limit_pesewas, reason, roster_import_id
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            assignment_id, effective_from_month, limit_type,
            monthly_limit_pesewas, reason, roster_import_id,
        ),
    )
    return int(cursor.lastrowid)


# PySide6 dialog is defined in this module because qt_main.py imports it here.
# Keeping it alongside the limit-history helpers ensures the application and
# module package expose the same public API.
from decimal import Decimal, InvalidOperation

from PySide6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QFormLayout,
    QLabel,
    QComboBox,
    QLineEdit,
    QPushButton,
    QHBoxLayout,
    QMessageBox,
)

from database.database import get_connection


class AssignmentLimitDialog(QDialog):
    """Collect an effective-dated limit change for a current assignment.

    The dialog only collects and validates values. The caller is responsible
    for saving the change and its audit event in one database transaction.
    """

    def __init__(self, assignment_id: int, parent=None):
        super().__init__(parent)
        self.assignment_id = int(assignment_id)
        self.change_data: dict[str, Any] | None = None
        self.assignment = None

        self.setWindowTitle("Edit Telephone Allowance Limit")
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        self.assignment_label = QLabel("Loading assignment details...")
        self.assignment_label.setWordWrap(True)
        layout.addWidget(self.assignment_label)

        form = QFormLayout()
        form.setSpacing(10)

        self.limit_type_input = QComboBox()
        self.limit_type_input.addItem("Fixed allowance", "FIXED")
        self.limit_type_input.addItem("Unlimited", "UNLIMITED")
        self.limit_type_input.addItem("Requires review", "REVIEW_REQUIRED")

        self.limit_input = QLineEdit()
        self.limit_input.setPlaceholderText("e.g. 150.00")

        self.effective_month_input = QLineEdit(next_billing_month())
        self.effective_month_input.setPlaceholderText("YYYY-MM")

        self.reason_input = QLineEdit()
        self.reason_input.setPlaceholderText("Explain why the limit is changing")

        form.addRow("Limit Type:", self.limit_type_input)
        form.addRow("Monthly Limit (GHS):", self.limit_input)
        form.addRow("Effective Month:", self.effective_month_input)
        form.addRow("Reason:", self.reason_input)
        layout.addLayout(form)

        self.note_label = QLabel(
            "The change is stored as a new limit-history entry. Earlier "
            "monthly limits are preserved. GHS 0.00 is treated as Unlimited."
        )
        self.note_label.setWordWrap(True)
        self.note_label.setObjectName("mutedText")
        layout.addWidget(self.note_label)

        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel_button = QPushButton("Cancel")
        self.save_button = QPushButton("Save Limit Change")
        self.save_button.setObjectName("actionButton")
        cancel_button.clicked.connect(self.reject)
        self.save_button.clicked.connect(self.accept)
        buttons.addWidget(cancel_button)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)

        self.limit_type_input.currentIndexChanged.connect(
            self._update_limit_input_state
        )

        self._load_assignment()
        self._update_limit_input_state()

    def _load_assignment(self) -> None:
        connection = None
        try:
            connection = get_connection()
            self.assignment = connection.execute(
                """
                SELECT
                    ta.assignment_id,
                    ta.telephone_number,
                    ta.limit_type,
                    ta.monthly_limit_pesewas,
                    e.full_name,
                    d.department_name
                FROM telephone_assignments ta
                LEFT JOIN employees e
                    ON e.employee_id = ta.employee_id
                LEFT JOIN departments d
                    ON d.department_id = e.department_id
                WHERE ta.assignment_id = ?
                  AND ta.assigned_to IS NULL
                """,
                (self.assignment_id,),
            ).fetchone()

            if self.assignment is None:
                self.assignment_label.setText(
                    "This telephone assignment is no longer current. "
                    "Close this window and refresh the assignments list."
                )
                self.save_button.setEnabled(False)
                return

            effective_month = next_billing_month()
            current_type, current_amount, current_effective_month = (
                get_effective_assignment_limit(
                    connection,
                    self.assignment_id,
                    effective_month,
                    self.assignment["limit_type"],
                    self.assignment["monthly_limit_pesewas"],
                )
            )

            employee = self.assignment["full_name"] or "Unknown employee"
            department = self.assignment["department_name"] or "Unassigned department"
            self.assignment_label.setText(
                f"Telephone: {self.assignment['telephone_number']}\n"
                f"Employee: {employee}\n"
                f"Department: {department}\n"
                f"Currently effective limit for {effective_month}: "
                f"{self._format_limit(current_type, current_amount)}"
            )

            type_index = self.limit_type_input.findData(current_type)
            if type_index >= 0:
                self.limit_type_input.setCurrentIndex(type_index)

            if current_type == "FIXED" and current_amount is not None:
                self.limit_input.setText(f"{current_amount / 100:.2f}")

            # The default remains the next billing month. Existing scheduled
            # changes are not preselected because a new change needs an
            # explicitly chosen effective month and a distinct audit reason.
            self.effective_month_input.setText(next_billing_month())

        except Exception as exc:
            self.assignment_label.setText(
                "Unable to load the selected telephone assignment."
            )
            self.save_button.setEnabled(False)
            QMessageBox.critical(
                self,
                "Assignment Loading Error",
                str(exc),
            )
        finally:
            if connection:
                connection.close()

    @staticmethod
    def _format_limit(limit_type: str, amount: int | None) -> str:
        if limit_type == "UNLIMITED":
            return "Unlimited"
        if limit_type == "REVIEW_REQUIRED":
            return "Requires review"
        if amount is None:
            return "Invalid configuration"
        return f"GHS {amount / 100:,.2f}"

    def _update_limit_input_state(self, *_args) -> None:
        is_fixed = self.limit_type_input.currentData() == "FIXED"
        self.limit_input.setEnabled(is_fixed)
        if not is_fixed:
            self.limit_input.clear()

    def accept(self) -> None:
        if self.assignment is None:
            QMessageBox.warning(
                self,
                "Assignment Unavailable",
                "The selected assignment is no longer current. Refresh the list and try again.",
            )
            return

        limit_type = self.limit_type_input.currentData()
        monthly_limit_pesewas = None

        if limit_type == "FIXED":
            raw_amount = self.limit_input.text().strip()
            if not raw_amount:
                QMessageBox.warning(
                    self,
                    "Monthly Limit Required",
                    "Enter a monthly limit for a Fixed allowance.",
                )
                self.limit_input.setFocus()
                return

            try:
                amount = Decimal(raw_amount.replace(",", ""))
            except InvalidOperation:
                QMessageBox.warning(
                    self,
                    "Invalid Monthly Limit",
                    "Enter a valid amount, for example 150.00.",
                )
                self.limit_input.setFocus()
                return

            if not amount.is_finite() or amount < 0:
                QMessageBox.warning(
                    self,
                    "Invalid Monthly Limit",
                    "The monthly limit must be a non-negative amount.",
                )
                self.limit_input.setFocus()
                return

            pesewas = amount * 100
            if pesewas != pesewas.to_integral_value():
                QMessageBox.warning(
                    self,
                    "Invalid Monthly Limit",
                    "Use no more than two decimal places.",
                )
                self.limit_input.setFocus()
                return

            monthly_limit_pesewas = int(pesewas)

        try:
            limit_type, monthly_limit_pesewas = normalize_limit(
                limit_type,
                monthly_limit_pesewas,
            )
            effective_from_month = validate_effective_month(
                self.effective_month_input.text()
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Limit Change", str(exc))
            self.effective_month_input.setFocus()
            return

        reason = self.reason_input.text().strip()
        if not reason:
            QMessageBox.warning(
                self,
                "Reason Required",
                "Enter a reason for changing this allowance limit.",
            )
            self.reason_input.setFocus()
            return

        self.change_data = {
            "assignment_id": self.assignment_id,
            "limit_type": limit_type,
            "monthly_limit_pesewas": monthly_limit_pesewas,
            "effective_from_month": effective_from_month,
            "reason": reason,
        }
        super().accept()
