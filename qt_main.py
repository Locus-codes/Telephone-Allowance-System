
"""Main desktop application for the Telephone Allowance System."""

import sys
import re
import html
from decimal import Decimal, InvalidOperation
from datetime import date, timedelta

from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QHBoxLayout,
    QStackedWidget,
    QFrame,
    QGridLayout,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QMessageBox,
    QInputDialog,
    QLineEdit,
    QCheckBox,
    QToolButton,
    QMenu,
    QDialog,
    QFormLayout,
    QFileDialog,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QSplitter,
)
from PySide6.QtCore import Qt, QThread, Signal, QTimer
from PySide6.QtGui import QColor, QBrush, QAction

from database.database import (
    DATABASE_PATH,
    create_database,
    get_connection,
    insert_audit_event,
    migrate_legacy_database,
)
from modules.phone_utils import normalize_phone_number
from modules.pdf_extractor import extract_billing_records
from modules.billing_import import (
    import_billing_data,
    money_to_pesewas,
    get_calendar_period,
)
from modules.allowance_calculation import calculate_monthly_allowances
from modules.monthly_report import export_monthly_report
from modules.nationality_utils import classify_nationality
from modules.employee_roster import EmployeeRosterImportDialog
from modules.allowance_limits import (
    AssignmentLimitDialog,
    add_assignment_limit_change,
    get_effective_assignment_limit,
    next_billing_month,
)



# ============================================================
# MENU-BASED SELECTOR (replaces QComboBox throughout the app)
# ============================================================

class MenuSelect(QToolButton):
    """Button-based selector with a styled QMenu popup and combo-like API."""

    currentIndexChanged = Signal(int)
    currentTextChanged = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items = []
        self._index = -1
        self.setObjectName("menuSelect")
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.setText("Select an option")
        self.setMinimumHeight(40)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._menu = QMenu(self)
        self._menu.setObjectName("menuSelectPopup")
        self._menu.setMinimumWidth(220)
        self.setMenu(self._menu)

    def addItem(self, text, userData=None):
        action = QAction(str(text), self._menu)
        action.setData(userData)
        action.triggered.connect(lambda checked=False, a=action: self._choose_action(a))
        self._menu.addAction(action)
        self._items.append({"text": str(text), "data": userData, "roles": {}, "action": action})
        if self._index < 0:
            self.setCurrentIndex(0)

    def addItems(self, texts):
        for text in texts:
            self.addItem(text)

    def _choose_action(self, action):
        for i, item in enumerate(self._items):
            if item["action"] is action:
                self.setCurrentIndex(i)
                break

    def setCurrentIndex(self, index):
        index = int(index)
        if index < -1 or index >= len(self._items):
            return
        if index == self._index:
            return
        self._index = index
        if index < 0:
            self.setText("Select an option")
        else:
            item = self._items[index]
            self.setText(item["text"])
            for i, entry in enumerate(self._items):
                entry["action"].setCheckable(True)
                entry["action"].setChecked(i == index)
        self.currentIndexChanged.emit(index)
        self.currentTextChanged.emit(self.currentText())

    def currentIndex(self):
        return self._index

    def currentText(self):
        return self._items[self._index]["text"] if 0 <= self._index < len(self._items) else ""

    def currentData(self):
        return self.itemData(self._index)

    def itemData(self, index, role=Qt.ItemDataRole.UserRole):
        if not 0 <= int(index) < len(self._items):
            return None
        item = self._items[int(index)]
        if role == Qt.ItemDataRole.UserRole:
            return item["data"]
        return item["roles"].get(int(role))

    def setItemData(self, index, value, role=Qt.ItemDataRole.UserRole):
        if 0 <= int(index) < len(self._items):
            item = self._items[int(index)]
            if role == Qt.ItemDataRole.UserRole:
                item["data"] = value
                item["action"].setData(value)
            else:
                item["roles"][int(role)] = value

    def findData(self, value, role=Qt.ItemDataRole.UserRole):
        for i in range(len(self._items)):
            if self.itemData(i, role) == value:
                return i
        return -1

    def findText(self, text, flags=Qt.MatchFlag.MatchExactly):
        """Return the index of an item whose displayed text matches text.

        This mirrors the QComboBox method used by existing report-loading code.
        """
        target = str(text)
        for i, item in enumerate(self._items):
            candidate = item["text"]
            if flags & Qt.MatchFlag.MatchCaseSensitive:
                matches = candidate == target
            else:
                matches = candidate.casefold() == target.casefold()
            if matches:
                return i
        return -1

    def count(self):
        return len(self._items)

    def clear(self):
        self._menu.clear()
        self._items.clear()
        self._index = -1
        self.setText("Select an option")


# ============================================================
# HELPER FUNCTIONS
# ============================================================

def money_display(value):
    """Display a monetary value with the GHS currency label."""
    try:
        pesewas = money_to_pesewas(value)
        return f"GHS {pesewas / 100:,.2f}"
    except (ValueError, TypeError, InvalidOperation):
        return str(value)


def money_number_display(pesewas):
    """Display pesewas as a compact GHS amount without the currency label."""
    if pesewas is None:
        return "N/A"

    return f"{pesewas / 100:,.2f}"


def get_employee_assignments(period_month=None):
    """Return assignment candidates keyed by normalized telephone number.

    When a billing month is supplied, historical assignments overlapping that
    month are returned. Without a valid month, only current assignments are
    returned for an initial best-effort preview.
    """
    connection = None
    try:
        connection = get_connection()

        parameters = ()
        date_filter = "ta.assigned_to IS NULL"
        if period_month:
            try:
                start_date, end_date = get_calendar_period(period_month)
                date_filter = """
                    (ta.assigned_from IS NULL OR date(ta.assigned_from) <= date(?))
                    AND (ta.assigned_to IS NULL OR date(ta.assigned_to) >= date(?))
                """
                parameters = (end_date, start_date)
            except ValueError:
                # The user may not have entered a month yet. Show current
                # ownership provisionally; the preview refreshes when a month
                # is entered.
                date_filter = "ta.assigned_to IS NULL"
                parameters = ()

        rows = connection.execute(f"""
            SELECT
                ta.assignment_id,
                ta.telephone_number,
                ta.employee_id,
                ta.monthly_limit_pesewas,
                ta.limit_type,
                ta.assigned_from,
                ta.assigned_to,
                ta.assignment_date_basis,
                e.full_name,
                e.nationality,
                d.department_name
            FROM telephone_assignments ta
            JOIN employees e ON ta.employee_id = e.employee_id
            LEFT JOIN departments d ON d.department_id = e.department_id
            WHERE {date_filter}
            ORDER BY COALESCE(ta.assigned_from, ta.created_at), ta.assignment_id
        """, parameters).fetchall()

        assignments = {}
        for row in rows:
            try:
                phone = normalize_phone_number(row["telephone_number"])
            except (ValueError, TypeError):
                phone = str(row["telephone_number"])

            assignments.setdefault(phone, []).append(dict(row))

        return assignments
    finally:
        if connection:
            connection.close()


def get_preview_financial_values(amount, assignment):
    """Return readable limit and excess values for one assignment candidate."""
    if not assignment:
        return "N/A", "N/A"
    if isinstance(assignment, list):
        if len(assignment) != 1:
            return "Review required", "N/A"
        assignment = assignment[0]

    limit_type = assignment.get("limit_type")
    monthly_limit = assignment.get("monthly_limit_pesewas")

    if limit_type == "UNLIMITED":
        return "Unlimited", "GHS 0.00"
    if limit_type == "REVIEW_REQUIRED":
        return "Review required", "N/A"
    if limit_type != "FIXED" or monthly_limit is None:
        return "Review required", "N/A"

    try:
        expenditure_pesewas = money_to_pesewas(amount)
        if expenditure_pesewas < 0 or monthly_limit < 0:
            return "Review required", "N/A"
        excess_pesewas = max(0, expenditure_pesewas - monthly_limit)
        return money_number_display(monthly_limit), money_number_display(excess_pesewas)
    except (ValueError, TypeError, InvalidOperation):
        return money_number_display(monthly_limit), "N/A"


def create_table_item(value, alignment=None):
    """Create a non-editable table item."""

    item = QTableWidgetItem(str(value))

    if alignment is not None:
        item.setTextAlignment(alignment)

    return item


# ============================================================
# STATISTICS CARD
# ============================================================

class StatCard(QFrame):

    def __init__(self, title, value, description):
        super().__init__()

        self.setObjectName("statCard")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(8)

        self.title_label = QLabel(title)
        self.title_label.setObjectName("mutedText")

        self.value_label = QLabel(value)
        self.value_label.setObjectName("statValue")

        self.description_label = QLabel(description)
        self.description_label.setObjectName("mutedText")

        layout.addWidget(self.title_label)
        layout.addWidget(self.value_label)
        layout.addWidget(self.description_label)

    def update_value(self, value, description=None):
        self.value_label.setText(str(value))

        if description is not None:
            self.description_label.setText(description)


class ResponsiveEmployeeSplitter(QSplitter):
    """Keep employee details beside the directory on wide screens and
    stack them vertically when the available width becomes narrow."""

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setChildrenCollapsible(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        target = (
            Qt.Orientation.Vertical
            if self.width() < 1120
            else Qt.Orientation.Horizontal
        )
        if self.orientation() != target:
            self.setOrientation(target)
            if target == Qt.Orientation.Vertical:
                self.setSizes([420, 360])
            else:
                self.setSizes([690, 460])


# ============================================================
# EMPLOYEE REGISTRATION / EDIT DIALOG
# ============================================================

class EmployeeDialog(QDialog):
    """Create or edit an employee, with optional initial number assignment."""

    def __init__(self, parent=None, employee_id=None):
        super().__init__(parent)
        self.employee_id = employee_id
        self.is_editing = employee_id is not None
        self.employee_data = None
        self.setWindowTitle("Edit Employee" if self.is_editing else "Register Employee")
        self.setMinimumWidth(500)

        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        form = QFormLayout()
        form.setSpacing(11)

        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("Enter employee's full name")

        self.department_input = MenuSelect()
        self.department_input.addItem("Select department", None)
        self.load_departments()

        self.nationality_input = MenuSelect()
        self.nationality_input.addItem("Chinese", "CHINESE")
        self.nationality_input.addItem("Ghanaian", "GHANAIAN")
        self.nationality_input.setCurrentIndex(1)
        self.name_input.textChanged.connect(self.update_nationality_from_name)

        self.active_input = QCheckBox("Employee is active")
        self.active_input.setChecked(True)

        form.addRow("Full Name:", self.name_input)
        form.addRow("Department:", self.department_input)
        form.addRow("Nationality:", self.nationality_input)
        form.addRow("Employment Status:", self.active_input)
        layout.addLayout(form)

        self.number_group = None
        self.number_input = None
        self.limit_type_input = None
        self.limit_input = None

        if not self.is_editing:
            self.number_group = QFrame()
            self.number_group.setObjectName("statCard")
            group_layout = QVBoxLayout(self.number_group)
            group_layout.setContentsMargins(14, 12, 14, 12)
            group_layout.setSpacing(9)

            group_title = QLabel("Optional telephone assignment")
            group_title.setObjectName("sectionTitle")
            group_layout.addWidget(group_title)

            number_form = QFormLayout()
            self.number_input = MenuSelect()
            self.number_input.addItem("Do not assign a number now", None)
            self.load_available_numbers()

            self.limit_type_input = MenuSelect()
            self.limit_type_input.addItem("Requires review", "REVIEW_REQUIRED")
            self.limit_type_input.addItem("Fixed allowance", "FIXED")
            self.limit_type_input.addItem("Unlimited", "UNLIMITED")

            self.limit_input = QLineEdit()
            self.limit_input.setPlaceholderText("e.g. 70.00")
            self.limit_type_input.currentIndexChanged.connect(self.update_limit_input)
            self.number_input.currentIndexChanged.connect(self.update_assignment_controls)

            number_form.addRow("Available Number:", self.number_input)
            number_form.addRow("Limit Type:", self.limit_type_input)
            number_form.addRow("Monthly Limit (GHS):", self.limit_input)
            group_layout.addLayout(number_form)

            note = QLabel(
                "Only active, unassigned numbers are shown. You can register "
                "the employee without assigning a number."
            )
            note.setObjectName("mutedText")
            note.setWordWrap(True)
            group_layout.addWidget(note)
            layout.addWidget(self.number_group)
            self.update_assignment_controls()

        buttons = QHBoxLayout()
        cancel_button = QPushButton("Cancel")
        save_button = QPushButton("Save Changes" if self.is_editing else "Save Employee")
        save_button.setObjectName("actionButton")
        cancel_button.clicked.connect(self.reject)
        save_button.clicked.connect(self.accept)
        buttons.addStretch()
        buttons.addWidget(cancel_button)
        buttons.addWidget(save_button)
        layout.addLayout(buttons)

        if self.is_editing:
            self.load_employee()

    def update_nationality_from_name(self, full_name):
        """Suggest nationality from the employee name; user may override it."""
        suggested = classify_nationality(full_name)
        index = self.nationality_input.findData(suggested)
        if index >= 0:
            previous = self.nationality_input.blockSignals(True)
            self.nationality_input.setCurrentIndex(index)
            self.nationality_input.blockSignals(previous)

    def load_departments(self):
        connection = None
        try:
            connection = get_connection()
            departments = connection.execute("""
                SELECT department_id, department_name
                FROM departments
                ORDER BY sort_order, department_name
            """).fetchall()
            for department in departments:
                self.department_input.addItem(
                    department["department_name"], department["department_id"]
                )
        except Exception as exc:
            QMessageBox.critical(self, "Department Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

    def load_available_numbers(self):
        connection = None
        try:
            connection = get_connection()
            numbers = connection.execute("""
                SELECT telephone_number
                FROM v_telephone_number_inventory
                WHERE operational_status = 'AVAILABLE'
                ORDER BY telephone_number
            """).fetchall()
            for row in numbers:
                self.number_input.addItem(row["telephone_number"], row["telephone_number"])
        except Exception as exc:
            QMessageBox.critical(self, "Number Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

    def load_employee(self):
        connection = None
        try:
            connection = get_connection()
            employee = connection.execute("""
                SELECT employee_id, full_name, department_id, nationality, is_active
                FROM employees
                WHERE employee_id = ?
            """, (self.employee_id,)).fetchone()
            if employee is None:
                raise ValueError("The selected employee no longer exists.")

            self.name_input.setText(employee["full_name"])
            department_index = self.department_input.findData(employee["department_id"])
            self.department_input.setCurrentIndex(max(0, department_index))
            stored_nationality = employee["nationality"]
            if stored_nationality not in {"CHINESE", "GHANAIAN"}:
                stored_nationality = classify_nationality(employee["full_name"])
            nationality_index = self.nationality_input.findData(stored_nationality)
            self.nationality_input.setCurrentIndex(max(0, nationality_index))
            self.active_input.setChecked(bool(employee["is_active"]))
        except Exception as exc:
            QMessageBox.critical(self, "Employee Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

    def update_limit_input(self):
        if self.limit_input is None:
            return
        is_fixed = self.limit_type_input.currentData() == "FIXED"
        self.limit_input.setEnabled(is_fixed)
        if not is_fixed:
            self.limit_input.clear()

    def update_assignment_controls(self):
        has_number = self.number_input is not None and self.number_input.currentData() is not None
        self.limit_type_input.setEnabled(has_number)
        self.limit_input.setEnabled(
            has_number and self.limit_type_input.currentData() == "FIXED"
        )
        if not has_number:
            self.limit_input.clear()

    def _parse_limit(self):
        if self.number_input is None or self.number_input.currentData() is None:
            return None, None

        limit_type = self.limit_type_input.currentData()
        if limit_type != "FIXED":
            return None, limit_type

        raw_limit = self.limit_input.text().strip()
        if not raw_limit:
            raise ValueError("Enter the monthly allowance for the selected number.")
        amount = Decimal(raw_limit.replace(",", ""))
        if not amount.is_finite() or amount < 0:
            raise ValueError("The monthly limit must be a non-negative amount.")
        pesewas = amount * 100
        if pesewas != pesewas.to_integral_value():
            raise ValueError("Use no more than two decimal places for the monthly limit.")
        return int(pesewas), limit_type

    def accept(self):
        full_name = self.name_input.text().strip()
        department_id = self.department_input.currentData()
        nationality = self.nationality_input.currentData() or classify_nationality(full_name)

        if not full_name:
            QMessageBox.warning(self, "Missing Information", "Enter the employee's full name.")
            self.name_input.setFocus()
            return
        if department_id is None:
            QMessageBox.warning(self, "Missing Department", "Select a department.")
            self.department_input.setFocus()
            return
        if nationality not in {"CHINESE", "GHANAIAN"}:
            nationality = classify_nationality(full_name)

        data = {
            "employee_id": self.employee_id,
            "full_name": full_name,
            "department_id": department_id,
            "nationality": nationality,
            "is_active": 1 if self.active_input.isChecked() else 0,
            "telephone_number": None,
            "monthly_limit_pesewas": None,
            "limit_type": None,
        }

        if not self.is_editing and self.number_input.currentData() is not None:
            try:
                monthly_limit, limit_type = self._parse_limit()
            except (ValueError, InvalidOperation) as exc:
                QMessageBox.warning(self, "Invalid Allowance", str(exc))
                return
            data.update({
                "telephone_number": self.number_input.currentData(),
                "monthly_limit_pesewas": monthly_limit,
                "limit_type": limit_type,
            })

        self.employee_data = data
        super().accept()


# ============================================================
# TELEPHONE NUMBER REGISTRATION / STATUS DIALOG
# ============================================================

class TelephoneNumberDialog(QDialog):
    """Register a telephone number or edit its service status and notes.

    When registering a new number, the user may optionally assign it to an
    existing active employee in the same transaction. Assignment is permitted
    only when the number's service status is ACTIVE.
    """

    def __init__(self, parent=None, number_data=None):
        super().__init__(parent)
        self.number_data = None
        self.is_editing = number_data is not None
        self.setWindowTitle(
            "Update Telephone Number" if self.is_editing
            else "Register Telephone Number"
        )
        self.setMinimumWidth(500)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        form = QFormLayout()
        form.setSpacing(10)

        self.phone_input = QLineEdit()
        self.phone_input.setPlaceholderText("e.g. 0244339818")
        self.status_input = MenuSelect()
        self.status_input.addItem("Unknown / not verified", "UNKNOWN")
        self.status_input.addItem("Active", "ACTIVE")
        self.status_input.addItem("Inactive", "INACTIVE")
        self.status_input.addItem("Suspended", "SUSPENDED")
        self.status_input.addItem("Retired", "RETIRED")
        self.notes_input = QLineEdit()
        self.notes_input.setPlaceholderText(
            "Reason for status change (required for inactive/suspended/retired)"
        )

        form.addRow("Telephone Number:", self.phone_input)
        form.addRow("Service Status:", self.status_input)
        form.addRow("Notes / Reason:", self.notes_input)
        layout.addLayout(form)

        self.assignment_group = None
        self.employee_input = None
        self.limit_type_input = None
        self.limit_input = None

        if not self.is_editing:
            self.assignment_group = QFrame()
            self.assignment_group.setObjectName("statCard")
            assignment_layout = QVBoxLayout(self.assignment_group)
            assignment_layout.setContentsMargins(14, 12, 14, 12)
            assignment_layout.setSpacing(8)

            assignment_title = QLabel("Optional employee assignment")
            assignment_title.setObjectName("sectionTitle")
            assignment_layout.addWidget(assignment_title)

            assignment_form = QFormLayout()
            self.employee_input = MenuSelect()
            self.employee_input.addItem("Do not assign now", None)
            self.load_active_employees()

            self.limit_type_input = MenuSelect()
            self.limit_type_input.addItem("Requires review", "REVIEW_REQUIRED")
            self.limit_type_input.addItem("Fixed allowance", "FIXED")
            self.limit_type_input.addItem("Unlimited", "UNLIMITED")

            self.limit_input = QLineEdit()
            self.limit_input.setPlaceholderText("e.g. 70.00")

            assignment_form.addRow("Assign to Employee:", self.employee_input)
            assignment_form.addRow("Limit Type:", self.limit_type_input)
            assignment_form.addRow("Monthly Limit (GHS):", self.limit_input)
            assignment_layout.addLayout(assignment_form)

            assignment_note = QLabel(
                "You can register a number without assigning it. To assign it now, "
                "set its service status to Active and select an employee."
            )
            assignment_note.setObjectName("mutedText")
            assignment_note.setWordWrap(True)
            assignment_layout.addWidget(assignment_note)
            layout.addWidget(self.assignment_group)

            self.employee_input.currentIndexChanged.connect(
                self.update_assignment_controls
            )
            self.limit_type_input.currentIndexChanged.connect(
                self.update_assignment_controls
            )
            self.status_input.currentIndexChanged.connect(
                self.update_assignment_controls
            )

        else:
            self.phone_input.setText(number_data["telephone_number"])
            self.phone_input.setEnabled(False)
            index = self.status_input.findData(number_data["service_status"])
            self.status_input.setCurrentIndex(max(0, index))
            self.notes_input.setText(number_data["notes"] or "")

        warning = QLabel(
            "Available and Assigned are calculated automatically. Only an Active "
            "number with no current assignment is Available. Inactive, Suspended, "
            "Retired and Unknown numbers cannot be assigned."
        )
        warning.setObjectName("mutedText")
        warning.setWordWrap(True)
        layout.addWidget(warning)

        buttons = QHBoxLayout()
        cancel_button = QPushButton("Cancel")
        save_button = QPushButton(
            "Save Changes" if self.is_editing else "Register Number"
        )
        save_button.setObjectName("actionButton")
        cancel_button.clicked.connect(self.reject)
        save_button.clicked.connect(self.accept)
        buttons.addStretch()
        buttons.addWidget(cancel_button)
        buttons.addWidget(save_button)
        layout.addLayout(buttons)

        if not self.is_editing:
            self.update_assignment_controls()

    def load_active_employees(self):
        connection = None
        try:
            connection = get_connection()
            rows = connection.execute("""
                SELECT e.employee_id, e.full_name, d.department_name
                FROM employees e
                LEFT JOIN departments d ON d.department_id = e.department_id
                WHERE e.is_active = 1
                ORDER BY e.full_name
            """).fetchall()
            for row in rows:
                department = row["department_name"] or "Unassigned"
                self.employee_input.addItem(
                    f'{row["full_name"]} ({department})', row["employee_id"]
                )
        except Exception as exc:
            QMessageBox.critical(self, "Employee Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

    def update_assignment_controls(self, *_):
        if self.is_editing or self.employee_input is None:
            return

        has_employee = self.employee_input.currentData() is not None
        is_active = self.status_input.currentData() == "ACTIVE"
        can_assign = has_employee and is_active

        self.employee_input.setEnabled(is_active)
        self.limit_type_input.setEnabled(can_assign)
        self.limit_input.setEnabled(
            can_assign and self.limit_type_input.currentData() == "FIXED"
        )
        if not can_assign:
            self.limit_input.clear()

    def _parse_assignment_limit(self):
        if self.employee_input is None or self.employee_input.currentData() is None:
            return None, None

        if self.status_input.currentData() != "ACTIVE":
            raise ValueError(
                "A number can only be assigned when its service status is Active."
            )

        limit_type = self.limit_type_input.currentData()
        if limit_type != "FIXED":
            return None, limit_type

        raw_limit = self.limit_input.text().strip()
        if not raw_limit:
            raise ValueError("Enter the monthly allowance for the selected employee.")

        amount = Decimal(raw_limit.replace(",", ""))
        if not amount.is_finite() or amount < 0:
            raise ValueError("The monthly limit must be a non-negative amount.")
        pesewas = amount * 100
        if pesewas != pesewas.to_integral_value():
            raise ValueError("Use no more than two decimal places for the monthly limit.")
        return int(pesewas), limit_type

    def accept(self):
        raw_phone = self.phone_input.text().strip()
        try:
            telephone_number = normalize_phone_number(raw_phone)
        except (ValueError, TypeError) as exc:
            QMessageBox.warning(self, "Invalid Telephone Number", str(exc))
            self.phone_input.setFocus()
            return

        service_status = self.status_input.currentData()
        notes = self.notes_input.text().strip()
        if service_status in {"INACTIVE", "SUSPENDED", "RETIRED"} and not notes:
            QMessageBox.warning(
                self,
                "Reason Required",
                "Enter a reason or note when marking a number Inactive, Suspended or Retired."
            )
            self.notes_input.setFocus()
            return

        employee_id = None
        monthly_limit_pesewas = None
        limit_type = None
        if not self.is_editing and self.employee_input.currentData() is not None:
            try:
                monthly_limit_pesewas, limit_type = self._parse_assignment_limit()
            except (ValueError, InvalidOperation) as exc:
                QMessageBox.warning(self, "Invalid Assignment", str(exc))
                return
            employee_id = self.employee_input.currentData()

        self.number_data = {
            "telephone_number": telephone_number,
            "service_status": service_status,
            "notes": notes or None,
            "employee_id": employee_id,
            "monthly_limit_pesewas": monthly_limit_pesewas,
            "limit_type": limit_type,
        }
        super().accept()


# ============================================================
# TELEPHONE ASSIGNMENT DIALOG
# ============================================================

class TelephoneAssignmentDialog(QDialog):
    """Assign an unassigned Active or Unknown telephone number.

    Unknown numbers are assignable only after a separate explicit confirmation.
    Their service_status remains UNKNOWN; assignment does not imply network
    verification.
    """

    def __init__(self, parent=None, telephone_number=None):
        super().__init__(parent)
        self.assignment_data = None
        self.setWindowTitle("Assign Telephone Number")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.phone_input = MenuSelect()
        self.phone_input.addItem("Select an available number", None)
        self.employee_input = MenuSelect()
        self.employee_input.addItem("Select active employee", None)
        self.limit_type_input = MenuSelect()
        self.limit_type_input.addItem("Requires review", "REVIEW_REQUIRED")
        self.limit_type_input.addItem("Fixed allowance", "FIXED")
        self.limit_type_input.addItem("Unlimited", "UNLIMITED")
        self.limit_input = QLineEdit()
        self.limit_input.setPlaceholderText("e.g. 70.00")

        self.load_assignable_numbers()
        self.load_employees()

        if telephone_number:
            index = self.phone_input.findData(telephone_number)
            if index >= 0:
                self.phone_input.setCurrentIndex(index)

        self.limit_type_input.currentIndexChanged.connect(self.update_limit_input)
        self.phone_input.currentIndexChanged.connect(self.update_number_notice)
        form.addRow("Telephone Number:", self.phone_input)
        form.addRow("Employee:", self.employee_input)
        form.addRow("Limit Type:", self.limit_type_input)
        form.addRow("Monthly Limit (GHS):", self.limit_input)
        layout.addLayout(form)

        self.number_notice = QLabel()
        self.number_notice.setObjectName("mutedText")
        self.number_notice.setWordWrap(True)
        layout.addWidget(self.number_notice)

        buttons = QHBoxLayout()
        cancel_button = QPushButton("Cancel")
        save_button = QPushButton("Assign Number")
        save_button.setObjectName("actionButton")
        cancel_button.clicked.connect(self.reject)
        save_button.clicked.connect(self.accept)
        buttons.addStretch()
        buttons.addWidget(cancel_button)
        buttons.addWidget(save_button)
        layout.addLayout(buttons)
        self.update_limit_input()
        self.update_number_notice()

    def load_assignable_numbers(self):
        """Load unassigned Active and Unknown numbers, not blocked statuses."""
        connection = None
        try:
            connection = get_connection()
            rows = connection.execute("""
                SELECT telephone_number, service_status
                FROM v_telephone_number_inventory
                WHERE operational_status IN ('AVAILABLE', 'UNKNOWN')
                  AND assignment_id IS NULL
                ORDER BY
                    CASE WHEN telephone_number = '0244339818' THEN 0 ELSE 1 END,
                    telephone_number
            """).fetchall()
            for row in rows:
                status = row["service_status"]
                label = row["telephone_number"]
                if status == "UNKNOWN":
                    label += " — UNKNOWN (confirmation required)"
                else:
                    label += " — ACTIVE"
                self.phone_input.addItem(label, row["telephone_number"])
                index = self.phone_input.count() - 1
                self.phone_input.setItemData(index, status, Qt.ItemDataRole.UserRole + 1)
        except Exception as exc:
            QMessageBox.critical(self, "Number Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

    def load_employees(self):
        connection = None
        try:
            connection = get_connection()
            rows = connection.execute("""
                SELECT e.employee_id, e.full_name, d.department_name
                FROM employees e
                LEFT JOIN departments d ON d.department_id = e.department_id
                WHERE e.is_active = 1
                ORDER BY e.full_name
            """).fetchall()
            for row in rows:
                department = row["department_name"] or "Unassigned"
                self.employee_input.addItem(
                    f'{row["full_name"]} ({department})', row["employee_id"]
                )
        except Exception as exc:
            QMessageBox.critical(self, "Employee Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

    def update_limit_input(self):
        is_fixed = self.limit_type_input.currentData() == "FIXED"
        self.limit_input.setEnabled(is_fixed)
        if not is_fixed:
            self.limit_input.clear()

    def update_number_notice(self, *_):
        index = self.phone_input.currentIndex()
        status = self.phone_input.itemData(index, Qt.ItemDataRole.UserRole + 1) if index >= 0 else None
        if status == "UNKNOWN":
            self.number_notice.setText(
                "This number has not been verified as active. You may assign it only "
                "after confirming that the employee is its intended owner. Its service "
                "status will remain UNKNOWN until separately verified."
            )
        elif status == "ACTIVE":
            self.number_notice.setText(
                "This number is verified Active and currently unassigned."
            )
        else:
            self.number_notice.setText(
                "Only unassigned Active and Unknown numbers are listed. "
                "Inactive, Suspended and Retired numbers cannot be assigned."
            )

    def accept(self):
        telephone_number = self.phone_input.currentData()
        employee_id = self.employee_input.currentData()
        limit_type = self.limit_type_input.currentData()
        if telephone_number is None:
            QMessageBox.warning(self, "Number Required", "Select a telephone number.")
            return
        if employee_id is None:
            QMessageBox.warning(self, "Employee Required", "Select an active employee.")
            return

        service_status = self.phone_input.itemData(
            self.phone_input.currentIndex(), Qt.ItemDataRole.UserRole + 1
        )
        unknown_confirmed = False
        if service_status == "UNKNOWN":
            response = QMessageBox.question(
                self,
                "Confirm Assignment of Unknown Number",
                "The service status of this number is UNKNOWN.\n\n"
                "Do you confirm that this number belongs to the selected employee "
                "and should be assigned now?\n\n"
                "The system will keep its service status as UNKNOWN. It will not "
                "be marked Active automatically.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if response != QMessageBox.StandardButton.Yes:
                return
            unknown_confirmed = True
        elif service_status != "ACTIVE":
            QMessageBox.warning(
                self, "Number Cannot Be Assigned",
                "Only Active numbers or Unknown numbers with explicit confirmation can be assigned."
            )
            return

        monthly_limit_pesewas = None
        if limit_type == "FIXED":
            raw = self.limit_input.text().strip()
            if not raw:
                QMessageBox.warning(self, "Limit Required", "Enter a monthly limit in GHS.")
                return
            try:
                amount = Decimal(raw.replace(",", ""))
                if not amount.is_finite() or amount < 0:
                    raise ValueError
                pesewas = amount * 100
                if pesewas != pesewas.to_integral_value():
                    raise ValueError
                monthly_limit_pesewas = int(pesewas)
            except (InvalidOperation, ValueError):
                QMessageBox.warning(
                    self, "Invalid Limit",
                    "Enter a non-negative GHS amount with no more than two decimal places."
                )
                return

        self.assignment_data = {
            "telephone_number": telephone_number,
            "employee_id": employee_id,
            "monthly_limit_pesewas": monthly_limit_pesewas,
            "limit_type": limit_type,
            "allow_unknown_assignment": unknown_confirmed,
        }
        super().accept()


# ============================================================
# ASSIGNMENT HISTORY DIALOG
# ============================================================

class AssignmentHistoryDialog(QDialog):
    def __init__(self, telephone_number, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Assignment History - {telephone_number}")
        self.resize(900, 430)
        layout = QVBoxLayout(self)
        heading = QLabel(f"Assignment history for {telephone_number}")
        heading.setObjectName("sectionTitle")
        layout.addWidget(heading)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels([
            "Assignment ID", "Employee", "Department", "Assigned From",
            "Assigned To", "Limit", "Date Basis"
        ])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)

        connection = None
        try:
            connection = get_connection()
            rows = connection.execute("""
                SELECT ta.assignment_id, e.full_name, d.department_name,
                       ta.assigned_from, ta.assigned_to, ta.limit_type,
                       ta.monthly_limit_pesewas, ta.assignment_date_basis
                FROM telephone_assignments ta
                LEFT JOIN employees e ON e.employee_id = ta.employee_id
                LEFT JOIN departments d ON d.department_id = e.department_id
                WHERE ta.telephone_number = ?
                ORDER BY COALESCE(ta.assigned_from, ta.created_at), ta.assignment_id
            """, (telephone_number,)).fetchall()
            for record in rows:
                row = self.table.rowCount()
                self.table.insertRow(row)
                if record["limit_type"] == "UNLIMITED":
                    limit = "Unlimited"
                elif record["limit_type"] == "REVIEW_REQUIRED":
                    limit = "Review required"
                else:
                    limit = f'GHS {(record["monthly_limit_pesewas"] or 0) / 100:,.2f}'
                values = [
                    record["assignment_id"], record["full_name"] or "Unknown employee",
                    record["department_name"] or "Unassigned", record["assigned_from"] or "Unknown",
                    record["assigned_to"] or "Current", limit,
                    record["assignment_date_basis"]
                ]
                for column, value in enumerate(values):
                    self.table.setItem(row, column, QTableWidgetItem(str(value)))
            if not rows:
                self.table.setRowCount(1)
                self.table.setItem(0, 0, QTableWidgetItem("No assignment history found."))
                self.table.setSpan(0, 0, 1, 7)
        except Exception as exc:
            QMessageBox.critical(self, "History Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

        close_button = QPushButton("Close")
        close_button.clicked.connect(self.accept)
        layout.addWidget(close_button, alignment=Qt.AlignmentFlag.AlignRight)


# ============================================================
# PDF EXTRACTION WORKER
# ============================================================

class PDFExtractionWorker(QThread):

    progress = Signal(int, int, str)
    extraction_completed = Signal(dict)
    extraction_failed = Signal(str)

    def __init__(self, pdf_path):
        super().__init__()
        self.pdf_path = pdf_path

    def run(self):
        try:
            result = extract_billing_records(
                self.pdf_path,
                progress_callback=self.report_progress
            )
            self.extraction_completed.emit(result)

        except Exception as exc:
            self.extraction_failed.emit(str(exc))

    def report_progress(self, current, total, message):
        self.progress.emit(current, total, message)


# ============================================================
# MAIN APPLICATION
# ============================================================

class TelephoneAllowanceApp(QMainWindow):

    def __init__(self):
        super().__init__()

        self.setWindowTitle("Nex")
        self.resize(1440, 900)
        self.setMinimumSize(1024, 680)

        self.pages = {}
        self.navigation_buttons = {}

        self.extraction_result = None
        self.selected_pdf_path = None
        self.extraction_worker = None
        self.preview_rows = []
        self.preview_assignments = {}
        self.preview_assignment_lookup_available = True
        self._updating_preview_table = False
        self._preview_refresh_pending = False
        self._pending_preview_rows = set()
        self._pending_preview_numbers = set()

        self.report_result = None
        self.selected_billing_period_id = None

        self.create_interface()
        self.show_page("Dashboard")
        self.refresh_dashboard()

    # --------------------------------------------------------
    # MAIN INTERFACE
    # --------------------------------------------------------

    def create_interface(self):
        central_widget = QWidget()
        central_widget.setObjectName("applicationRoot")
        self.setCentralWidget(central_widget)

        main_layout = QHBoxLayout(central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        sidebar = self.create_sidebar()
        main_layout.addWidget(sidebar)

        self.workspace_scroll = QScrollArea()
        self.workspace_scroll.setObjectName("workspaceScroll")
        self.workspace_scroll.setWidgetResizable(True)
        self.workspace_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.workspace_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.workspace_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )

        workspace = QWidget()
        workspace.setObjectName("workspace")
        workspace.setMinimumWidth(660)

        workspace_layout = QVBoxLayout(workspace)
        workspace_layout.setContentsMargins(30, 24, 30, 30)
        workspace_layout.setSpacing(18)

        # Persistent context header: current page title, page description,
        # and an explicit indicator that this is the local/offline workspace.
        header = QFrame()
        header.setObjectName("workspaceHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(22, 16, 22, 16)
        header_layout.setSpacing(14)

        accent = QFrame()
        accent.setObjectName("headerAccent")
        accent.setFixedWidth(4)
        accent.setMinimumHeight(48)
        header_layout.addWidget(accent)

        title_layout = QVBoxLayout()
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(4)

        self.page_title = QLabel("Dashboard")
        self.page_title.setObjectName("pageTitle")

        self.page_subtitle = QLabel(
            "Overview of telephone expenditure and allowances."
        )
        self.page_subtitle.setObjectName("mutedText")
        self.page_subtitle.setWordWrap(True)

        title_layout.addWidget(self.page_title)
        title_layout.addWidget(self.page_subtitle)
        header_layout.addLayout(title_layout, 1)

        self.workspace_status = QLabel("LOCAL  /  OFFLINE")
        self.workspace_status.setObjectName("workspaceStatus")
        self.workspace_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.workspace_status.setToolTip(
            "The application stores its operational data in the local SQLite database."
        )
        header_layout.addWidget(self.workspace_status, 0, Qt.AlignmentFlag.AlignVCenter)

        workspace_layout.addWidget(header)

        self.stack = QStackedWidget()
        self.stack.setObjectName("pageStack")
        self.stack.setMinimumHeight(600)
        self.stack.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Minimum
        )

        workspace_layout.addWidget(self.stack)
        workspace_layout.addStretch()

        self.create_pages()

        self.workspace_scroll.setWidget(workspace)
        main_layout.addWidget(self.workspace_scroll, 1)

    # --------------------------------------------------------
    # SIDEBAR
    # --------------------------------------------------------

    def create_sidebar(self):
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(236)

        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(16, 25, 16, 20)
        layout.setSpacing(9)

        brand = QLabel("NEX")
        brand.setObjectName("brand")

        brand_caption = QLabel("MANAGEMENT CONSOLE")
        brand_caption.setObjectName("brandCaption")

        layout.addWidget(brand)
        layout.addWidget(brand_caption)
        layout.addSpacing(26)

        section_label = QLabel("WORKSPACE")
        section_label.setObjectName("sidebarSection")
        layout.addWidget(section_label)

        navigation = [
            "Dashboard",
            "Bill Imports",
            "Employees",
            "Telephone Number Inventory",
            "Telephone Assignments",
            "Allowance Reports",
            "Import History",
        ]

        for name in navigation:
            button = QPushButton(name)
            button.setObjectName("navButton")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(42)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

            button.clicked.connect(
                lambda checked=False, page=name:
                self.show_page(page)
            )

            self.navigation_buttons[name] = button
            layout.addWidget(button)

        layout.addStretch()

        footer_rule = QFrame()
        footer_rule.setObjectName("sidebarRule")
        footer_rule.setFixedHeight(1)
        layout.addWidget(footer_rule)

        footer = QLabel("OFFLINE MANAGEMENT SYSTEM")
        footer.setObjectName("sidebarFooter")
        layout.addWidget(footer)

        return sidebar

    # --------------------------------------------------------
    # PAGE MANAGEMENT
    # --------------------------------------------------------

    def create_pages(self):
        self.add_page("Dashboard", self.create_dashboard())
        self.add_page("Bill Imports", self.create_bill_imports_page())
        self.add_page("Employees", self.create_employees_page())
        self.add_page("Telephone Number Inventory", self.create_telephone_inventory_page())

        self.add_page(
            "Telephone Assignments",
            self.create_telephone_assignments_page()
        )

        self.add_page(
            "Allowance Reports",
            self.create_allowance_reports_page()
        )

        self.add_page(
            "Import History",
            self.create_import_history_page()
        )

    def add_page(self, name, widget):
        self.pages[name] = widget
        self.stack.addWidget(widget)

    # ========================================================
    # BILL IMPORTS PAGE
    # ========================================================

    def create_bill_imports_page(self):
        page = QWidget()
        page.setMinimumHeight(1050)

        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 20)
        layout.setSpacing(14)

        heading = QLabel("Import Telephone Bill")
        heading.setObjectName("sectionTitle")

        description = QLabel(
            "Select a bill PDF, extract its billing records "
            "and review the telephone assignments before importing."
        )
        description.setObjectName("mutedText")
        description.setWordWrap(True)

        layout.addWidget(heading)
        layout.addWidget(description)

        file_layout = QHBoxLayout()

        self.pdf_path_input = QLineEdit()
        self.pdf_path_input.setPlaceholderText(
            "Select a PDF file..."
        )
        self.pdf_path_input.setReadOnly(True)

        browse_button = QPushButton("Browse PDF")
        browse_button.clicked.connect(self.browse_pdf)

        file_layout.addWidget(self.pdf_path_input, 1)
        file_layout.addWidget(browse_button)
        layout.addLayout(file_layout)

        controls_layout = QHBoxLayout()

        self.period_input = QLineEdit()
        self.period_input.setPlaceholderText("YYYY-MM")
        self.period_input.setMaximumWidth(180)

        self.extract_button = QPushButton("Extract PDF")
        self.extract_button.setObjectName("actionButton")
        self.extract_button.clicked.connect(
            self.start_pdf_extraction
        )

        controls_layout.addWidget(QLabel("Billing Month:"))
        controls_layout.addWidget(self.period_input)
        controls_layout.addStretch()
        controls_layout.addWidget(self.extract_button)

        layout.addLayout(controls_layout)
        self.period_input.editingFinished.connect(self.refresh_preview_table)

        self.extraction_progress = QProgressBar()
        self.extraction_progress.setRange(0, 100)
        self.extraction_progress.setValue(0)
        layout.addWidget(self.extraction_progress)

        self.extraction_status = QLabel(
            "Select a PDF file to begin."
        )
        self.extraction_status.setObjectName("mutedText")
        self.extraction_status.setWordWrap(True)
        layout.addWidget(self.extraction_status)

        summary_frame = QFrame()
        summary_frame.setObjectName("statCard")

        summary_layout = QVBoxLayout(summary_frame)
        summary_layout.setContentsMargins(14, 12, 14, 12)
        summary_layout.setSpacing(7)

        summary_heading = QLabel("EXTRACTION SUMMARY")
        summary_heading.setObjectName("mutedText")

        self.extraction_summary = QLabel(
            "No PDF has been extracted yet."
        )
        self.extraction_summary.setWordWrap(True)

        summary_layout.addWidget(summary_heading)
        summary_layout.addWidget(self.extraction_summary)

        layout.addWidget(summary_frame)

        records_heading = QLabel("Extracted Telephone Records")
        records_heading.setObjectName("sectionTitle")
        layout.addWidget(records_heading)

        preview_toolbar = QHBoxLayout()
        self.preview_count_label = QLabel("No records to display.")
        self.preview_count_label.setObjectName("mutedText")
        preview_toolbar.addWidget(self.preview_count_label, 1)

        self.reset_preview_button = QPushButton("Reset Preview Edits")
        self.reset_preview_button.setEnabled(False)
        self.reset_preview_button.clicked.connect(self.reset_preview_edits)
        preview_toolbar.addWidget(self.reset_preview_button)
        layout.addLayout(preview_toolbar)

        edit_note = QLabel(
            "Editable fields: Telephone Number, Expenditure and Correction Reason. "
            "Employee, department, limit, excess and source page are resolved or calculated. "
            "A reason is required for every changed row."
        )
        edit_note.setObjectName("mutedText")
        edit_note.setWordWrap(True)
        layout.addWidget(edit_note)

        self.extracted_table = QTableWidget(0, 8)
        self.extracted_table.setHorizontalHeaderLabels([
            "Telephone Number",
            "Assigned Employee",
            "Expenditure (GHS)",
            "Monthly Limit (GHS)",
            "Excess (GHS)",
            "Review Status",
            "Source Page",
            "Correction Reason"
        ])

        header = self.extracted_table.horizontalHeader()

        # Fixed/interactive widths prevent Qt from rescanning every preview
        # row to recalculate column widths after each edited cell.
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(7, QHeaderView.ResizeMode.Interactive)

        self.extracted_table.setColumnWidth(0, 135)
        self.extracted_table.setColumnWidth(1, 210)
        self.extracted_table.setColumnWidth(2, 130)
        self.extracted_table.setColumnWidth(3, 145)
        self.extracted_table.setColumnWidth(4, 115)
        self.extracted_table.setColumnWidth(5, 175)
        self.extracted_table.setColumnWidth(6, 80)
        self.extracted_table.setColumnWidth(7, 230)

        self.extracted_table.verticalHeader().setVisible(False)
        self.extracted_table.verticalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Fixed
        )
        self.extracted_table.verticalHeader().setDefaultSectionSize(30)
        self.extracted_table.setAlternatingRowColors(True)
        self.extracted_table.setEditTriggers(
            QTableWidget.EditTrigger.DoubleClicked
            | QTableWidget.EditTrigger.EditKeyPressed
            | QTableWidget.EditTrigger.AnyKeyPressed
        )
        self.extracted_table.cellChanged.connect(
            self.handle_preview_cell_changed
        )
        self.extracted_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self.extracted_table.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection
        )
        self.extracted_table.setMinimumHeight(420)
        self.extracted_table.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding
        )

        layout.addWidget(self.extracted_table, 1)

        self.import_button = QPushButton(
            "Confirm and Import Billing Records"
        )
        self.import_button.setObjectName("actionButton")
        self.import_button.setEnabled(False)
        self.import_button.clicked.connect(
            self.confirm_billing_import
        )

        layout.addWidget(self.import_button)

        return page

    def browse_pdf(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select PDF File",
            "",
            "PDF Files (*.pdf)"
        )

        if not file_path:
            return

        self.selected_pdf_path = file_path
        self.pdf_path_input.setText(file_path)

        self.extraction_result = None
        self.preview_rows = []
        self.extracted_table.setRowCount(0)
        self.preview_count_label.setText("No records to display.")
        self.reset_preview_button.setEnabled(False)
        self.period_input.clear()
        self.import_button.setEnabled(False)
        self.extraction_progress.setValue(0)

        self.extraction_summary.setText(
            "PDF selected. Extract it to preview the billing records."
        )
        self.extraction_status.setText(
            "PDF selected. Ready for extraction."
        )

    def start_pdf_extraction(self):
        if not self.selected_pdf_path:
            QMessageBox.warning(
                self, "No PDF Selected", "Select a PDF file first."
            )
            return

        if (
            self.extraction_worker is not None
            and self.extraction_worker.isRunning()
        ):
            return

        self.extraction_result = None
        self.preview_rows = []
        self.import_button.setEnabled(False)
        self.reset_preview_button.setEnabled(False)
        self.extract_button.setEnabled(False)
        self.extracted_table.setRowCount(0)
        self.preview_count_label.setText("Extracting records...")
        self.extraction_progress.setValue(0)

        self.extraction_status.setText(
            "Starting PDF extraction..."
        )
        self.extraction_summary.setText(
            "Reading PDF and extracting billing records..."
        )

        worker = PDFExtractionWorker(self.selected_pdf_path)

        worker.progress.connect(self.update_extraction_progress)
        worker.extraction_completed.connect(
            self.handle_extraction_completed
        )
        worker.extraction_failed.connect(
            self.handle_extraction_failed
        )
        worker.finished.connect(
            self.handle_extraction_thread_finished
        )

        self.extraction_worker = worker
        worker.start()

    def update_extraction_progress(self, current, total, message):
        self.extraction_progress.setRange(0, total)
        self.extraction_progress.setValue(current)

        self.extraction_status.setText(
            f"{message} — Page {current:,} of {total:,}"
        )

    def handle_extraction_completed(self, result):
        """Build editable preview rows without mutating the extraction result."""
        self.extraction_result = result

        account_summaries = result.get("account_summaries") or {}
        duplicates = result.get("duplicate_records") or []
        summary_page_numbers = result.get("summary_page_numbers") or {}

        period_detection = result.get("period_detection") or {}
        period_status = period_detection.get("status", "NO_DATES")
        detected_period = period_detection.get("billing_period")

        if period_status == "SINGLE_MONTH":
            self.period_input.setText(detected_period or "")
        else:
            self.period_input.clear()

        invoice_total = result.get("invoice_grand_total")
        invoice_display = money_display(invoice_total) if invoice_total is not None else "Unavailable"

        self.preview_rows = []
        for telephone_number, amount in account_summaries.items():
            self.preview_rows.append({
                "telephone_number": str(telephone_number),
                "amount": amount,
                "source_page": summary_page_numbers.get(telephone_number),
                "original_telephone_number": str(telephone_number),
                "original_amount": amount,
                "correction_reason": "",
            })

        for duplicate in duplicates:
            telephone_number = duplicate.get("telephone_number", "")
            amount = duplicate.get("grand_total")
            self.preview_rows.append({
                "telephone_number": str(telephone_number or ""),
                "amount": amount,
                "source_page": duplicate.get("page_number"),
                "original_telephone_number": str(telephone_number or ""),
                "original_amount": amount,
                "correction_reason": "",
            })

        self.refresh_preview_table()

        unique_count = len(account_summaries)
        duplicate_count = len(duplicates)
        total_records = len(self.preview_rows)
        assigned_count = sum(
            1 for row in self.preview_rows if row.get("_assignment") is not None
        )
        unassigned_count = total_records - assigned_count

        pages_without_summary = result.get("pages_without_summary") or []
        extraction_issues = result.get("extraction_issues") or []

        summary_text = (
            f"Pages processed: {result.get('pages_processed', 0):,}\n"
            f"Unique records: {unique_count:,}  |  Duplicates: {duplicate_count:,}  |  "
            f"Preview records: {total_records:,}\n"
            f"Assigned: {assigned_count:,}  |  Unassigned / review: {unassigned_count:,}\n"
            f"Pages without summaries: {len(pages_without_summary):,}  |  "
            f"Extraction errors: {len(extraction_issues):,}\n"
            f"Invoice Grand Total: {invoice_display}\n"
            f"Detected billing period: {detected_period or period_status}"
        )
        self.extraction_summary.setText(summary_text)
        self.extraction_progress.setValue(self.extraction_progress.maximum())

        if period_status == "MULTIPLE_MONTHS":
            self.import_button.setEnabled(False)
            self.extraction_status.setText(
                "Review required: this PDF contains transactions from multiple billing months."
            )
        elif not self.preview_rows:
            self.import_button.setEnabled(False)
            self.extraction_status.setText(
                "Extraction completed, but no telephone account summaries were extracted."
            )
            self.preview_count_label.setText("No telephone records were extracted.")
        else:
            self.import_button.setEnabled(True)
            if not self.preview_assignment_lookup_available:
                self.extraction_status.setText(
                    "Extraction completed, but employee matching is unavailable because "
                    "the assignment register could not be loaded. Do not rely on the "
                    "employee and limit columns until the database connection is restored."
                )
            elif period_status == "NO_DATES":
                self.extraction_status.setText(
                    "Extraction completed. Enter and verify the billing month, then review the records."
                )
            else:
                self.extraction_status.setText(
                    "Extraction completed. Review and correct the editable fields before importing."
                )

        self.extracted_table.viewport().update()

    def _preview_row_has_changes(self, record):
        """Compare edited values with the original extracted values."""
        try:
            current_phone = normalize_phone_number(record.get("telephone_number"))
        except (TypeError, ValueError):
            current_phone = str(record.get("telephone_number") or "").strip()
        try:
            original_phone = normalize_phone_number(record.get("original_telephone_number"))
        except (TypeError, ValueError):
            original_phone = str(record.get("original_telephone_number") or "").strip()

        phone_changed = current_phone != original_phone
        try:
            current_amount = money_to_pesewas(record.get("amount"))
        except (TypeError, ValueError):
            current_amount = None
        try:
            original_amount = money_to_pesewas(record.get("original_amount"))
        except (TypeError, ValueError):
            original_amount = None
        amount_changed = current_amount != original_amount
        return phone_changed or amount_changed

    def _preview_row_derived_values(self, record, duplicate_numbers):
        """Resolve employee, limit, excess and review status for one preview row."""
        raw_phone = str(record.get("telephone_number") or "").strip()
        try:
            phone = normalize_phone_number(raw_phone)
        except (TypeError, ValueError):
            return {
                "employee": "—", "limit": "—", "excess": "—",
                "status": "INVALID TELEPHONE NUMBER", "assignment": None,
                "normalized_phone": None,
            }

        if phone in duplicate_numbers:
            return {
                "employee": "Review duplicate number", "limit": "Review",
                "excess": "—", "status": "DUPLICATE — REVIEW",
                "assignment": None, "normalized_phone": phone,
            }

        candidates = self.preview_assignments.get(phone, [])
        if not self.preview_assignment_lookup_available:
            return {
                "employee": "Lookup unavailable", "limit": "—", "excess": "—",
                "status": "ASSIGNMENT LOOKUP FAILED", "assignment": None,
                "normalized_phone": phone,
            }
        if not candidates:
            return {
                "employee": "Unassigned", "limit": "—", "excess": "—",
                "status": "UNMATCHED — REVIEW", "assignment": None,
                "normalized_phone": phone,
            }
        if len(candidates) > 1:
            return {
                "employee": "Multiple assignments", "limit": "Review",
                "excess": "—", "status": "OWNERSHIP CHANGED — REVIEW",
                "assignment": None, "normalized_phone": phone,
            }

        assignment = candidates[0]
        department = assignment.get("department_name") or "Unassigned"
        employee = f"{assignment.get('full_name') or 'Unknown employee'} ({department})"
        limit_type = assignment.get("limit_type")
        limit_pesewas = assignment.get("monthly_limit_pesewas")

        try:
            expenditure_pesewas = money_to_pesewas(record.get("amount"))
            if expenditure_pesewas < 0:
                raise ValueError("Expenditure cannot be negative.")
        except (TypeError, ValueError):
            return {
                "employee": employee, "limit": "—", "excess": "—",
                "status": "INVALID EXPENDITURE", "assignment": assignment,
                "normalized_phone": phone,
            }

        if limit_type == "UNLIMITED":
            limit_display, excess_display, status = "Unlimited", "0.00", "UNLIMITED"
        elif limit_type == "FIXED" and isinstance(limit_pesewas, int) and limit_pesewas >= 0:
            excess = max(0, expenditure_pesewas - limit_pesewas)
            limit_display = money_number_display(limit_pesewas)
            excess_display = money_number_display(excess)
            status = "EXCEEDED LIMIT" if excess > 0 else "WITHIN LIMIT"
        else:
            limit_display, excess_display, status = "Review required", "—", "LIMIT REVIEW REQUIRED"

        return {
            "employee": employee, "limit": limit_display, "excess": excess_display,
            "status": status, "assignment": assignment,
            "normalized_phone": phone,
        }

    def refresh_preview_table(self):
        """Re-resolve preview rows and redraw the table safely."""
        if not hasattr(self, "extracted_table") or not self.preview_rows:
            return

        period_month = self.period_input.text().strip()
        try:
            self.preview_assignments = get_employee_assignments(period_month or None)
            self.preview_assignment_lookup_available = True
        except Exception as exc:
            self.preview_assignments = {}
            self.preview_assignment_lookup_available = False
            self.extraction_status.setText(
                "Assignment lookup failed. Corrected records can still be reviewed, "
                f"but employee matching is unavailable: {exc}"
            )

        normalized_numbers = []
        for record in self.preview_rows:
            try:
                normalized_numbers.append(
                    normalize_phone_number(record.get("telephone_number"))
                )
            except (TypeError, ValueError):
                normalized_numbers.append(None)

        number_counts = {}
        for number in normalized_numbers:
            if number:
                number_counts[number] = number_counts.get(number, 0) + 1
        duplicate_numbers = {
            number for number, count in number_counts.items() if count > 1
        }

        previous_block_state = self.extracted_table.blockSignals(True)
        self._updating_preview_table = True
        try:
            self.extracted_table.setRowCount(len(self.preview_rows))
            edited_count = 0
            assigned_count = 0

            for row_index, record in enumerate(self.preview_rows):
                derived = self._preview_row_derived_values(
                    record, duplicate_numbers
                )
                record["_assignment"] = derived["assignment"]
                record["_preview_status"] = derived["status"]
                record["_normalized_phone"] = derived["normalized_phone"]
                record["_employee_display"] = derived["employee"]

                if derived["assignment"] is not None:
                    assigned_count += 1

                changed = self._preview_row_has_changes(record)
                if changed:
                    edited_count += 1

                try:
                    amount_pesewas = money_to_pesewas(record.get("amount"))
                    amount_display = f"{amount_pesewas / 100:,.2f}"
                except (TypeError, ValueError):
                    amount_display = str(record.get("amount") or "")

                values = [
                    record.get("telephone_number", ""),
                    derived["employee"],
                    amount_display,
                    derived["limit"],
                    derived["excess"],
                    derived["status"],
                    record.get("source_page")
                    if record.get("source_page") is not None else "",
                    record.get("correction_reason", ""),
                ]

                for column, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignVCenter
                        | (
                            Qt.AlignmentFlag.AlignRight
                            if column in (2, 3, 4, 6)
                            else Qt.AlignmentFlag.AlignLeft
                        )
                    )

                    if column not in (0, 2, 7):
                        item.setFlags(
                            item.flags() & ~Qt.ItemFlag.ItemIsEditable
                        )

                    if column in (0, 2) and changed:
                        item.setBackground(QColor("#FFF2CC"))

                    if column == 7 and changed:
                        item.setBackground(QColor("#FFF2CC"))
                        item.setToolTip(
                            "Required: explain why this row was corrected."
                        )
                    elif column == 7:
                        item.setToolTip(
                            "Enter a reason if you change the telephone number "
                            "or expenditure."
                        )

                    self.extracted_table.setItem(row_index, column, item)

        finally:
            self._updating_preview_table = False
            self.extracted_table.blockSignals(previous_block_state)

        self.reset_preview_button.setEnabled(edited_count > 0)
        self.preview_count_label.setText(
            f"Displaying {len(self.preview_rows):,} records  |  "
            f"Assigned: {assigned_count:,}  |  Edited: {edited_count:,}  |  "
            f"Duplicate telephone numbers: {len(duplicate_numbers):,}"
        )
        # The preview uses fixed row heights; measuring every row after a
        # full render causes unnecessary UI stalls on large monthly bills.
        self.extracted_table.viewport().update()

    def _schedule_preview_refresh(self, row_index=None, affected_numbers=None):
        """Schedule a lightweight update for only rows affected by an edit.

        The previous implementation deferred the signal correctly but still
        rebuilt every QTableWidgetItem and re-ran row sizing for the whole PDF.
        With hundreds of bill records that blocks the GUI thread. This method
        coalesces edits and updates only the changed row, plus rows sharing the
        old/new telephone number when duplicate detection may have changed.
        """
        if row_index is not None:
            self._pending_preview_rows.add(row_index)

        if affected_numbers:
            self._pending_preview_numbers.update(
                number for number in affected_numbers if number
            )

        if self._preview_refresh_pending:
            return

        self._preview_refresh_pending = True
        QTimer.singleShot(0, self._run_scheduled_preview_refresh)

    def _set_preview_item_text(self, row_index, column, value):
        """Update an existing table cell without rebuilding the row."""
        item = self.extracted_table.item(row_index, column)
        if item is None:
            item = QTableWidgetItem("")
            if column not in (0, 2, 7):
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.extracted_table.setItem(row_index, column, item)
        text = str(value)
        if item.text() != text:
            item.setText(text)

    def _update_preview_row_in_place(self, row_index, duplicate_numbers):
        """Recalculate and repaint only the derived cells of one preview row."""
        if row_index < 0 or row_index >= len(self.preview_rows):
            return

        record = self.preview_rows[row_index]
        derived = self._preview_row_derived_values(record, duplicate_numbers)

        record["_assignment"] = derived["assignment"]
        record["_preview_status"] = derived["status"]
        record["_normalized_phone"] = derived["normalized_phone"]
        record["_employee_display"] = derived["employee"]

        # Normalize valid user input for display; retain invalid text so the
        # user can correct it and receive a precise validation message later.
        try:
            normalized_phone = normalize_phone_number(
                record.get("telephone_number")
            )
            record["telephone_number"] = normalized_phone
        except (TypeError, ValueError):
            normalized_phone = str(record.get("telephone_number") or "").strip()

        try:
            amount_pesewas = money_to_pesewas(record.get("amount"))
            amount_display = f"{amount_pesewas / 100:,.2f}"
        except (TypeError, ValueError):
            amount_display = str(record.get("amount") or "")

        changed = self._preview_row_has_changes(record)

        previous_block_state = self.extracted_table.blockSignals(True)
        try:
            # Only touch the affected cells. In particular, do not replace the
            # active editable QTableWidgetItem or recreate all columns.
            self._set_preview_item_text(row_index, 0, normalized_phone)
            self._set_preview_item_text(row_index, 1, derived["employee"])
            self._set_preview_item_text(row_index, 2, amount_display)
            self._set_preview_item_text(row_index, 3, derived["limit"])
            self._set_preview_item_text(row_index, 4, derived["excess"])
            self._set_preview_item_text(row_index, 5, derived["status"])
            self._set_preview_item_text(
                row_index,
                7,
                record.get("correction_reason", "")
            )

            for column in (0, 2, 7):
                item = self.extracted_table.item(row_index, column)
                if item is None:
                    continue
                item.setBackground(
                    QColor("#FFF2CC") if changed else QBrush()
                )
                if column == 7:
                    item.setToolTip(
                        "Required: explain why this row was corrected."
                        if changed
                        else "Enter a reason if you change the telephone number or expenditure."
                    )
        finally:
            self.extracted_table.blockSignals(previous_block_state)

    def _run_scheduled_preview_refresh(self):
        """Update affected preview rows without querying/rebuilding the full table."""
        self._preview_refresh_pending = False

        if not hasattr(self, "extracted_table") or not self.preview_rows:
            self._pending_preview_rows.clear()
            self._pending_preview_numbers.clear()
            return

        pending_rows = set(self._pending_preview_rows)
        affected_numbers = set(self._pending_preview_numbers)
        self._pending_preview_rows.clear()
        self._pending_preview_numbers.clear()

        # Duplicate detection is inexpensive and must consider the complete
        # preview, but row painting is restricted to affected rows only.
        normalized_by_row = {}
        number_counts = {}
        for index, record in enumerate(self.preview_rows):
            try:
                number = normalize_phone_number(record.get("telephone_number"))
            except (TypeError, ValueError):
                number = None
            normalized_by_row[index] = number
            if number:
                number_counts[number] = number_counts.get(number, 0) + 1

        duplicate_numbers = {
            number for number, count in number_counts.items() if count > 1
        }

        rows_to_update = {
            index for index in pending_rows
            if 0 <= index < len(self.preview_rows)
        }
        if affected_numbers:
            rows_to_update.update(
                index for index, number in normalized_by_row.items()
                if number in affected_numbers
            )

        if not rows_to_update:
            return

        self._updating_preview_table = True
        try:
            for index in sorted(rows_to_update):
                self._update_preview_row_in_place(index, duplicate_numbers)
        except Exception as exc:
            self.extraction_status.setText(
                f"Preview recalculation failed: {exc}"
            )
            QMessageBox.warning(
                self,
                "Preview Update Warning",
                "The edited value was captured, but the preview could not "
                f"refresh one or more calculated cells. Details: {exc}"
            )
        finally:
            self._updating_preview_table = False

        # These counts scan Python dictionaries only; no widgets are rebuilt.
        assigned_count = sum(
            1 for record in self.preview_rows
            if record.get("_assignment") is not None
        )
        edited_count = sum(
            1 for record in self.preview_rows
            if self._preview_row_has_changes(record)
        )
        duplicate_number_count = len(duplicate_numbers)

        self.reset_preview_button.setEnabled(edited_count > 0)
        self.preview_count_label.setText(
            f"Displaying {len(self.preview_rows):,} records  |  "
            f"Assigned: {assigned_count:,}  |  Edited: {edited_count:,}  |  "
            f"Duplicate telephone numbers: {duplicate_number_count:,}"
        )
        self.extracted_table.viewport().update()

    def handle_preview_cell_changed(self, row_index, column):
        """Capture a committed edit and schedule an affected-row-only update."""
        if self._updating_preview_table:
            return
        if row_index < 0 or row_index >= len(self.preview_rows):
            return
        if column not in (0, 2, 7):
            return

        record = self.preview_rows[row_index]
        old_normalized_phone = record.get("_normalized_phone")
        item = self.extracted_table.item(row_index, column)
        value = item.text().strip() if item else ""
        affected_numbers = set()
        if old_normalized_phone:
            affected_numbers.add(old_normalized_phone)

        if column == 0:
            record["telephone_number"] = value
            try:
                normalized = normalize_phone_number(value)
                record["telephone_number"] = normalized
                affected_numbers.add(normalized)
            except (TypeError, ValueError):
                # Keep invalid text visible; import validation blocks it.
                pass
        elif column == 2:
            record["amount"] = value
            try:
                amount_pesewas = money_to_pesewas(value)
                if amount_pesewas >= 0:
                    record["amount"] = f"{amount_pesewas / 100:.2f}"
            except (TypeError, ValueError):
                # Keep invalid text visible; import validation blocks it.
                pass
        elif column == 7:
            record["correction_reason"] = value

        self._schedule_preview_refresh(
            row_index=row_index,
            affected_numbers=affected_numbers,
        )

    def reset_preview_edits(self):
        """Restore all preview values to the exact extracted values."""
        self._pending_preview_rows.clear()
        self._pending_preview_numbers.clear()
        self._preview_refresh_pending = False
        for record in self.preview_rows:
            record["telephone_number"] = record.get("original_telephone_number", "")
            record["amount"] = record.get("original_amount")
            record["correction_reason"] = ""
        self.refresh_preview_table()
        self.extraction_status.setText("Preview edits have been reset to the original extracted values.")

    def _collect_corrected_preview_records(self):
        """Validate rows and prepare the importer payload."""
        corrected = []
        for row_index, record in enumerate(self.preview_rows, start=1):
            try:
                phone = normalize_phone_number(record.get("telephone_number"))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Preview row {row_index}: invalid telephone number. {exc}") from exc

            try:
                amount_pesewas = money_to_pesewas(record.get("amount"))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Preview row {row_index}: invalid expenditure. {exc}") from exc
            if amount_pesewas < 0:
                raise ValueError(f"Preview row {row_index}: expenditure cannot be negative.")

            raw_page = record.get("source_page")
            if isinstance(raw_page, bool):
                page = None
            else:
                try:
                    page = int(raw_page)
                except (TypeError, ValueError):
                    page = None
            if page is None or page < 2:
                raise ValueError(
                    f"Preview row {row_index}: source page is missing or invalid. "
                    "This row cannot be safely traced to the source PDF."
                )

            changed = self._preview_row_has_changes(record)
            reason = str(record.get("correction_reason") or "").strip()
            if changed and not reason:
                raise ValueError(
                    f"Preview row {row_index} has been changed. Enter a correction reason in the last column."
                )

            corrected.append({
                "telephone_number": phone,
                "grand_total": f"{amount_pesewas / 100:.2f}",
                "source_page": page,
                "original_telephone_number": record.get("original_telephone_number"),
                "original_grand_total": record.get("original_amount"),
                "correction_reason": reason,
            })
        return corrected

    def handle_extraction_failed(self, error_message):
        self.extraction_result = None
        self.preview_rows = []
        self.extracted_table.setRowCount(0)
        self.reset_preview_button.setEnabled(False)
        self.import_button.setEnabled(False)

        self.extraction_status.setText("PDF extraction failed.")
        self.extraction_summary.setText(error_message)
        self.preview_count_label.setText("Extraction failed.")

        QMessageBox.critical(
            self, "PDF Extraction Error", error_message
        )

    def handle_extraction_thread_finished(self):
        self.extract_button.setEnabled(True)
        self.extraction_worker = None

    def confirm_billing_import(self):
        if self.extraction_result is None or not self.preview_rows:
            QMessageBox.warning(self, "No Extraction Results", "Extract a PDF before importing.")
            return

        period_month = self.period_input.text().strip()
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period_month):
            QMessageBox.warning(self, "Invalid Billing Month", "Enter the billing month in YYYY-MM format.")
            self.period_input.setFocus()
            return
        try:
            get_calendar_period(period_month)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Billing Month", str(exc))
            self.period_input.setFocus()
            return

        period_status = self.extraction_result.get("period_detection", {}).get("status")
        if period_status == "MULTIPLE_MONTHS":
            QMessageBox.warning(
                self, "Multiple Billing Months",
                "This PDF contains multiple billing months. It cannot be imported as one monthly batch."
            )
            return
        if period_status == "SINGLE_MONTH":
            detected_period = self.extraction_result["period_detection"].get("billing_period")
            if period_month != detected_period:
                QMessageBox.warning(
                    self, "Billing Month Mismatch",
                    f"The PDF transactions indicate {detected_period}, but you entered {period_month}.\n\n"
                    "Correct the month before importing."
                )
                return

        try:
            corrected_records = self._collect_corrected_preview_records()
        except ValueError as exc:
            QMessageBox.warning(self, "Preview Needs Correction", str(exc))
            return

        changed_count = sum(1 for row in self.preview_rows if self._preview_row_has_changes(row))
        phone_counts = {}
        for row in corrected_records:
            phone_counts[row["telephone_number"]] = phone_counts.get(row["telephone_number"], 0) + 1
        duplicate_numbers = sum(1 for count in phone_counts.values() if count > 1)

        confirmation = QMessageBox.question(
            self,
            "Confirm Reviewed Billing Import",
            f"Import {len(corrected_records):,} billing records for {period_month}?\n\n"
            f"Preview corrections: {changed_count:,}\n"
            f"Telephone numbers with duplicate rows: {duplicate_numbers:,}\n\n"
            "Every correction will be recorded in the audit history. The invoice-level Grand Total "
            "will remain separate from individual telephone expenditure. Records with unresolved "
            "matching or duplicate issues will be imported with review flags.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmation != QMessageBox.StandardButton.Yes:
            return

        self.import_button.setEnabled(False)
        try:
            result = import_billing_data(
                extraction_result=self.extraction_result,
                pdf_path=self.selected_pdf_path,
                period_month=period_month,
                corrected_records=corrected_records,
            )

            message = (
                f"Import Batch: {result['import_batch_id']}\n"
                f"Billing Period: {result['period_month']}\n"
                f"Records Imported: {result['records_imported']:,}\n"
                f"Preview Corrections Applied: {result.get('corrections_applied', 0):,}\n"
                f"Issues Recorded: {result['issues_recorded']:,}\n"
                f"Records Requiring Review: {result['records_requiring_review']:,}\n"
                f"Status: {result['import_status']}"
            )
            QMessageBox.information(self, "Import Completed", message)
            self.extraction_status.setText(
                f"Import completed: Batch {result['import_batch_id']} — {result['import_status']}"
            )
            self.import_button.setEnabled(False)
            self.reset_preview_button.setEnabled(False)
            self.refresh_dashboard()
            self.load_report_months()
            self.load_import_history()

        except Exception as exc:
            self.import_button.setEnabled(True)
            QMessageBox.critical(self, "Billing Import Error", str(exc))

    # ========================================================
    # DASHBOARD
    # ========================================================

    def create_dashboard(self):
        page = QWidget()
        page.setMinimumHeight(750)

        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(22)

        intro_layout = QHBoxLayout()
        intro_text_layout = QVBoxLayout()
        intro_text_layout.setSpacing(6)

        intro = QLabel("Welcome to your workspace")
        intro.setObjectName("sectionTitle")

        description = QLabel(
            "Monitor telephone expenditure, employee allowances "
            "and monthly billing activity."
        )
        description.setObjectName("mutedText")
        description.setWordWrap(True)

        intro_text_layout.addWidget(intro)
        intro_text_layout.addWidget(description)

        intro_layout.addLayout(intro_text_layout)
        intro_layout.addStretch()

        self.refresh_button = QPushButton("Refresh Dashboard")
        self.refresh_button.setObjectName("actionButton")
        self.refresh_button.clicked.connect(self.refresh_dashboard)

        intro_layout.addWidget(self.refresh_button)
        layout.addLayout(intro_layout)

        cards_layout = QGridLayout()
        cards_layout.setSpacing(15)

        self.employee_card = StatCard(
            "TOTAL EMPLOYEES", "—", "Registered employees"
        )
        self.telephone_card = StatCard(
            "TELEPHONE NUMBERS", "—", "Assigned numbers"
        )
        self.expenditure_card = StatCard(
            "MONTHLY EXPENDITURE", "—",
            "Latest imported billing batch"
        )
        self.review_card = StatCard(
            "PENDING REVIEWS", "—",
            "Records and import issues"
        )

        cards = [
            self.employee_card,
            self.telephone_card,
            self.expenditure_card,
            self.review_card
        ]

        for index, card in enumerate(cards):
            cards_layout.addWidget(card, 0, index)

        layout.addLayout(cards_layout)

        activity_title = QLabel("Recent Billing Activity")
        activity_title.setObjectName("sectionTitle")
        layout.addWidget(activity_title)

        self.activity_table = QTableWidget(0, 5)
        self.activity_table.setHorizontalHeaderLabels([
            "Billing Period",
            "Import Batches",
            "Source Files",
            "Records Imported",
            "Import Status",
        ])
        self.activity_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        self.activity_table.verticalHeader().setVisible(False)
        self.activity_table.setAlternatingRowColors(True)
        self.activity_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.activity_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self.activity_table.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection
        )
        self.activity_table.setMinimumHeight(300)
        self.activity_table.itemSelectionChanged.connect(
            self.on_billing_period_selected
        )

        selection_hint = QLabel(
            "Select a billing period to load its expenditure and review figures."
        )
        selection_hint.setObjectName("mutedText")
        layout.addWidget(selection_hint)
        layout.addWidget(self.activity_table, 1)

        self.dashboard_message = QLabel(
            "Dashboard data is connected to the SQLite database."
        )
        self.dashboard_message.setObjectName("mutedText")
        layout.addWidget(self.dashboard_message)

        return page

    def refresh_dashboard(self):
        self.refresh_button.setEnabled(False)
        self.dashboard_message.setText("Loading dashboard data...")
        connection = None

        try:
            connection = get_connection()
            cursor = connection.cursor()

            cursor.execute("SELECT COUNT(*) FROM employees")
            employee_count = cursor.fetchone()[0]

            cursor.execute("""
                SELECT COUNT(*)
                FROM v_telephone_number_inventory
                WHERE operational_status = 'ASSIGNED'
            """)
            telephone_count = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM telephone_numbers")
            inventory_count = cursor.fetchone()[0]

            self.load_recent_activity(cursor)

            selected_period_id = self.selected_billing_period_id
            if selected_period_id is None:
                selected_period_id = self._latest_billing_period_id(cursor)
                if selected_period_id is not None:
                    self._select_billing_period_row(selected_period_id)

            expenditure = 0
            review_count = 0
            record_count = 0
            selected_period_month = None

            if selected_period_id is not None:
                cursor.execute("""
                    SELECT period_month
                    FROM billing_periods
                    WHERE period_id = ?
                """, (selected_period_id,))
                period_row = cursor.fetchone()
                selected_period_month = period_row["period_month"] if period_row else None

                cursor.execute("""
                    SELECT
                        COUNT(br.billing_record_id) AS record_count,
                        COALESCE(SUM(br.grand_total_pesewas), 0) AS expenditure,
                        SUM(CASE WHEN br.record_status != 'VALID' THEN 1 ELSE 0 END) AS review_records
                    FROM import_batches ib
                    LEFT JOIN billing_records br
                        ON br.import_batch_id = ib.import_batch_id
                    WHERE ib.period_id = ?
                """, (selected_period_id,))
                totals = cursor.fetchone()
                record_count = totals["record_count"] or 0
                expenditure = totals["expenditure"] or 0
                review_count = totals["review_records"] or 0

                cursor.execute("""
                    SELECT COUNT(*)
                    FROM import_issues ii
                    JOIN import_batches ib
                        ON ib.import_batch_id = ii.import_batch_id
                    WHERE ib.period_id = ?
                """, (selected_period_id,))
                review_count += cursor.fetchone()[0]

            self.employee_card.update_value(
                f"{employee_count:,}", "Registered employees (current)"
            )
            self.telephone_card.update_value(
                f"{telephone_count:,}",
                f"Currently assigned of {inventory_count:,} registered numbers"
            )

            if selected_period_id is not None:
                self.expenditure_card.update_value(
                    f"GHS {expenditure / 100:,.2f}",
                    f"Selected period: {selected_period_month}"
                )
                self.review_card.update_value(
                    f"{review_count:,}",
                    f"{record_count:,} billing records in {selected_period_month}"
                )
                self.dashboard_message.setText(
                    f"Analysis period: {selected_period_month} — "
                    f"{record_count:,} records across all imports for this period."
                )
            else:
                self.expenditure_card.update_value(
                    "GHS 0.00", "No billing periods available"
                )
                self.review_card.update_value("0", "No billing periods available")
                self.dashboard_message.setText(
                    "No billing periods found. Import a telephone bill to begin analysis."
                )

        except Exception as exc:
            self.dashboard_message.setText("Could not load dashboard data.")
            QMessageBox.critical(
                self, "Dashboard Error",
                f"An error occurred while loading dashboard data:\n\n{exc}"
            )
        finally:
            if connection:
                connection.close()
            self.refresh_button.setEnabled(True)

    def _latest_billing_period_id(self, cursor):
        cursor.execute("""
            SELECT period_id
            FROM import_batches
            ORDER BY imported_at DESC, import_batch_id DESC
            LIMIT 1
        """)
        row = cursor.fetchone()
        return row["period_id"] if row else None

    def _select_billing_period_row(self, period_id):
        for row in range(self.activity_table.rowCount()):
            item = self.activity_table.item(row, 0)
            if item and item.data(Qt.ItemDataRole.UserRole) == period_id:
                self.activity_table.selectRow(row)
                return

    def on_billing_period_selected(self):
        row = self.activity_table.currentRow()
        if row < 0:
            return
        item = self.activity_table.item(row, 0)
        if item is None:
            return
        period_id = item.data(Qt.ItemDataRole.UserRole)
        if period_id is None or period_id == self.selected_billing_period_id:
            return
        self.selected_billing_period_id = period_id
        self.refresh_dashboard()

    def load_recent_activity(self, cursor):
        previous_period_id = self.selected_billing_period_id
        cursor.execute("""
            SELECT
                bp.period_id,
                bp.period_month,
                COUNT(DISTINCT ib.import_batch_id) AS batch_count,
                GROUP_CONCAT(DISTINCT ib.source_file) AS source_files,
                COUNT(br.billing_record_id) AS records_imported,
                GROUP_CONCAT(DISTINCT ib.import_status) AS import_statuses,
                MAX(ib.imported_at) AS latest_imported_at
            FROM billing_periods bp
            JOIN import_batches ib
                ON ib.period_id = bp.period_id
            LEFT JOIN billing_records br
                ON br.import_batch_id = ib.import_batch_id
            GROUP BY bp.period_id, bp.period_month
            ORDER BY MAX(ib.imported_at) DESC, bp.period_month DESC
            LIMIT 12
        """)
        periods = cursor.fetchall()

        self.activity_table.blockSignals(True)
        self.activity_table.setRowCount(0)
        available_period_ids = set()

        for period in periods:
            row = self.activity_table.rowCount()
            self.activity_table.insertRow(row)
            period_id = period["period_id"]
            available_period_ids.add(period_id)

            period_item = QTableWidgetItem(str(period["period_month"]))
            period_item.setData(Qt.ItemDataRole.UserRole, period_id)
            values = [
                period_item,
                QTableWidgetItem(str(period["batch_count"] or 0)),
                QTableWidgetItem(str(period["source_files"] or "")),
                QTableWidgetItem(str(period["records_imported"] or 0)),
                QTableWidgetItem(str(period["import_statuses"] or "")),
            ]
            for column, item in enumerate(values):
                self.activity_table.setItem(row, column, item)

        if previous_period_id in available_period_ids:
            self._select_billing_period_row(previous_period_id)
        elif periods:
            self.selected_billing_period_id = periods[0]["period_id"]
            self._select_billing_period_row(self.selected_billing_period_id)
        else:
            self.selected_billing_period_id = None

        self.activity_table.blockSignals(False)

    def _run_refresh(self, button, loader):
        """Run a page refresh with consistent button-state handling."""
        button.setEnabled(False)
        try:
            loader()
        finally:
            button.setEnabled(True)


    # ========================================================
    # EMPLOYEES
    # ========================================================

    def create_employees_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        header = QHBoxLayout()
        heading = QLabel("Employee Directory")
        heading.setObjectName("sectionTitle")
        header.addWidget(heading)
        header.addStretch()

        self.refresh_employees_button = QPushButton("Refresh")
        self.refresh_employees_button.clicked.connect(
            lambda checked=False: self._run_refresh(
                self.refresh_employees_button, self.load_employees
            )
        )
        self.add_employee_button = QPushButton("+ Add Employee")
        self.add_employee_button.setObjectName("actionButton")
        self.add_employee_button.clicked.connect(self.register_employee)
        self.import_roster_button = QPushButton("Import Excel Roster")
        self.import_roster_button.clicked.connect(self.import_employee_roster)
        self.roster_history_button = QPushButton("Roster Import History")
        self.roster_history_button.clicked.connect(self.view_employee_roster_history)
        self.edit_employee_button = QPushButton("Edit Selected")
        self.edit_employee_button.clicked.connect(self.edit_selected_employee)
        self.delete_employee_button = QPushButton("Delete Selected")
        self.delete_employee_button.setToolTip(
            "Permanently erase an inactive employee and their telephone assignment history."
        )
        self.delete_employee_button.clicked.connect(self.delete_selected_employee)
        header.addWidget(self.refresh_employees_button)
        header.addWidget(self.edit_employee_button)
        header.addWidget(self.delete_employee_button)
        header.addWidget(self.import_roster_button)
        header.addWidget(self.roster_history_button)
        header.addWidget(self.add_employee_button)
        layout.addLayout(header)

        self.employee_search = QLineEdit()
        self.employee_search.setPlaceholderText(
            "Search employee, department, nationality or assigned number..."
        )
        self.employee_search.textChanged.connect(self.filter_employees)
        layout.addWidget(self.employee_search)

        self.employee_table = QTableWidget(0, 6)
        self.employee_table.setHorizontalHeaderLabels([
            "Employee ID", "Full Name", "Department", "Nationality",
            "Employment Status", "Current Telephone Numbers"
        ])
        self.employee_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.employee_table.verticalHeader().setVisible(False)
        self.employee_table.setAlternatingRowColors(True)
        self.employee_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.employee_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.employee_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.employee_table.setMinimumHeight(280)
        self.employee_table.setMinimumWidth(0)
        self.employee_table.cellDoubleClicked.connect(
            lambda row, column: self.edit_employee_by_row(row)
        )

        # Keep employee details beside the directory instead of below it.
        # The previous vertical layout pushed the details panel below the
        # visible application area on common desktop resolutions.
        employee_splitter = ResponsiveEmployeeSplitter()
        employee_splitter.setMinimumWidth(0)
        employee_splitter.addWidget(self.employee_table)

        details_panel = QWidget()
        details_layout = QVBoxLayout(details_panel)
        details_layout.setContentsMargins(10, 0, 0, 0)
        details_layout.setSpacing(8)
        details_heading = QLabel("Selected Employee Details")
        details_heading.setObjectName("sectionTitle")
        details_layout.addWidget(details_heading)

        self.employee_details_view = QTextBrowser()
        self.employee_details_view.setObjectName("employeeDetailsView")
        self.employee_details_view.setOpenExternalLinks(False)
        self.employee_details_view.setPlaceholderText(
            "Select an employee to view their profile and telephone assignment history."
        )
        self.employee_details_view.setMinimumHeight(260)
        self.employee_details_view.setMinimumWidth(0)
        self.employee_details_view.setFrameShape(QFrame.Shape.NoFrame)
        self.employee_details_view.setStyleSheet("""
            QTextBrowser#employeeDetailsView {
                background: #F8FAFC;
                color: #172033;
                border: 1px solid #DCE3EC;
                border-radius: 12px;
                padding: 10px;
                selection-background-color: #DCEAFE;
                selection-color: #172033;
            }
        """)
        details_layout.addWidget(self.employee_details_view, 1)
        employee_splitter.addWidget(details_panel)
        employee_splitter.setStretchFactor(0, 3)
        employee_splitter.setStretchFactor(1, 2)
        employee_splitter.setSizes([690, 460])
        layout.addWidget(employee_splitter, 1)

        self.employee_table.itemSelectionChanged.connect(self.show_selected_employee_details)

        self.employee_count_label = QLabel("Employees: 0")
        self.employee_count_label.setObjectName("mutedText")
        layout.addWidget(self.employee_count_label)
        self.load_employees()
        return page

    def load_employees(self):
        connection = None
        try:
            connection = get_connection()
            employees = connection.execute("""
                SELECT
                    e.employee_id,
                    e.full_name,
                    d.department_name,
                    e.nationality,
                    e.is_active,
                    COALESCE(GROUP_CONCAT(current_ta.telephone_number, ', '), '') AS current_numbers
                FROM employees e
                LEFT JOIN departments d ON d.department_id = e.department_id
                LEFT JOIN telephone_assignments current_ta
                    ON current_ta.employee_id = e.employee_id
                   AND current_ta.assigned_to IS NULL
                GROUP BY e.employee_id, e.full_name, d.department_name,
                         e.nationality, e.is_active
                ORDER BY e.is_active DESC, d.sort_order, d.department_name, e.full_name
            """).fetchall()

            self.employee_table.setRowCount(0)
            for employee in employees:
                row = self.employee_table.rowCount()
                self.employee_table.insertRow(row)
                values = [
                    employee["employee_id"],
                    employee["full_name"],
                    employee["department_name"] or "Unassigned",
                    employee["nationality"],
                    "Active" if employee["is_active"] else "Inactive",
                    employee["current_numbers"] or "—",
                ]
                for column, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, employee["employee_id"])
                    self.employee_table.setItem(row, column, item)
            self.filter_employees(self.employee_search.text())
            if self.employee_table.rowCount():
                self.employee_table.selectRow(0)
            else:
                self.employee_details_view.clear()
        except Exception as exc:
            QMessageBox.critical(self, "Employee Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

    def filter_employees(self, search_text=""):
        search_text = search_text.strip().casefold()
        visible_count = 0
        for row in range(self.employee_table.rowCount()):
            matches = any(
                search_text in (self.employee_table.item(row, column).text().casefold()
                                if self.employee_table.item(row, column) else "")
                for column in range(1, self.employee_table.columnCount())
            ) if search_text else True
            self.employee_table.setRowHidden(row, not matches)
            if matches:
                visible_count += 1
        self.employee_count_label.setText(
            f"Showing {visible_count:,} of {self.employee_table.rowCount():,} employees"
        )

    def _selected_employee_id(self, row=None):
        if row is None:
            row = self.employee_table.currentRow()
        if row is None or row < 0:
            return None
        item = self.employee_table.item(row, 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None
    def show_selected_employee_details(self):
        """Render the selected employee profile in a clear, structured pane."""
        employee_id = self._selected_employee_id()
        if employee_id is None:
            self.employee_details_view.clear()
            return

        connection = None

        def esc(value):
            return html.escape(str(value if value not in (None, "") else "—"))

        def format_limit(limit_type, amount):
            limit_type = (limit_type or "REVIEW_REQUIRED").upper()
            if limit_type == "UNLIMITED":
                return "Unlimited"
            if limit_type == "FIXED" and amount is not None:
                return f"GHS {amount / 100:,.2f}"
            return "Requires review"

        try:
            connection = get_connection()
            employee = connection.execute("""
                SELECT e.employee_id, e.full_name, e.nationality, e.is_active,
                       e.created_at, d.department_name
                FROM employees e
                LEFT JOIN departments d ON d.department_id = e.department_id
                WHERE e.employee_id = ?
            """, (employee_id,)).fetchone()

            if not employee:
                self.employee_details_view.setHtml(
                    '<div style="color:#64748B;padding:18px;">Employee record not found.</div>'
                )
                return

            assignments = connection.execute("""
                SELECT ta.assignment_id, ta.telephone_number, ta.assigned_from,
                       ta.assigned_to, ta.assignment_date_basis, ta.created_at,
                       ta.limit_type, ta.monthly_limit_pesewas,
                       tn.service_status, tn.notes
                FROM telephone_assignments ta
                LEFT JOIN telephone_numbers tn
                    ON tn.telephone_number = ta.telephone_number
                WHERE ta.employee_id = ?
                ORDER BY CASE WHEN ta.assigned_to IS NULL THEN 0 ELSE 1 END,
                         COALESCE(ta.assigned_from, ta.created_at) DESC,
                         ta.assignment_id DESC
            """, (employee_id,)).fetchall()

            active = bool(employee["is_active"])
            status_color = "#15803D" if active else "#64748B"
            status_bg = "#DCFCE7" if active else "#E2E8F0"
            nationality = (employee["nationality"] or "Not recorded").title()
            department = employee["department_name"] or "Unassigned"
            created = employee["created_at"] or "Not recorded"

            parts = [f"""
                <div style="font-family:Arial,sans-serif;color:#172033;">
                  <div style="padding:8px 4px 16px 4px;">
                    <div style="font-size:11px;font-weight:700;letter-spacing:1.2px;color:#64748B;">EMPLOYEE PROFILE</div>
                    <div style="font-size:22px;font-weight:700;margin-top:6px;">{esc(employee['full_name'])}</div>
                    <div style="margin-top:9px;">
                      <span style="background:{status_bg};color:{status_color};padding:5px 10px;border-radius:12px;font-size:11px;font-weight:700;">{'ACTIVE' if active else 'INACTIVE'}</span>
                      <span style="color:#64748B;font-size:12px;margin-left:8px;">ID #{esc(employee['employee_id'])}</span>
                    </div>
                  </div>
                  <table width="100%" cellspacing="0" cellpadding="7" style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:9px;font-size:12px;">
                    <tr><td style="color:#64748B;width:38%;">Department</td><td><b>{esc(department)}</b></td></tr>
                    <tr><td style="color:#64748B;">Nationality</td><td><b>{esc(nationality)}</b></td></tr>
                    <tr><td style="color:#64748B;">Record created</td><td>{esc(created)}</td></tr>
                  </table>
                  <div style="font-size:11px;font-weight:700;letter-spacing:1.1px;color:#64748B;margin:22px 2px 9px 2px;">ASSIGNED TELEPHONE NUMBERS <span style="font-weight:400;letter-spacing:0;">({len(assignments)})</span></div>
            """]

            if assignments:
                number_rows = []
                for assigned_number in assignments:
                    number_is_current = assigned_number["assigned_to"] is None
                    number_label = "CURRENT" if number_is_current else "PREVIOUS"
                    number_color = "#166534" if number_is_current else "#64748B"
                    number_bg = "#DCFCE7" if number_is_current else "#F1F5F9"
                    number_rows.append(
                        "<tr><td style='padding:4px 5px;'>"
                        f"<span style='background:{number_bg};color:{number_color};"
                        f"border:1px solid #E2E8F0;border-radius:8px;padding:7px 10px;"
                        f"font-size:12px;font-weight:700;'>{esc(assigned_number['telephone_number'])} "
                        f"<span style='font-size:9px;font-weight:600;margin-left:5px;'>{number_label}</span></span>"
                        "</td></tr>"
                    )
                parts.append(
                    "<div style='background:#FFFFFF;border:1px solid #E2E8F0;border-radius:10px;"
                    "padding:7px;margin-bottom:12px;'>"
                    "<table cellspacing='0' cellpadding='0' style='border-collapse:separate;'>"
                    + "".join(number_rows)
                    + "</table></div>"
                )

            if not assignments:
                parts.append("<div style='background:#FFFFFF;border:1px dashed #CBD5E1;border-radius:9px;padding:16px;color:#64748B;font-size:12px;'>No telephone numbers have been assigned to this employee.</div>")

            for assignment in assignments:
                is_current = assignment["assigned_to"] is None
                original_type = assignment["limit_type"] or "REVIEW_REQUIRED"
                original_amount = assignment["monthly_limit_pesewas"]
                original_limit_text = format_limit(original_type, original_amount)
                if is_current:
                    limit_period = date.today().strftime("%Y-%m")
                else:
                    ended_on = str(assignment["assigned_to"] or "")
                    limit_period = ended_on[:7] if len(ended_on) >= 7 else date.today().strftime("%Y-%m")
                current_type, current_amount, _ = get_effective_assignment_limit(
                    connection, assignment["assignment_id"], limit_period,
                    original_type, original_amount,
                )
                current_limit_text = format_limit(current_type, current_amount)
                badge_color = "#15803D" if is_current else "#64748B"
                badge_bg = "#DCFCE7" if is_current else "#E2E8F0"
                note_html = (
                    f"<div style='color:#64748B;font-size:11px;margin-top:7px;'>Note: {esc(assignment['notes'])}</div>"
                    if assignment["notes"] else ""
                )
                parts.append(f"""
                  <div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:10px;margin-bottom:10px;padding:12px;">
                    <div style="margin-bottom:10px;">
                      <span style="font-size:15px;font-weight:700;color:#172033;">{esc(assignment['telephone_number'])}</span>
                      <span style="float:right;background:{badge_bg};color:{badge_color};padding:4px 8px;border-radius:10px;font-size:10px;font-weight:700;">{'CURRENT' if is_current else 'PREVIOUS'}</span>
                    </div>
                    <table width="100%" cellspacing="0" cellpadding="4" style="font-size:11px;">
                      <tr><td style="color:#64748B;width:42%;">Service status</td><td><b>{esc((assignment['service_status'] or 'Not in inventory').replace('_',' ').title())}</b></td></tr>
                      <tr><td style="color:#64748B;">Assigned from</td><td>{esc(assignment['assigned_from'] or 'Not recorded')}</td></tr>
                      <tr><td style="color:#64748B;">Assigned to</td><td>{esc(assignment['assigned_to'] or 'Currently assigned')}</td></tr>
                      <tr><td style="color:#64748B;">Date basis</td><td>{esc((assignment['assignment_date_basis'] or 'Not recorded').title())}</td></tr>
                    </table>
                    <div style="border-top:1px solid #EEF2F7;margin-top:9px;padding-top:9px;">
                      <table width="100%" cellspacing="0" cellpadding="4" style="font-size:11px;">
                        <tr><td style="color:#64748B;width:42%;">Original limit</td><td style="font-weight:600;">{esc(original_limit_text)}</td></tr>
                        <tr><td style="color:#64748B;">Current limit</td><td style="font-size:13px;font-weight:700;color:#1D4ED8;">{esc(current_limit_text)}</td></tr>
                      </table>
                    </div>
                    <div style="color:#94A3B8;font-size:10px;margin-top:8px;">Assignment record created: {esc(assignment['created_at'] or 'Not recorded')}</div>
                    {note_html}
                  </div>
                """)

            parts.append("</div>")
            self.employee_details_view.setHtml("".join(parts))

        except Exception as exc:
            self.employee_details_view.setHtml(
                f'<div style="color:#B91C1C;padding:12px;">Unable to load employee details: {esc(exc)}</div>'
            )
        finally:
            if connection:
                connection.close()

    def edit_employee_by_row(self, row):
        employee_id = self._selected_employee_id(row)
        if employee_id is not None:
            self.edit_employee(employee_id)

    def edit_selected_employee(self):
        employee_id = self._selected_employee_id()
        if employee_id is None:
            QMessageBox.information(self, "Select Employee", "Select an employee to edit.")
            return
        self.edit_employee(employee_id)

    def edit_employee(self, employee_id):
        dialog = EmployeeDialog(self, employee_id=employee_id)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        data = dialog.employee_data
        connection = None
        try:
            connection = get_connection()
            existing = connection.execute("""
                SELECT employee_id FROM employees
                WHERE LOWER(TRIM(full_name)) = LOWER(TRIM(?))
                  AND department_id = ?
                  AND employee_id <> ?
            """, (data["full_name"], data["department_id"], employee_id)).fetchone()
            if existing:
                QMessageBox.warning(
                    self, "Duplicate Employee",
                    "Another employee with this name already exists in the selected department."
                )
                return

            old = connection.execute("""
                SELECT full_name, department_id, nationality, is_active
                FROM employees WHERE employee_id = ?
            """, (employee_id,)).fetchone()
            if old is None:
                raise ValueError("The selected employee no longer exists.")

            old_values = dict(old)
            if not data["is_active"] and old["is_active"]:
                current_assignment_count = connection.execute("""
                    SELECT COUNT(*)
                    FROM telephone_assignments
                    WHERE employee_id = ? AND assigned_to IS NULL
                """, (employee_id,)).fetchone()[0]
                if current_assignment_count:
                    raise ValueError(
                        f"This employee has {current_assignment_count} current telephone assignment(s). "
                        "End those assignments before marking the employee inactive."
                    )

            connection.execute("""
                UPDATE employees
                SET full_name = ?, department_id = ?, nationality = ?, is_active = ?
                WHERE employee_id = ?
            """, (
                data["full_name"], data["department_id"], data["nationality"],
                data["is_active"], employee_id
            ))
            insert_audit_event(
                connection, "EMPLOYEE", employee_id, "UPDATED",
                old_values=old_values,
                new_values={
                    "full_name": data["full_name"],
                    "department_id": data["department_id"],
                    "nationality": data["nationality"],
                    "is_active": data["is_active"],
                },
                reason="Employee details edited in the application."
            )
            connection.commit()
            self.load_employees()
            self.refresh_dashboard()
            self.load_telephone_assignments()
            self.load_telephone_inventory()
            QMessageBox.information(self, "Employee Updated", "Employee details updated successfully.")
        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(self, "Employee Update Error", str(exc))
        finally:
            if connection:
                connection.close()

    def delete_selected_employee(self):
        """Permanently erase an inactive employee and employee-linked history."""
        employee_id = self._selected_employee_id()
        if employee_id is None:
            QMessageBox.information(
                self, "Select Employee", "Select an employee before deleting."
            )
            return

        connection = None
        try:
            connection = get_connection()
            employee = connection.execute("""
                SELECT employee_id, full_name, department_id, nationality, is_active
                FROM employees
                WHERE employee_id = ?
            """, (employee_id,)).fetchone()
            if employee is None:
                raise ValueError("The selected employee no longer exists.")

            if int(employee["is_active"]):
                QMessageBox.warning(
                    self,
                    "Employee Is Active",
                    "Only inactive employees can be permanently deleted. "
                    "Edit the employee and mark them inactive first."
                )
                return

            assignment_summary = connection.execute("""
                SELECT
                    COUNT(*) AS total_assignments,
                    SUM(CASE WHEN assigned_to IS NULL THEN 1 ELSE 0 END) AS current_assignments
                FROM telephone_assignments
                WHERE employee_id = ?
            """, (employee_id,)).fetchone()
            total_assignments = int(assignment_summary["total_assignments"] or 0)
            current_assignments = int(assignment_summary["current_assignments"] or 0)

            if current_assignments:
                QMessageBox.warning(
                    self,
                    "Current Telephone Assignment",
                    f"{employee['full_name']} still has {current_assignments} current "
                    "telephone assignment(s). End or transfer those assignments before "
                    "permanently deleting this employee."
                )
                return

            connection.close()
            connection = None

            confirmation = QMessageBox.question(
                self,
                "Permanently Erase Inactive Employee",
                f"Permanently erase '{employee['full_name']}'?\n\n"
                f"This will also delete {total_assignments} historical telephone "
                "assignment record(s), their allowance-limit history, and audit "
                "entries that identify this employee or those assignments.\n\n"
                "Billing records for the telephone numbers will remain, but they "
                "will no longer be attributable to this employee through assignment "
                "history. This action cannot be undone.\n\n"
                "Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if confirmation != QMessageBox.StandardButton.Yes:
                return

            connection = get_connection()
            connection.execute("BEGIN IMMEDIATE")

            # Revalidate status and assignments inside the write transaction.
            current = connection.execute("""
                SELECT employee_id, full_name, is_active
                FROM employees
                WHERE employee_id = ?
            """, (employee_id,)).fetchone()
            if current is None:
                raise ValueError("The employee was already removed by another operation.")
            if int(current["is_active"]):
                raise ValueError("The employee is now active. No records were deleted.")

            assignment_rows = connection.execute("""
                SELECT assignment_id
                FROM telephone_assignments
                WHERE employee_id = ?
            """, (employee_id,)).fetchall()
            assignment_ids = [int(row["assignment_id"]) for row in assignment_rows]
            if assignment_ids:
                placeholders = ",".join("?" for _ in assignment_ids)
                current_count = connection.execute(
                    f"SELECT COUNT(*) FROM telephone_assignments "
                    f"WHERE employee_id = ? AND assigned_to IS NULL",
                    (employee_id,),
                ).fetchone()[0]
                if current_count:
                    raise ValueError(
                        "A current telephone assignment exists. End or transfer it "
                        "before deleting the employee."
                    )
                limit_count = connection.execute(
                    f"SELECT COUNT(*) FROM telephone_assignment_limits "
                    f"WHERE assignment_id IN ({placeholders})",
                    assignment_ids,
                ).fetchone()[0]
                connection.execute(
                    f"DELETE FROM telephone_assignment_limits "
                    f"WHERE assignment_id IN ({placeholders})",
                    assignment_ids,
                )
                # Remove assignment audit snapshots because they may contain the
                # employee's name and other identifying details.
                connection.execute(
                    f"DELETE FROM audit_log WHERE entity_type = 'TELEPHONE_ASSIGNMENT' "
                    f"AND entity_id IN ({placeholders})",
                    [str(value) for value in assignment_ids],
                )
            else:
                limit_count = 0

            # Remove employee audit snapshots before recording a minimal purge event.
            connection.execute(
                "DELETE FROM audit_log WHERE entity_type = 'EMPLOYEE' AND entity_id = ?",
                (str(employee_id),),
            )
            connection.execute(
                "DELETE FROM telephone_assignments WHERE employee_id = ?",
                (employee_id,),
            )
            connection.execute(
                "DELETE FROM employees WHERE employee_id = ?",
                (employee_id,),
            )

            # Keep a minimal non-identifying operational record of the purge.
            insert_audit_event(
                connection,
                "EMPLOYEE_PURGE",
                employee_id,
                "PERMANENTLY_DELETED",
                new_values={
                    "deleted_assignment_records": len(assignment_ids),
                    "deleted_assignment_limit_records": int(limit_count),
                },
                reason="Inactive employee and employee-linked assignment history permanently erased.",
            )
            connection.commit()

            self.load_employees()
            self.load_telephone_assignments()
            self.load_telephone_inventory()
            self.refresh_dashboard()
            QMessageBox.information(
                self,
                "Employee Permanently Deleted",
                f"{current['full_name']} and {len(assignment_ids)} historical "
                "assignment record(s) were permanently deleted. Billing records "
                "for the telephone numbers were retained."
            )

        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(self, "Employee Deletion Error", str(exc))
        finally:
            if connection:
                connection.close()

    def register_employee(self):
        dialog = EmployeeDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        data = dialog.employee_data
        connection = None
        try:
            connection = get_connection()
            existing = connection.execute("""
                SELECT employee_id FROM employees
                WHERE LOWER(TRIM(full_name)) = LOWER(TRIM(?))
                  AND department_id = ?
            """, (data["full_name"], data["department_id"])).fetchone()
            if existing:
                QMessageBox.warning(
                    self, "Duplicate Employee",
                    "An employee with this name already exists in the selected department."
                )
                return

            cursor = connection.execute("""
                INSERT INTO employees (full_name, department_id, nationality, is_active)
                VALUES (?, ?, ?, 1)
            """, (data["full_name"], data["department_id"], data["nationality"]))
            employee_id = int(cursor.lastrowid)
            insert_audit_event(
                connection, "EMPLOYEE", employee_id, "CREATED",
                new_values={
                    "full_name": data["full_name"],
                    "department_id": data["department_id"],
                    "nationality": data["nationality"],
                    "is_active": 1,
                },
                reason="Employee registered in the application."
            )

            assigned_phone = data.get("telephone_number")
            if assigned_phone:
                self.create_assignment_record(
                    connection=connection,
                    telephone_number=assigned_phone,
                    employee_id=employee_id,
                    monthly_limit_pesewas=data["monthly_limit_pesewas"],
                    limit_type=data["limit_type"],
                )
            connection.commit()
            self.employee_search.clear()
            self.load_employees()
            self.refresh_dashboard()
            self.load_telephone_assignments()
            self.load_telephone_inventory()
            QMessageBox.information(
                self, "Employee Registered",
                "Employee registered successfully."
                + (" The selected telephone number was also assigned." if assigned_phone else "")
            )
        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(self, "Registration Error", str(exc))
        finally:
            if connection:
                connection.close()

    def view_employee_roster_history(self):
        """Show completed and failed Excel employee roster imports."""
        connection = None
        try:
            connection = get_connection()
            table_exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='employee_roster_imports'"
            ).fetchone()
            if not table_exists:
                QMessageBox.information(
                    self, "No Roster Import History",
                    "No roster imports have been recorded yet. The roster migration may not have been applied."
                )
                return
            records = connection.execute("""
                SELECT roster_import_id, source_filename, imported_by, imported_at,
                       status, employee_rows, employees_created, existing_employees,
                       assignment_rows, assignments_created, limit_changes, review_count
                FROM employee_roster_imports
                ORDER BY roster_import_id DESC
                LIMIT 500
            """).fetchall()
        except Exception as exc:
            QMessageBox.critical(self, "Roster History Error", str(exc))
            return
        finally:
            if connection:
                connection.close()

        dialog = QDialog(self)
        dialog.setWindowTitle("Employee Roster Import History")
        dialog.resize(1100, 520)
        layout = QVBoxLayout(dialog)
        heading = QLabel("Employee Roster Import History")
        heading.setObjectName("sectionTitle")
        layout.addWidget(heading)
        table = QTableWidget(0, 11)
        table.setHorizontalHeaderLabels([
            "Batch ID", "Source File", "Imported At", "Status",
            "Employee Rows", "Created", "Existing", "Assignment Rows",
            "Assignments Created", "Limit Changes", "Review Items"
        ])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(True)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        for record in records:
            row = table.rowCount()
            table.insertRow(row)
            values = [
                record["roster_import_id"], record["source_filename"], record["imported_at"],
                record["status"], record["employee_rows"], record["employees_created"],
                record["existing_employees"], record["assignment_rows"],
                record["assignments_created"], record["limit_changes"], record["review_count"],
            ]
            for column, value in enumerate(values):
                table.setItem(row, column, QTableWidgetItem(str(value if value is not None else "")))
        if not records:
            table.setRowCount(1)
            table.setItem(0, 0, QTableWidgetItem("No roster imports have been recorded."))
            table.setSpan(0, 0, 1, 11)
        layout.addWidget(table)
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)
        dialog.exec()

    def import_employee_roster(self):
        """Open the reviewed Excel roster import workflow."""
        dialog = EmployeeRosterImportDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        summary = getattr(dialog, "import_summary", None) or {}
        self.load_employees()
        self.refresh_dashboard()
        self.load_telephone_assignments()
        self.load_telephone_inventory()
        QMessageBox.information(
            self,
            "Roster Import Refreshed",
            f"Employee records created: {summary.get('employees_created', 0):,}\n"
            f"Existing employees reused: {summary.get('existing_employees', 0):,}\n"
            f"Telephone assignments created: {summary.get('assignments_created', 0):,}\n"
            f"Allowance limit changes: {summary.get('limit_changes', 0):,}",
        )

    # ========================================================
    # TELEPHONE NUMBER INVENTORY
    # ========================================================

    def create_telephone_inventory_page(self):
        page = QWidget()
        page.setMinimumHeight(850)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        header = QHBoxLayout()
        heading = QLabel("Telephone Number Inventory")
        heading.setObjectName("sectionTitle")
        header.addWidget(heading)
        header.addStretch()
        self.refresh_inventory_button = QPushButton("Refresh")
        self.refresh_inventory_button.clicked.connect(
            lambda checked=False: self._run_refresh(
                self.refresh_inventory_button, self.load_telephone_inventory
            )
        )
        self.add_number_button = QPushButton("+ Register Number")
        self.add_number_button.setObjectName("actionButton")
        self.add_number_button.clicked.connect(self.register_telephone_number)
        self.update_number_button = QPushButton("Change Service Status / Notes")
        self.update_number_button.clicked.connect(self.update_selected_number)
        self.assign_inventory_button = QPushButton("Assign Selected")
        self.assign_inventory_button.clicked.connect(self.assign_selected_number)
        self.end_inventory_assignment_button = QPushButton("End Assignment")
        self.end_inventory_assignment_button.clicked.connect(self.end_selected_inventory_assignment)
        self.history_inventory_button = QPushButton("View History")
        self.history_inventory_button.clicked.connect(self.view_selected_number_history)
        header.addWidget(self.refresh_inventory_button)
        header.addWidget(self.add_number_button)
        layout.addLayout(header)

        # Keep inventory actions above the table so they remain visible without scrolling.
        actions = QHBoxLayout()
        actions.addWidget(self.update_number_button)
        actions.addWidget(self.assign_inventory_button)
        actions.addWidget(self.end_inventory_assignment_button)
        actions.addWidget(self.history_inventory_button)
        self.delete_number_button = QPushButton("Delete Selected Number")
        self.delete_number_button.setToolTip(
            "Permanently delete only numbers with no assignment or billing history."
        )
        self.delete_number_button.clicked.connect(self.delete_selected_number)
        actions.addWidget(self.delete_number_button)
        actions.addStretch()
        layout.addLayout(actions)

        controls = QHBoxLayout()
        self.number_search = QLineEdit()
        self.number_search.setPlaceholderText("Search number, employee, department or notes...")
        self.number_search.textChanged.connect(self.filter_telephone_inventory)
        self.number_status_filter = MenuSelect()
        self.number_status_filter.addItem("All statuses", "ALL")
        for label, value in [
            ("Available", "AVAILABLE"), ("Assigned", "ASSIGNED"),
            ("Inactive", "INACTIVE"), ("Suspended", "SUSPENDED"),
            ("Retired", "RETIRED"), ("Unknown", "UNKNOWN")
        ]:
            self.number_status_filter.addItem(label, value)
        self.number_status_filter.currentIndexChanged.connect(self.filter_telephone_inventory)
        controls.addWidget(self.number_search, 1)
        controls.addWidget(self.number_status_filter)
        layout.addLayout(controls)

        self.number_table = QTableWidget(0, 7)
        self.number_table.setHorizontalHeaderLabels([
            "Telephone Number", "Operational Status", "Service Status",
            "Assigned Employee", "Department", "Assigned From", "Notes"
        ])
        self.number_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.number_table.verticalHeader().setVisible(False)
        self.number_table.setAlternatingRowColors(True)
        self.number_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.number_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.number_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.number_table.setMinimumHeight(480)
        self.number_table.cellDoubleClicked.connect(
            lambda *_: self.update_selected_number()
        )
        layout.addWidget(self.number_table, 1)

        self.inventory_count_label = QLabel("Telephone numbers: 0")
        self.inventory_count_label.setObjectName("mutedText")
        layout.addWidget(self.inventory_count_label)
        self.load_telephone_inventory()
        return page

    def load_telephone_inventory(self):
        if not hasattr(self, "number_table"):
            return
        connection = None
        try:
            connection = get_connection()
            rows = connection.execute("""
                SELECT
                    v.number_id, v.telephone_number, v.service_status,
                    v.operational_status, v.employee_name, v.department_name,
                    v.notes, ta.assigned_from
                FROM v_telephone_number_inventory v
                LEFT JOIN telephone_assignments ta
                    ON ta.assignment_id = v.assignment_id
                ORDER BY
                    CASE WHEN v.telephone_number = '0244339818' THEN 0 ELSE 1 END,
                    v.telephone_number
            """).fetchall()
            self.number_table.setRowCount(0)
            for record in rows:
                row = self.number_table.rowCount()
                self.number_table.insertRow(row)
                values = [
                    record["telephone_number"], record["operational_status"],
                    record["service_status"], record["employee_name"] or "—",
                    record["department_name"] or "—", record["assigned_from"] or "—",
                    record["notes"] or "—",
                ]
                for column, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, record["telephone_number"])
                    self.number_table.setItem(row, column, item)
            self.filter_telephone_inventory()
        except Exception as exc:
            QMessageBox.critical(self, "Inventory Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

    def filter_telephone_inventory(self, *_):
        if not hasattr(self, "number_table"):
            return
        search = self.number_search.text().strip().casefold()
        selected_status = self.number_status_filter.currentData()
        visible = 0
        for row in range(self.number_table.rowCount()):
            status_item = self.number_table.item(row, 1)
            status = status_item.text() if status_item else ""
            status_match = selected_status in (None, "ALL") or status == selected_status
            text_match = any(
                search in (self.number_table.item(row, column).text().casefold()
                           if self.number_table.item(row, column) else "")
                for column in range(self.number_table.columnCount())
            ) if search else True
            show = status_match and text_match
            self.number_table.setRowHidden(row, not show)
            if show:
                visible += 1
        self.inventory_count_label.setText(
            f"Showing {visible:,} of {self.number_table.rowCount():,} telephone numbers"
        )

    def _selected_inventory_number(self):
        row = self.number_table.currentRow()
        if row is None or row < 0:
            return None
        item = self.number_table.item(row, 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def register_telephone_number(self):
        dialog = TelephoneNumberDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        data = dialog.number_data
        connection = None
        try:
            connection = get_connection()
            cursor = connection.execute("""
                INSERT INTO telephone_numbers (telephone_number, service_status, notes)
                VALUES (?, ?, ?)
            """, (data["telephone_number"], data["service_status"], data["notes"]))
            number_id = int(cursor.lastrowid)

            insert_audit_event(
                connection, "TELEPHONE_NUMBER", number_id, "REGISTERED",
                new_values={
                    "telephone_number": data["telephone_number"],
                    "service_status": data["service_status"],
                    "notes": data["notes"],
                },
                reason="Telephone number registered in inventory."
            )

            # If an employee was selected in the registration dialog, create the
            # assignment in the same transaction. The whole operation rolls back
            # if the assignment fails, preventing an orphaned partial registration.
            if data.get("employee_id") is not None:
                assignment_id = self.create_assignment_record(
                    connection=connection,
                    telephone_number=data["telephone_number"],
                    employee_id=data["employee_id"],
                    monthly_limit_pesewas=data["monthly_limit_pesewas"],
                    limit_type=data["limit_type"],
                )
                insert_audit_event(
                    connection, "TELEPHONE_NUMBER", number_id, "ASSIGNED_DURING_REGISTRATION",
                    new_values={
                        "assignment_id": assignment_id,
                        "employee_id": data["employee_id"],
                    },
                    reason="Telephone number assigned while registering it."
                )

            connection.commit()
            self.number_status_filter.setCurrentIndex(0)
            self.load_telephone_inventory()
            self.refresh_dashboard()
            self.load_telephone_assignments()
            self.load_employees()

            message = "Telephone number added to the inventory."
            if data.get("employee_id") is not None:
                message += " It was also assigned to the selected employee."
            else:
                message += " You can assign it later after confirming that its service is Active."
            QMessageBox.information(self, "Number Registered", message)

        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(self, "Number Registration Error", str(exc))
        finally:
            if connection:
                connection.close()

    def delete_selected_number(self):
        """Permanently delete a number only if it has no assignment or billing history."""
        telephone_number = self._selected_inventory_number()
        if not telephone_number:
            QMessageBox.information(
                self, "Select Number", "Select a telephone number before deleting."
            )
            return

        connection = None
        try:
            connection = get_connection()
            number = connection.execute("""
                SELECT number_id, telephone_number, service_status, notes
                FROM telephone_numbers
                WHERE telephone_number = ?
            """, (telephone_number,)).fetchone()
            if number is None:
                raise ValueError("The selected telephone number no longer exists.")

            assignment_count = int(connection.execute("""
                SELECT COUNT(*)
                FROM telephone_assignments
                WHERE telephone_number = ?
            """, (telephone_number,)).fetchone()[0])
            billing_count = int(connection.execute("""
                SELECT COUNT(*)
                FROM billing_records
                WHERE telephone_number = ?
            """, (telephone_number,)).fetchone()[0])

            if assignment_count or billing_count:
                reasons = []
                if assignment_count:
                    reasons.append(f"{assignment_count} assignment-history record(s)")
                if billing_count:
                    reasons.append(f"{billing_count} billing record(s)")
                QMessageBox.warning(
                    self,
                    "Telephone Number Has History",
                    f"{telephone_number} cannot be permanently deleted because it has "
                    + " and ".join(reasons)
                    + ".\n\nDeleting it would damage historical assignment or billing records.\n\n"
                    "Recommended action: change its service status to Inactive or Retired instead.",
                )
                return

            connection.close()
            connection = None

            confirmation = QMessageBox.question(
                self,
                "Permanently Delete Telephone Number",
                f"Permanently delete {telephone_number} from the number inventory?\n\n"
                "It has no assignment history or billing records. This action cannot be undone.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if confirmation != QMessageBox.StandardButton.Yes:
                return

            connection = get_connection()
            connection.execute("BEGIN IMMEDIATE")
            # Recheck both dependencies after confirmation to prevent a stale
            # selection from deleting a number that has just acquired history.
            current = connection.execute("""
                SELECT number_id, telephone_number, service_status, notes
                FROM telephone_numbers
                WHERE telephone_number = ?
            """, (telephone_number,)).fetchone()
            if current is None:
                raise ValueError("The telephone number was already removed by another operation.")

            assignment_count = connection.execute(
                "SELECT COUNT(*) FROM telephone_assignments WHERE telephone_number = ?",
                (telephone_number,),
            ).fetchone()[0]
            billing_count = connection.execute(
                "SELECT COUNT(*) FROM billing_records WHERE telephone_number = ?",
                (telephone_number,),
            ).fetchone()[0]
            if assignment_count or billing_count:
                raise ValueError(
                    "Assignment or billing history was added while the confirmation was open. "
                    "The telephone number has not been deleted."
                )

            insert_audit_event(
                connection,
                "TELEPHONE_NUMBER",
                current["number_id"],
                "PERMANENTLY_DELETED",
                old_values=dict(current),
                reason="Telephone number permanently deleted; no assignment or billing history existed.",
            )
            connection.execute(
                "DELETE FROM telephone_numbers WHERE number_id = ?",
                (current["number_id"],),
            )
            connection.commit()

            self.number_status_filter.setCurrentIndex(0)
            self.load_telephone_inventory()
            self.load_telephone_assignments()
            self.load_employees()
            self.refresh_dashboard()
            QMessageBox.information(
                self, "Number Deleted", f"{telephone_number} was permanently deleted from the inventory."
            )

        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(self, "Number Deletion Error", str(exc))
        finally:
            if connection:
                connection.close()

    def update_selected_number(self):
        telephone_number = self._selected_inventory_number()
        if not telephone_number:
            QMessageBox.information(self, "Select Number", "Select a telephone number first.")
            return
        connection = None
        try:
            connection = get_connection()
            record = connection.execute("""
                SELECT number_id, telephone_number, service_status, notes
                FROM telephone_numbers WHERE telephone_number = ?
            """, (telephone_number,)).fetchone()
            if record is None:
                raise ValueError("The selected telephone number no longer exists.")
        finally:
            if connection:
                connection.close()

        dialog = TelephoneNumberDialog(self, number_data=dict(record))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        data = dialog.number_data
        connection = None
        try:
            connection = get_connection()
            current_assignment = connection.execute("""
                SELECT assignment_id FROM telephone_assignments
                WHERE telephone_number = ? AND assigned_to IS NULL
            """, (telephone_number,)).fetchone()
            if data["service_status"] == "RETIRED" and current_assignment:
                raise ValueError("End the current assignment before retiring this number.")

            old_values = {
                "service_status": record["service_status"],
                "notes": record["notes"],
            }
            connection.execute("""
                UPDATE telephone_numbers
                SET service_status = ?, notes = ?, updated_at = CURRENT_TIMESTAMP
                WHERE telephone_number = ?
            """, (data["service_status"], data["notes"], telephone_number))
            insert_audit_event(
                connection, "TELEPHONE_NUMBER", record["number_id"], "STATUS_OR_NOTES_UPDATED",
                old_values=old_values,
                new_values={"service_status": data["service_status"], "notes": data["notes"]},
                reason=data["notes"] or "Telephone number status or notes updated."
            )
            connection.commit()
            # A row can disappear from a filtered view after its status changes
            # (for example, UNKNOWN -> AVAILABLE). Reset the status filter so
            # the user can immediately see the updated row.
            self.number_status_filter.setCurrentIndex(0)
            self.load_telephone_inventory()
            self.refresh_dashboard()
            status_message = {
                "ACTIVE": "The number is now Available unless it already has a current assignment.",
                "INACTIVE": "The number is marked Inactive and cannot be assigned.",
                "SUSPENDED": "The number is marked Suspended and cannot be assigned.",
                "RETIRED": "The number is marked Retired and cannot be assigned.",
                "UNKNOWN": "The number is marked Unknown and cannot be assigned until verified Active.",
            }.get(data["service_status"], "The telephone number was updated.")
            QMessageBox.information(
                self, "Number Updated",
                f"Telephone number information updated.\n\n{status_message}"
            )
        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(self, "Number Update Error", str(exc))
        finally:
            if connection:
                connection.close()

    def assign_selected_number(self):
        telephone_number = self._selected_inventory_number()
        row = self.number_table.currentRow()
        if not telephone_number or row < 0:
            QMessageBox.information(self, "Select Number", "Select a telephone number first.")
            return

        operational_item = self.number_table.item(row, 1)
        operational_status = operational_item.text() if operational_item else ""
        if operational_status not in {"AVAILABLE", "UNKNOWN"}:
            service_item = self.number_table.item(row, 2)
            service_status = service_item.text() if service_item else "Unknown"
            QMessageBox.warning(
                self, "Number Not Available",
                "This number cannot be assigned in its current state.\n\n"
                f"Current service status: {service_status}.\n"
                "Only Active or Unknown unassigned numbers can be assigned."
            )
            return

        dialog = TelephoneAssignmentDialog(self, telephone_number=telephone_number)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.save_assignment(dialog.assignment_data)

    def end_selected_inventory_assignment(self):
        telephone_number = self._selected_inventory_number()
        if not telephone_number:
            QMessageBox.information(self, "Select Number", "Select a telephone number first.")
            return
        self.end_assignment_for_number(telephone_number)

    def view_selected_number_history(self):
        telephone_number = self._selected_inventory_number()
        if not telephone_number:
            QMessageBox.information(self, "Select Number", "Select a telephone number first.")
            return
        dialog = AssignmentHistoryDialog(telephone_number, self)
        dialog.exec()

    def create_assignment_record(
        self, connection, telephone_number, employee_id,
        monthly_limit_pesewas, limit_type, assigned_from=None,
        allow_unknown_assignment=False
    ):
        """Validate and create a current assignment within an existing transaction."""
        assigned_from = assigned_from or date.today().isoformat()
        number = connection.execute("""
            SELECT number_id, service_status
            FROM telephone_numbers
            WHERE telephone_number = ?
        """, (telephone_number,)).fetchone()
        if number is None:
            raise ValueError("This number is not registered in the telephone number inventory.")
        service_status = number["service_status"]
        if service_status == "UNKNOWN":
            if not allow_unknown_assignment:
                raise ValueError(
                    "This number has UNKNOWN service status. Explicit confirmation is required before assignment."
                )
        elif service_status != "ACTIVE":
            raise ValueError(
                f"This number cannot be assigned because its service status is {service_status}. "
                "Only ACTIVE or explicitly confirmed UNKNOWN numbers can be assigned."
            )
        previous_assignment = connection.execute("""
            SELECT MAX(assigned_to) AS last_assigned_to
            FROM telephone_assignments
            WHERE telephone_number = ?
              AND assigned_to IS NOT NULL
        """, (telephone_number,)).fetchone()
        last_end_date = previous_assignment["last_assigned_to"]
        if last_end_date and assigned_from <= last_end_date:
            raise ValueError(
                f"The previous assignment ended on {last_end_date}. "
                "Because assignment end dates are inclusive, the new assignment "
                "must start on the following day or later."
            )
        employee = connection.execute(
            "SELECT employee_id, is_active FROM employees WHERE employee_id = ?",
            (employee_id,)
        ).fetchone()
        if employee is None or not employee["is_active"]:
            raise ValueError("Select an existing active employee.")
        existing = connection.execute("""
            SELECT assignment_id FROM telephone_assignments
            WHERE telephone_number = ? AND assigned_to IS NULL
        """, (telephone_number,)).fetchone()
        if existing:
            raise ValueError("This telephone number already has a current assignment.")
        if limit_type not in {"FIXED", "UNLIMITED", "REVIEW_REQUIRED"}:
            raise ValueError("Invalid limit type.")
        if limit_type == "FIXED":
            if not isinstance(monthly_limit_pesewas, int) or isinstance(monthly_limit_pesewas, bool) or monthly_limit_pesewas < 0:
                raise ValueError("A fixed allowance requires a valid non-negative limit in pesewas.")
        else:
            monthly_limit_pesewas = None

        cursor = connection.execute("""
            INSERT INTO telephone_assignments (
                telephone_number, employee_id, monthly_limit_pesewas,
                limit_type, assigned_from, assigned_to, assignment_date_basis
            )
            VALUES (?, ?, ?, ?, ?, NULL, 'CONFIRMED')
        """, (
            telephone_number, employee_id, monthly_limit_pesewas,
            limit_type, assigned_from
        ))
        assignment_id = int(cursor.lastrowid)
        insert_audit_event(
            connection, "TELEPHONE_ASSIGNMENT", assignment_id, "ASSIGNED",
            new_values={
                "telephone_number": telephone_number,
                "employee_id": employee_id,
                "monthly_limit_pesewas": monthly_limit_pesewas,
                "limit_type": limit_type,
                "assigned_from": assigned_from,
                "assignment_date_basis": "CONFIRMED",
                "service_status_at_assignment": service_status,
                "unknown_assignment_confirmed": bool(allow_unknown_assignment),
            },
            reason=(
                "Telephone number assigned after explicit confirmation despite UNKNOWN service status."
                if service_status == "UNKNOWN"
                else "Telephone number assigned through the application."
            )
        )
        return assignment_id

    def save_assignment(self, data):
        connection = None
        try:
            connection = get_connection()
            self.create_assignment_record(
                connection,
                data["telephone_number"],
                data["employee_id"],
                data["monthly_limit_pesewas"],
                data["limit_type"],
                allow_unknown_assignment=bool(data.get("allow_unknown_assignment")),
            )
            connection.commit()
            self.load_telephone_assignments()
            self.load_telephone_inventory()
            self.load_employees()
            self.refresh_dashboard()
            QMessageBox.information(self, "Assignment Created", "Telephone number assigned successfully.")
        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(self, "Assignment Error", str(exc))
        finally:
            if connection:
                connection.close()

    def end_assignment_for_number(self, telephone_number):
        """End the current assignment and explicitly choose the number's next service status.

        The default is ACTIVE, which makes an unassigned number AVAILABLE.
        The user can choose another service status when the line is not ready
        for reuse. Assignment closure and the status update are committed in
        one transaction.
        """
        connection = None
        try:
            connection = get_connection()
            assignment = connection.execute("""
                SELECT assignment_id, employee_id, assigned_from,
                       monthly_limit_pesewas, limit_type
                FROM telephone_assignments
                WHERE telephone_number = ? AND assigned_to IS NULL
            """, (telephone_number,)).fetchone()
            if assignment is None:
                raise ValueError("This telephone number has no current assignment.")

            number = connection.execute("""
                SELECT number_id, service_status, notes
                FROM telephone_numbers
                WHERE telephone_number = ?
            """, (telephone_number,)).fetchone()
            if number is None:
                raise ValueError("This telephone number is missing from the number inventory.")

            today = date.today()
            today_text = today.isoformat()
            if assignment["assigned_from"] and assignment["assigned_from"] > today_text:
                raise ValueError(
                    "The assignment start date is in the future. Correct the assignment date before ending it."
                )

            # Assignment end dates are inclusive. For an assignment that started
            # before today, yesterday is its final assigned day so the number can
            # be reused from today without overlapping assignment dates.
            yesterday_text = (today - timedelta(days=1)).isoformat()
            assigned_from = assignment["assigned_from"]
            end_date = today_text if assigned_from == today_text else yesterday_text

            # A number is Available only when it is unassigned AND its service
            # status is ACTIVE. Ask the user to confirm the service status while
            # ending the assignment instead of silently leaving UNKNOWN behind.
            dialog = QDialog(self)
            dialog.setWindowTitle("End Telephone Assignment")
            dialog.setMinimumWidth(500)
            dialog_layout = QVBoxLayout(dialog)

            explanation = QLabel(
                f"End the assignment of {telephone_number} with {end_date} as its final assigned day.\n\n"
                "Choose the number's service status after the assignment ends. "
                "Select Active to return the number to the Available pool. "
                "Only choose Active when the line is confirmed to be usable."
            )
            explanation.setWordWrap(True)
            dialog_layout.addWidget(explanation)

            form = QFormLayout()
            service_status_input = MenuSelect()
            service_status_options = [
                ("Active — make Available", "ACTIVE"),
                ("Unknown — not yet verified", "UNKNOWN"),
                ("Inactive", "INACTIVE"),
                ("Suspended", "SUSPENDED"),
                ("Retired", "RETIRED"),
            ]
            for label, value in service_status_options:
                service_status_input.addItem(label, value)
            service_status_input.setCurrentIndex(0)

            notes_input = QLineEdit(number["notes"] or "")
            notes_input.setPlaceholderText("Reason or service-status note (required for Inactive/Suspended/Retired)")
            form.addRow("Status after ending:", service_status_input)
            form.addRow("Notes:", notes_input)
            dialog_layout.addLayout(form)

            button_row = QHBoxLayout()
            confirm_button = QPushButton("End Assignment")
            confirm_button.setObjectName("actionButton")
            cancel_button = QPushButton("Cancel")
            confirm_button.clicked.connect(dialog.accept)
            cancel_button.clicked.connect(dialog.reject)
            button_row.addStretch()
            button_row.addWidget(cancel_button)
            button_row.addWidget(confirm_button)
            dialog_layout.addLayout(button_row)

            if dialog.exec() != QDialog.DialogCode.Accepted:
                return

            new_service_status = service_status_input.currentData()
            new_notes = notes_input.text().strip() or None
            if new_service_status in {"INACTIVE", "SUSPENDED", "RETIRED"} and not new_notes:
                QMessageBox.warning(
                    self,
                    "Reason Required",
                    "Enter a note explaining why the number is Inactive, Suspended or Retired."
                )
                return

            connection.execute("""
                UPDATE telephone_assignments
                SET assigned_to = ?
                WHERE assignment_id = ? AND assigned_to IS NULL
            """, (end_date, assignment["assignment_id"]))
            insert_audit_event(
                connection, "TELEPHONE_ASSIGNMENT", assignment["assignment_id"], "ENDED",
                old_values={"assigned_to": None},
                new_values={"assigned_to": end_date},
                reason="Assignment ended through the application."
            )

            old_number_values = {
                "service_status": number["service_status"],
                "notes": number["notes"],
            }
            new_number_values = {
                "service_status": new_service_status,
                "notes": new_notes,
            }
            if old_number_values != new_number_values:
                connection.execute("""
                    UPDATE telephone_numbers
                    SET service_status = ?, notes = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE number_id = ?
                """, (new_service_status, new_notes, number["number_id"]))
                insert_audit_event(
                    connection,
                    "TELEPHONE_NUMBER",
                    number["number_id"],
                    "STATUS_UPDATED_WHEN_ASSIGNMENT_ENDED",
                    old_values=old_number_values,
                    new_values=new_number_values,
                    reason="Service status confirmed while ending telephone assignment."
                )

            connection.commit()
            self.number_status_filter.setCurrentIndex(0)
            self.load_telephone_assignments()
            self.load_telephone_inventory()
            self.load_employees()
            self.refresh_dashboard()

            status_message = {
                "ACTIVE": "The number is now Available and can be assigned to another active employee.",
                "UNKNOWN": "The number remains Unknown and cannot be assigned until its service is verified.",
                "INACTIVE": "The number is Inactive and cannot be assigned.",
                "SUSPENDED": "The number is Suspended and cannot be assigned.",
                "RETIRED": "The number is Retired and cannot be assigned.",
            }.get(new_service_status, "The telephone assignment has been ended.")
            QMessageBox.information(
                self,
                "Assignment Ended",
                f"The assignment has been closed with {end_date} as its final assigned day.\n\n"
                f"{status_message}"
            )
        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(self, "End Assignment Error", str(exc))
        finally:
            if connection:
                connection.close()

    # ========================================================
    # TELEPHONE ASSIGNMENTS
    # ========================================================

    def create_telephone_assignments_page(self):
        page = QWidget()
        page.setMinimumHeight(760)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        header = QHBoxLayout()
        heading = QLabel("Current Telephone Assignments")
        heading.setObjectName("sectionTitle")
        header.addWidget(heading)
        header.addStretch()
        self.refresh_assignments_button = QPushButton("Refresh")
        self.refresh_assignments_button.clicked.connect(
            lambda checked=False: self._run_refresh(
                self.refresh_assignments_button, self.load_telephone_assignments
            )
        )
        self.add_assignment_button = QPushButton("+ Assign Available Number")
        self.add_assignment_button.setObjectName("actionButton")
        self.add_assignment_button.clicked.connect(self.register_telephone_assignment)
        self.end_assignment_button = QPushButton("End Selected Assignment")
        self.end_assignment_button.clicked.connect(self.end_selected_assignment)
        self.edit_assignment_limit_button = QPushButton("Edit Selected Limit")
        self.edit_assignment_limit_button.clicked.connect(self.edit_selected_assignment_limit)
        header.addWidget(self.refresh_assignments_button)
        header.addWidget(self.add_assignment_button)
        header.addWidget(self.edit_assignment_limit_button)
        header.addWidget(self.end_assignment_button)
        layout.addLayout(header)

        self.assignment_search = QLineEdit()
        self.assignment_search.setPlaceholderText("Search number, employee or department...")
        self.assignment_search.textChanged.connect(self.filter_telephone_assignments)
        layout.addWidget(self.assignment_search)

        self.assignment_table = QTableWidget(0, 7)
        self.assignment_table.setHorizontalHeaderLabels([
            "Assignment ID", "Telephone Number", "Employee", "Department",
            "Monthly Limit (Next Month)", "Limit Type", "Assigned From"
        ])
        self.assignment_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.assignment_table.verticalHeader().setVisible(False)
        self.assignment_table.setAlternatingRowColors(True)
        self.assignment_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.assignment_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.assignment_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.assignment_table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.assignment_table.setFocus()
        self.assignment_table.setMouseTracking(False)
        # Explicitly select the complete record whenever any cell is clicked.
        self.assignment_table.cellClicked.connect(
            lambda row, column: self.assignment_table.selectRow(row)
        )
        self.assignment_table.setMinimumHeight(450)
        layout.addWidget(self.assignment_table, 1)

        self.assignment_count_label = QLabel("Current assignments: 0")
        self.assignment_count_label.setObjectName("mutedText")
        layout.addWidget(self.assignment_count_label)
        self.load_telephone_assignments()
        return page

    def load_telephone_assignments(self):
        if not hasattr(self, "assignment_table"):
            return
        connection = None
        try:
            connection = get_connection()
            assignments = connection.execute("""
                SELECT
                    ta.assignment_id, ta.telephone_number, e.full_name,
                    d.department_name, ta.monthly_limit_pesewas,
                    ta.limit_type, ta.assigned_from
                FROM telephone_assignments ta
                LEFT JOIN employees e ON e.employee_id = ta.employee_id
                LEFT JOIN departments d ON d.department_id = e.department_id
                WHERE ta.assigned_to IS NULL
                ORDER BY ta.telephone_number
            """).fetchall()
            self.assignment_table.setRowCount(0)
            display_month = next_billing_month()
            for assignment in assignments:
                row = self.assignment_table.rowCount()
                self.assignment_table.insertRow(row)
                effective_type, effective_amount, effective_from = get_effective_assignment_limit(
                    connection,
                    assignment["assignment_id"],
                    display_month,
                    assignment["limit_type"],
                    assignment["monthly_limit_pesewas"],
                )
                if effective_type == "UNLIMITED":
                    monthly_limit = "Unlimited"
                elif effective_type == "REVIEW_REQUIRED":
                    monthly_limit = "Pending review"
                else:
                    value = effective_amount
                    monthly_limit = "Invalid configuration" if value is None else f"GHS {value / 100:,.2f}"
                values = [
                    assignment["assignment_id"], assignment["telephone_number"],
                    assignment["full_name"] or "Unknown employee",
                    assignment["department_name"] or "Unassigned",
                    monthly_limit, effective_type,
                    assignment["assigned_from"] or "Unknown",
                ]
                for column, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    item.setFlags(
                        Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                    )
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, assignment["assignment_id"])
                    self.assignment_table.setItem(row, column, item)
            self.filter_telephone_assignments(self.assignment_search.text())
        except Exception as exc:
            QMessageBox.critical(self, "Assignment Loading Error", str(exc))
        finally:
            if connection:
                connection.close()

    def filter_telephone_assignments(self, search_text=""):
        search_text = search_text.strip().casefold()
        visible_count = 0
        for row in range(self.assignment_table.rowCount()):
            matches = any(
                search_text in (self.assignment_table.item(row, column).text().casefold()
                                if self.assignment_table.item(row, column) else "")
                for column in range(1, self.assignment_table.columnCount())
            ) if search_text else True
            self.assignment_table.setRowHidden(row, not matches)
            if matches:
                visible_count += 1
        self.assignment_count_label.setText(
            f"Showing {visible_count:,} of {self.assignment_table.rowCount():,} current assignments"
        )

    def register_telephone_assignment(self):
        dialog = TelephoneAssignmentDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.save_assignment(dialog.assignment_data)

    def edit_selected_assignment_limit(self):
        """Schedule a limit change without overwriting earlier monthly limits."""
        row = self.assignment_table.currentRow()
        if row is None or row < 0:
            QMessageBox.information(
                self, "Select Assignment", "Select a current telephone assignment first."
            )
            return
        id_item = self.assignment_table.item(row, 0)
        assignment_id = id_item.data(Qt.ItemDataRole.UserRole) if id_item else None
        if assignment_id is None:
            QMessageBox.warning(
                self, "Assignment Not Found", "The selected assignment could not be identified. Refresh the list and try again."
            )
            return

        dialog = AssignmentLimitDialog(int(assignment_id), self)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.change_data:
            return

        change = dialog.change_data
        connection = None
        try:
            connection = get_connection()
            connection.execute("BEGIN IMMEDIATE")
            assignment = connection.execute(
                """SELECT assignment_id, telephone_number, employee_id,
                          limit_type, monthly_limit_pesewas
                   FROM telephone_assignments
                   WHERE assignment_id = ? AND assigned_to IS NULL""",
                (assignment_id,),
            ).fetchone()
            if assignment is None:
                raise ValueError("The selected assignment is no longer current.")

            latest_type, latest_amount, _ = get_effective_assignment_limit(
                connection,
                assignment_id,
                change["effective_from_month"],
                assignment["limit_type"],
                assignment["monthly_limit_pesewas"],
            )
            if (latest_type, latest_amount) == (
                change["limit_type"], change["monthly_limit_pesewas"]
            ):
                raise ValueError("The selected limit is already effective for that month. No change was necessary.")

            limit_change_id = add_assignment_limit_change(
                connection,
                assignment_id,
                change["limit_type"],
                change["monthly_limit_pesewas"],
                change["effective_from_month"],
                change["reason"],
            )
            insert_audit_event(
                connection,
                "TELEPHONE_ASSIGNMENT_LIMIT",
                limit_change_id,
                "LIMIT_CHANGED",
                old_values={
                    "limit_type": latest_type,
                    "monthly_limit_pesewas": latest_amount,
                },
                new_values={
                    "assignment_id": assignment_id,
                    "telephone_number": assignment["telephone_number"],
                    "limit_type": change["limit_type"],
                    "monthly_limit_pesewas": change["monthly_limit_pesewas"],
                    "effective_from_month": change["effective_from_month"],
                },
                reason=change["reason"],
            )
            connection.commit()
            self.load_telephone_assignments()
            QMessageBox.information(
                self,
                "Allowance Limit Scheduled",
                f"The new limit for {assignment['telephone_number']} will take effect from "
                f"{change['effective_from_month']}. Previous limit history has been preserved.",
            )
        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(self, "Limit Update Error", str(exc))
        finally:
            if connection:
                connection.close()

    def end_selected_assignment(self):
        row = self.assignment_table.currentRow()
        if row is None or row < 0:
            QMessageBox.information(self, "Select Assignment", "Select a current assignment first.")
            return
        phone_item = self.assignment_table.item(row, 1)
        telephone_number = phone_item.text() if phone_item else None
        if telephone_number:
            self.end_assignment_for_number(telephone_number)

    # ========================================================
    # ALLOWANCE REPORTS
    # ========================================================

    def create_allowance_reports_page(self):
        page = QWidget()
        page.setMinimumHeight(850)

        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 15)
        layout.setSpacing(16)

        heading = QLabel("Monthly Allowance Reports")
        heading.setObjectName("sectionTitle")
        layout.addWidget(heading)

        description = QLabel(
            "Calculate monthly telephone expenditure against the "
            "allowance assigned to each telephone number. Select a "
            "billing month and import batch before previewing."
        )
        description.setObjectName("mutedText")
        description.setWordWrap(True)
        layout.addWidget(description)

        selection_layout = QHBoxLayout()

        self.report_month_combo = MenuSelect()
        self.report_month_combo.setMinimumWidth(140)
        self.report_month_combo.currentIndexChanged.connect(
            self.load_report_batches
        )

        self.report_batch_combo = MenuSelect()
        self.report_batch_combo.setMinimumWidth(250)

        selection_layout.addWidget(QLabel("Billing Month:"))
        selection_layout.addWidget(self.report_month_combo)
        selection_layout.addWidget(QLabel("Import Batch:"))
        selection_layout.addWidget(self.report_batch_combo)

        self.preview_report_button = QPushButton("Preview Report")
        self.preview_report_button.setObjectName("actionButton")
        self.preview_report_button.clicked.connect(
            self.preview_allowance_report
        )

        self.export_report_button = QPushButton("Export Excel")
        self.export_report_button.setObjectName("actionButton")
        self.export_report_button.clicked.connect(
            self.export_allowance_report
        )

        self.refresh_reports_button = QPushButton("Refresh Data")
        self.refresh_reports_button.clicked.connect(
            self.refresh_allowance_report_data
        )

        selection_layout.addWidget(self.preview_report_button)
        selection_layout.addWidget(self.export_report_button)
        selection_layout.addWidget(self.refresh_reports_button)

        layout.addLayout(selection_layout)

        self.report_summary_label = QLabel(
            "Select a billing month and batch to preview a report."
        )
        self.report_summary_label.setObjectName("statCard")
        self.report_summary_label.setWordWrap(True)
        self.report_summary_label.setMinimumHeight(95)
        self.report_summary_label.setContentsMargins(12, 12, 12, 12)
        layout.addWidget(self.report_summary_label)

        records_heading = QLabel("Telephone Allowance Results")
        records_heading.setObjectName("sectionTitle")
        layout.addWidget(records_heading)

        self.report_table = QTableWidget(0, 10)
        self.report_table.setHorizontalHeaderLabels([
            "Telephone Number",
            "Employee",
            "Department",
            "Nationality",
            "Expenditure (GHS)",
            "Monthly Limit (GHS)",
            "Remaining (GHS)",
            "Excess (GHS)",
            "Status",
            "Source Pages"
        ])

        self.report_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.report_table.horizontalHeader().setStretchLastSection(True)
        self.report_table.verticalHeader().setVisible(False)
        self.report_table.setAlternatingRowColors(True)
        self.report_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.report_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self.report_table.setMinimumHeight(450)

        layout.addWidget(self.report_table, 1)

        self.report_status_label = QLabel(
            "No report has been calculated."
        )
        self.report_status_label.setObjectName("mutedText")
        layout.addWidget(self.report_status_label)

        self.report_result = None
        self.load_report_months()

        return page

    def refresh_allowance_report_data(self):
        """Reload billing months and batches while retaining valid selections."""
        if hasattr(self, "refresh_reports_button"):
            self.refresh_reports_button.setEnabled(False)
        try:
            self.load_report_months()
        finally:
            if hasattr(self, "refresh_reports_button"):
                self.refresh_reports_button.setEnabled(True)

    def load_report_months(self):
        """Load billing months that have imported batches."""

        if not hasattr(self, "report_month_combo"):
            return

        previous_month = self.report_month_combo.currentText()

        self.report_month_combo.blockSignals(True)
        self.report_month_combo.clear()

        connection = None

        try:
            connection = get_connection()

            rows = connection.execute("""
                SELECT DISTINCT bp.period_month
                FROM billing_periods bp
                JOIN import_batches ib
                    ON ib.period_id = bp.period_id
                ORDER BY bp.period_month DESC
            """).fetchall()

            for row in rows:
                self.report_month_combo.addItem(
                    row["period_month"]
                )

            previous_index = self.report_month_combo.findText(
                previous_month
            )

            if previous_index >= 0:
                self.report_month_combo.setCurrentIndex(
                    previous_index
                )

        except Exception as exc:
            QMessageBox.critical(
                self,
                "Report Loading Error",
                f"Could not load billing months:\n{exc}"
            )

        finally:
            if connection:
                connection.close()

            self.report_month_combo.blockSignals(False)

        self.load_report_batches()

    def load_report_batches(self):
        """Load import batches for the selected billing month."""

        previous_batch_id = self.report_batch_combo.currentData()
        self.report_batch_combo.clear()
        self.report_table.setRowCount(0)
        self.report_result = None

        period_month = self.report_month_combo.currentText()

        if not period_month:
            self.report_summary_label.setText(
                "No billing months with imported batches were found."
            )
            self.report_status_label.setText(
                "Import a billing PDF before generating a report."
            )
            return

        connection = None

        try:
            connection = get_connection()

            rows = connection.execute("""
                SELECT
                    ib.import_batch_id,
                    ib.source_file,
                    ib.import_status
                FROM import_batches ib
                JOIN billing_periods bp
                    ON bp.period_id = ib.period_id
                WHERE bp.period_month = ?
                ORDER BY ib.import_batch_id
            """, (period_month,)).fetchall()

            for row in rows:
                label = (
                    f"Batch {row['import_batch_id']} - "
                    f"{row['source_file']} "
                    f"({row['import_status']})"
                )

                self.report_batch_combo.addItem(
                    label,
                    row["import_batch_id"]
                )

            if previous_batch_id is not None:
                previous_index = self.report_batch_combo.findData(
                    previous_batch_id
                )
                if previous_index >= 0:
                    self.report_batch_combo.setCurrentIndex(previous_index)

        except Exception as exc:
            QMessageBox.critical(
                self,
                "Batch Loading Error",
                f"Could not load import batches:\n{exc}"
            )

        finally:
            if connection:
                connection.close()

        self.report_summary_label.setText(
            "Select an import batch and click Preview Report."
        )
        self.report_status_label.setText(
            "The report has not yet been calculated."
        )

    def preview_allowance_report(self):
        """Calculate and display the selected monthly allowance report."""

        period_month = self.report_month_combo.currentText()
        import_batch_id = self.report_batch_combo.currentData()

        if not period_month or import_batch_id is None:
            QMessageBox.warning(
                self,
                "Selection Required",
                "Select a billing month and import batch first."
            )
            return

        self.preview_report_button.setEnabled(False)
        self.report_status_label.setText(
            "Calculating monthly allowances..."
        )

        try:
            result = calculate_monthly_allowances(
                period_month=period_month,
                import_batch_id=import_batch_id
            )

        except Exception as exc:
            self.report_result = None
            self.preview_report_button.setEnabled(True)

            QMessageBox.critical(
                self,
                "Calculation Error",
                str(exc)
            )

            self.report_status_label.setText(
                "The allowance calculation failed."
            )
            return

        finally:
            self.preview_report_button.setEnabled(True)

        self.report_result = result

        summary = result["summary"]

        self.report_summary_label.setText(
            f"Billing Month: {result['period_month']}    |    "
            f"Batch: {result['import_batch_id']}    |    "
            f"Source: {result['source_file']}\n\n"
            f"Billing Records: {summary['billing_record_count']:,}    |    "
            f"Telephone Numbers: "
            f"{summary['unique_telephone_numbers']:,}\n"
            f"Total Expenditure: "
            f"GHS {summary['total_expenditure_pesewas'] / 100:,.2f}    |    "
            f"Validated Expenditure: "
            f"GHS {summary['validated_expenditure_pesewas'] / 100:,.2f}    |    "
            f"Review Expenditure: "
            f"GHS {summary['review_expenditure_pesewas'] / 100:,.2f}\n\n"
            f"Within Limit: {summary['within_limit']}    |    "
            f"Exceeded: {summary['exceeded_limit']}    |    "
            f"Unlimited: {summary['unlimited']}    |    "
            f"Unmatched: {summary['unmatched']}    |    "
            f"Review Required: {summary['review_required']}    |    "
            f"Duplicates: {summary['duplicate_billing_numbers']}\n"
            f"Assumed Assignment Dates: {summary.get('assumed_assignment_dates', 0)}    |    "
            f"Ownership Review: {summary.get('attribution_review_required', 0)}"
        )

        records = result["records"]

        self.report_table.setRowCount(0)

        for record in records:
            row_index = self.report_table.rowCount()
            self.report_table.insertRow(row_index)

            source_pages = ", ".join(
                str(page)
                for page in record["source_pages"]
                if page is not None
            )

            values = [
                record["telephone_number"],
                record["employee_name"] or "Unassigned",
                record["department"] or "N/A",
                record.get("nationality") or "UNKNOWN",
                money_number_display(
                    record["expenditure_pesewas"]
                ),
                (
                    "Unlimited"
                    if record["limit_type"] == "UNLIMITED"
                    else money_number_display(
                        record["monthly_limit_pesewas"]
                    )
                ),
                money_number_display(
                    record["remaining_pesewas"]
                ),
                money_number_display(
                    record["excess_pesewas"]
                ),
                record["calculation_status"],
                source_pages or "N/A"
            ]

            for column_index, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                self.report_table.setItem(
                    row_index,
                    column_index,
                    item
                )

            # Format the status as a normal table item. Using a QLabel as a
            # cell widget made the status look like a separate floating badge,
            # and its size/margins did not follow the table's row layout.
            status_item = self.report_table.item(row_index, 8)
            calculation_status = str(
                record.get("calculation_status", "")
            ).strip().replace("_", " ").replace("-", " ").casefold()

            try:
                has_excess = int(record.get("excess_pesewas") or 0) > 0
            except (TypeError, ValueError):
                has_excess = False

            is_exceeded = (
                calculation_status in {
                    "exceeded limit", "exceeded", "over limit"
                }
                or has_excess
            )

            if status_item is not None and is_exceeded:
                status_item.setText("EXCEEDED LIMIT")
                status_item.setTextAlignment(
                    Qt.AlignmentFlag.AlignCenter
                )
                status_item.setBackground(QBrush(QColor("#FEE2E2")))
                status_item.setForeground(QBrush(QColor("#172B4D")))

                status_font = status_item.font()
                status_font.setBold(True)
                status_item.setFont(status_font)
                status_item.setToolTip(
                    "Employee's telephone expenditure exceeds the monthly allowance limit."
                )

        self.report_table.resizeRowsToContents()

        self.report_status_label.setText(
            f"Calculation completed. {len(records):,} telephone "
            "numbers included in this report."
        )

    def export_allowance_report(self):
        """Export the selected monthly allowance report to Excel."""

        period_month = self.report_month_combo.currentText()
        import_batch_id = self.report_batch_combo.currentData()

        if not period_month or import_batch_id is None:
            QMessageBox.warning(
                self,
                "Selection Required",
                "Select a billing month and import batch first."
            )
            return

        if self.report_result is None:
            QMessageBox.warning(
                self,
                "Preview Required",
                "Preview the allowance report before exporting it."
            )
            return

        output_dir = QFileDialog.getExistingDirectory(
            self,
            "Select Excel Report Destination"
        )

        if not output_dir:
            return

        try:
            output_path = export_monthly_report(
                period_month=period_month,
                import_batch_id=import_batch_id,
                output_dir=output_dir
            )

            QMessageBox.information(
                self,
                "Export Successful",
                f"Excel report saved successfully:\n\n{output_path}"
            )

            self.report_status_label.setText(
                f"Excel report exported: {output_path}"
            )

        except Exception as exc:
            QMessageBox.critical(
                self,
                "Export Error",
                f"Could not export the Excel report:\n{exc}"
            )

    # ========================================================
    # IMPORT HISTORY
    # ========================================================

    def create_import_history_page(self):
        page = QWidget()
        page.setMinimumHeight(950)

        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 15)
        layout.setSpacing(16)

        header = QHBoxLayout()

        heading = QLabel("Import History")
        heading.setObjectName("sectionTitle")

        header.addWidget(heading)
        header.addStretch()

        self.refresh_history_button = QPushButton("Refresh History")
        self.refresh_history_button.clicked.connect(
            lambda checked=False: self._run_refresh(
                self.refresh_history_button, self.load_import_history
            )
        )

        self.delete_selected_import_button = QPushButton("Delete Selected Import")
        self.delete_selected_import_button.setObjectName("dangerButton")
        self.delete_selected_import_button.setEnabled(False)
        self.delete_selected_import_button.clicked.connect(
            self.delete_selected_billing_import
        )

        self.delete_all_imports_button = QPushButton("Clear All Billing Imports")
        self.delete_all_imports_button.setObjectName("dangerButton")
        self.delete_all_imports_button.clicked.connect(
            self.delete_all_billing_imports
        )

        header.addWidget(self.refresh_history_button)
        header.addWidget(self.delete_selected_import_button)
        header.addWidget(self.delete_all_imports_button)
        layout.addLayout(header)

        description = QLabel(
            "Review previous billing imports, their processing status, "
            "record counts and extraction issues. Select an import to "
            "inspect its issues or delete that billing batch and its "
            "dependent billing data. Employee and telephone master records "
            "are not deleted."
        )
        description.setObjectName("mutedText")
        description.setWordWrap(True)
        layout.addWidget(description)

        self.history_count_label = QLabel(
            "No import history loaded."
        )
        self.history_count_label.setObjectName("mutedText")
        layout.addWidget(self.history_count_label)

        history_heading = QLabel("Previous Imports")
        history_heading.setObjectName("sectionTitle")
        layout.addWidget(history_heading)

        self.history_table = QTableWidget(0, 8)
        self.history_table.setHorizontalHeaderLabels([
            "Batch ID",
            "Billing Month",
            "Source File",
            "Invoice Total (GHS)",
            "Records",
            "Issues",
            "Status",
            "Imported At"
        ])

        self.history_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.history_table.horizontalHeader().setStretchLastSection(True)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.history_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self.history_table.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection
        )
        self.history_table.setMinimumHeight(330)

        self.history_table.itemSelectionChanged.connect(
            self.load_selected_import_details
        )

        layout.addWidget(self.history_table)

        details_heading = QLabel("Selected Import Details")
        details_heading.setObjectName("sectionTitle")
        layout.addWidget(details_heading)

        self.history_details_label = QLabel(
            "Select an import above to view its details."
        )
        self.history_details_label.setObjectName("mutedText")
        self.history_details_label.setWordWrap(True)
        layout.addWidget(self.history_details_label)

        issues_heading = QLabel("Recorded Import Issues")
        issues_heading.setObjectName("sectionTitle")
        layout.addWidget(issues_heading)

        self.history_issues_table = QTableWidget(0, 4)
        self.history_issues_table.setHorizontalHeaderLabels([
            "Issue Type",
            "Source Page",
            "Details",
            "Recorded At"
        ])

        self.history_issues_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.history_issues_table.horizontalHeader().setStretchLastSection(
            True
        )
        self.history_issues_table.verticalHeader().setVisible(False)
        self.history_issues_table.setAlternatingRowColors(True)
        self.history_issues_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.history_issues_table.setMinimumHeight(220)

        layout.addWidget(self.history_issues_table, 1)

        self.load_import_history()

        return page

    def load_import_history(self):
        """Load all previous import batches and their summary information."""

        connection = None
        selected_batch_id = None

        selected_row = self.history_table.currentRow()
        if selected_row >= 0:
            selected_item = self.history_table.item(selected_row, 0)
            if selected_item is not None:
                selected_batch_id = selected_item.data(
                    Qt.ItemDataRole.UserRole
                )

        try:
            connection = get_connection()

            imports = connection.execute("""
                SELECT
                    ib.import_batch_id,
                    ib.source_file,
                    ib.invoice_grand_total_pesewas,
                    ib.import_status,
                    ib.imported_at,
                    bp.period_month,

                    COUNT(DISTINCT br.billing_record_id)
                        AS records_imported,

                    COUNT(DISTINCT ii.issue_id)
                        AS issues_recorded

                FROM import_batches ib

                JOIN billing_periods bp
                    ON bp.period_id = ib.period_id

                LEFT JOIN billing_records br
                    ON br.import_batch_id = ib.import_batch_id

                LEFT JOIN import_issues ii
                    ON ii.import_batch_id = ib.import_batch_id

                GROUP BY
                    ib.import_batch_id,
                    ib.source_file,
                    ib.invoice_grand_total_pesewas,
                    ib.import_status,
                    ib.imported_at,
                    bp.period_month

                ORDER BY
                    ib.imported_at DESC,
                    ib.import_batch_id DESC
            """).fetchall()

            self.history_table.setRowCount(0)

            restored_row = None

            for import_record in imports:
                row = self.history_table.rowCount()
                self.history_table.insertRow(row)

                invoice_total = import_record[
                    "invoice_grand_total_pesewas"
                ]

                invoice_display = (
                    money_number_display(invoice_total)
                    if invoice_total is not None
                    else "Unavailable"
                )

                values = [
                    import_record["import_batch_id"],
                    import_record["period_month"],
                    import_record["source_file"],
                    invoice_display,
                    import_record["records_imported"],
                    import_record["issues_recorded"],
                    import_record["import_status"],
                    import_record["imported_at"]
                ]

                for column, value in enumerate(values):
                    item = QTableWidgetItem(str(value))

                    if column == 0:
                        item.setData(
                            Qt.ItemDataRole.UserRole,
                            import_record["import_batch_id"]
                        )

                    self.history_table.setItem(row, column, item)

                if (
                    selected_batch_id is not None
                    and import_record["import_batch_id"] == selected_batch_id
                ):
                    restored_row = row

            self.history_count_label.setText(
                f"Showing {len(imports):,} imported billing batches."
            )

            if restored_row is not None:
                self.history_table.selectRow(restored_row)

            elif imports:
                self.history_table.selectRow(0)

            else:
                self.history_details_label.setText(
                    "No billing imports have been recorded."
                )
                self.history_issues_table.setRowCount(0)

        except Exception as exc:
            QMessageBox.critical(
                self,
                "Import History Error",
                f"Could not load import history:\n{exc}"
            )

        finally:
            if connection:
                connection.close()

    def _selected_import_batch_id(self):
        """Return the batch ID selected in the import-history table."""
        selected_row = self.history_table.currentRow()
        if selected_row < 0:
            return None
        item = self.history_table.item(selected_row, 0)
        return (
            item.data(Qt.ItemDataRole.UserRole)
            if item is not None else None
        )

    def _refresh_after_billing_import_deletion(self):
        """Refresh all views whose data depends on imported billing batches."""
        self.load_import_history()
        self.load_report_months()
        self.refresh_dashboard()

    def delete_selected_billing_import(self):
        """Delete one billing batch and all data owned by that batch."""
        batch_id = self._selected_import_batch_id()
        if batch_id is None:
            QMessageBox.information(
                self, "No Import Selected", "Select a billing import first."
            )
            return

        connection = None
        try:
            connection = get_connection()
            batch = connection.execute("""
                SELECT
                    ib.import_batch_id,
                    ib.source_file,
                    ib.invoice_grand_total_pesewas,
                    ib.import_status,
                    ib.imported_at,
                    bp.period_id,
                    bp.period_month
                FROM import_batches ib
                JOIN billing_periods bp ON bp.period_id = ib.period_id
                WHERE ib.import_batch_id = ?
            """, (batch_id,)).fetchone()

            if batch is None:
                QMessageBox.information(
                    self,
                    "Import Not Found",
                    "The selected import no longer exists. Refreshing the history."
                )
                self.load_import_history()
                return

            record_count = connection.execute(
                "SELECT COUNT(*) FROM billing_records WHERE import_batch_id = ?",
                (batch_id,),
            ).fetchone()[0]
            issue_count = connection.execute(
                "SELECT COUNT(*) FROM import_issues WHERE import_batch_id = ?",
                (batch_id,),
            ).fetchone()[0]
        except Exception as exc:
            QMessageBox.critical(
                self, "Import Lookup Error", f"Could not load the selected import:\n\n{exc}"
            )
            return
        finally:
            if connection:
                connection.close()

        confirmation = QMessageBox.question(
            self,
            "Delete Billing Import",
            "Permanently delete this billing import?\n\n"
            f"Batch: {batch['import_batch_id']}\n"
            f"Billing month: {batch['period_month']}\n"
            f"Source file: {batch['source_file']}\n"
            f"Billing records: {record_count:,}\n"
            f"Import issues: {issue_count:,}\n\n"
            "This also removes preview-correction audit entries tied to the "
            "deleted billing records. A deletion audit entry will be retained.\n\n"
            "Employees, telephone numbers, assignments, allowance limits and "
            "employee roster history will NOT be deleted. This action cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmation != QMessageBox.StandardButton.Yes:
            return

        connection = None
        try:
            connection = get_connection()
            connection.execute("BEGIN IMMEDIATE")

            # Re-read inside the write transaction to avoid deleting a stale row.
            current = connection.execute("""
                SELECT
                    ib.import_batch_id,
                    ib.source_file,
                    ib.invoice_grand_total_pesewas,
                    ib.import_status,
                    ib.imported_at,
                    ib.period_id,
                    bp.period_month
                FROM import_batches ib
                JOIN billing_periods bp ON bp.period_id = ib.period_id
                WHERE ib.import_batch_id = ?
            """, (batch_id,)).fetchone()
            if current is None:
                raise ValueError("The selected import was already deleted by another action.")

            current_record_count = connection.execute(
                "SELECT COUNT(*) FROM billing_records WHERE import_batch_id = ?",
                (batch_id,),
            ).fetchone()[0]
            current_issue_count = connection.execute(
                "SELECT COUNT(*) FROM import_issues WHERE import_batch_id = ?",
                (batch_id,),
            ).fetchone()[0]

            insert_audit_event(
                connection,
                "IMPORT_BATCH",
                batch_id,
                "DELETED",
                old_values={
                    "source_file": current["source_file"],
                    "billing_month": current["period_month"],
                    "invoice_grand_total_pesewas": current["invoice_grand_total_pesewas"],
                    "import_status": current["import_status"],
                    "imported_at": current["imported_at"],
                    "billing_records_deleted": current_record_count,
                    "import_issues_deleted": current_issue_count,
                },
                reason="Billing import and its dependent billing data deleted from Import History.",
                changed_by="APPLICATION_USER",
            )

            # Corrections point to billing_record_id. Remove those dependent
            # audit rows, while retaining the batch-deletion event above.
            connection.execute("""
                DELETE FROM audit_log
                WHERE entity_type = 'BILLING_RECORD'
                  AND entity_id IN (
                      SELECT CAST(billing_record_id AS TEXT)
                      FROM billing_records
                      WHERE import_batch_id = ?
                  )
            """, (batch_id,))
            connection.execute(
                "DELETE FROM import_issues WHERE import_batch_id = ?",
                (batch_id,),
            )
            connection.execute(
                "DELETE FROM billing_records WHERE import_batch_id = ?",
                (batch_id,),
            )
            connection.execute(
                "DELETE FROM import_batches WHERE import_batch_id = ?",
                (batch_id,),
            )

            # Billing periods exist only to group billing imports. Remove the
            # period row only when no remaining import batch uses it.
            connection.execute("""
                DELETE FROM billing_periods
                WHERE period_id = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM import_batches
                      WHERE import_batches.period_id = billing_periods.period_id
                  )
            """, (current["period_id"],))

            connection.commit()
            self._refresh_after_billing_import_deletion()
            QMessageBox.information(
                self,
                "Import Deleted",
                f"Billing batch {batch_id} and its {current_record_count:,} "
                f"billing records and {current_issue_count:,} import issues were deleted. "
                "Employee and telephone master data were preserved."
            )

        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(
                self,
                "Delete Import Error",
                f"The billing import was not deleted.\n\n{exc}"
            )
        finally:
            if connection:
                connection.close()

    def delete_all_billing_imports(self):
        """Delete all PDF billing imports while preserving master records."""
        connection = None
        try:
            connection = get_connection()
            batch_count = connection.execute(
                "SELECT COUNT(*) FROM import_batches"
            ).fetchone()[0]
            record_count = connection.execute(
                "SELECT COUNT(*) FROM billing_records"
            ).fetchone()[0]
            issue_count = connection.execute(
                "SELECT COUNT(*) FROM import_issues"
            ).fetchone()[0]
        finally:
            if connection:
                connection.close()

        if not batch_count:
            QMessageBox.information(
                self, "No Billing Imports", "There are no PDF billing imports to clear."
            )
            return

        confirmation = QMessageBox.question(
            self,
            "Clear All Billing Imports",
            "Permanently delete ALL PDF billing import data?\n\n"
            f"Billing batches: {batch_count:,}\n"
            f"Billing records: {record_count:,}\n"
            f"Import issues: {issue_count:,}\n\n"
            "This removes the PDF import history, telephone expenditure records, "
            "invoice totals, extraction issues and preview-correction audit entries.\n\n"
            "It preserves employees, departments, telephone numbers, assignments, "
            "allowance limits and employee roster history. A summary deletion audit "
            "entry will remain. This action cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmation != QMessageBox.StandardButton.Yes:
            return

        typed_value, accepted = QInputDialog.getText(
            self,
            "Confirm Permanent Deletion",
            "Type DELETE ALL to remove every PDF billing import:"
        )
        if not accepted or typed_value.strip() != "DELETE ALL":
            QMessageBox.information(
                self,
                "Deletion Cancelled",
                "The confirmation text did not match. No billing data was deleted."
            )
            return

        connection = None
        try:
            connection = get_connection()
            connection.execute("BEGIN IMMEDIATE")

            # Recount and capture a concise list of batches after taking the lock.
            batches = connection.execute("""
                SELECT
                    ib.import_batch_id,
                    ib.source_file,
                    ib.import_status,
                    ib.invoice_grand_total_pesewas,
                    bp.period_month,
                    ib.imported_at
                FROM import_batches ib
                JOIN billing_periods bp ON bp.period_id = ib.period_id
                ORDER BY ib.import_batch_id
            """).fetchall()
            current_record_count = connection.execute(
                "SELECT COUNT(*) FROM billing_records"
            ).fetchone()[0]
            current_issue_count = connection.execute(
                "SELECT COUNT(*) FROM import_issues"
            ).fetchone()[0]

            if not batches:
                connection.rollback()
                self._refresh_after_billing_import_deletion()
                return

            insert_audit_event(
                connection,
                "IMPORT_BATCH",
                "ALL",
                "ALL_DELETED",
                old_values={
                    "billing_batches_deleted": len(batches),
                    "billing_records_deleted": current_record_count,
                    "import_issues_deleted": current_issue_count,
                    "batches": [
                        {
                            "import_batch_id": row["import_batch_id"],
                            "source_file": row["source_file"],
                            "billing_month": row["period_month"],
                            "import_status": row["import_status"],
                            "invoice_grand_total_pesewas": row["invoice_grand_total_pesewas"],
                            "imported_at": row["imported_at"],
                        }
                        for row in batches
                    ],
                },
                reason="All PDF billing imports and their dependent billing data cleared from Import History.",
                changed_by="APPLICATION_USER",
            )

            connection.execute("""
                DELETE FROM audit_log
                WHERE entity_type = 'BILLING_RECORD'
                  AND entity_id IN (
                      SELECT CAST(billing_record_id AS TEXT)
                      FROM billing_records
                  )
            """)
            connection.execute("DELETE FROM import_issues")
            connection.execute("DELETE FROM billing_records")
            connection.execute("DELETE FROM import_batches")
            connection.execute("DELETE FROM billing_periods")

            connection.commit()
            self.selected_billing_period_id = None
            self._refresh_after_billing_import_deletion()
            QMessageBox.information(
                self,
                "Billing Imports Cleared",
                f"Deleted {len(batches):,} billing batches, "
                f"{current_record_count:,} billing records and "
                f"{current_issue_count:,} import issues.\n\n"
                "Employee, telephone and assignment data were preserved."
            )

        except Exception as exc:
            if connection:
                connection.rollback()
            QMessageBox.critical(
                self,
                "Clear Billing Imports Error",
                f"No billing data was cleared because the operation failed.\n\n{exc}"
            )
        finally:
            if connection:
                connection.close()

    def load_selected_import_details(self):
        """Display issues and record-status information for a selected batch."""

        selected_row = self.history_table.currentRow()
        if hasattr(self, "delete_selected_import_button"):
            self.delete_selected_import_button.setEnabled(selected_row >= 0)
        if selected_row < 0:
            self.history_details_label.setText(
                "Select an import above to view its details."
            )
            self.history_issues_table.setRowCount(0)
            return

        selected_item = self.history_table.item(selected_row, 0)
        batch_id = (
            selected_item.data(Qt.ItemDataRole.UserRole)
            if selected_item is not None else None
        )

        if batch_id is None:
            return

        connection = None

        try:
            connection = get_connection()

            batch = connection.execute("""
                SELECT
                    ib.import_batch_id,
                    ib.source_file,
                    ib.import_status,
                    ib.imported_at,
                    ib.invoice_grand_total_pesewas,
                    bp.period_month
                FROM import_batches ib
                JOIN billing_periods bp
                    ON bp.period_id = ib.period_id
                WHERE ib.import_batch_id = ?
            """, (batch_id,)).fetchone()

            if batch is None:
                self.history_details_label.setText(
                    "The selected import could not be found."
                )
                return

            record_statuses = connection.execute("""
                SELECT
                    record_status,
                    COUNT(*) AS record_count
                FROM billing_records
                WHERE import_batch_id = ?
                GROUP BY record_status
                ORDER BY record_status
            """, (batch_id,)).fetchall()

            issues = connection.execute("""
                SELECT
                    issue_type,
                    source_page,
                    details,
                    created_at
                FROM import_issues
                WHERE import_batch_id = ?
                ORDER BY
                    source_page,
                    issue_id
            """, (batch_id,)).fetchall()

            status_summary = ", ".join(
                f"{row['record_status']}: {row['record_count']}"
                for row in record_statuses
            ) or "No billing records"

            invoice_total = batch["invoice_grand_total_pesewas"]

            invoice_display = (
                f"GHS {invoice_total / 100:,.2f}"
                if invoice_total is not None
                else "Unavailable"
            )

            self.history_details_label.setText(
                f"Batch ID: {batch['import_batch_id']}    |    "
                f"Billing Month: {batch['period_month']}    |    "
                f"Status: {batch['import_status']}\n"
                f"Source File: {batch['source_file']}\n"
                f"Invoice Grand Total: {invoice_display}    |    "
                f"Imported At: {batch['imported_at']}\n"
                f"Record Status Breakdown: {status_summary}"
            )

            self.history_issues_table.setRowCount(0)

            for issue in issues:
                row = self.history_issues_table.rowCount()
                self.history_issues_table.insertRow(row)

                values = [
                    issue["issue_type"],
                    (
                        issue["source_page"]
                        if issue["source_page"] is not None
                        else "N/A"
                    ),
                    issue["details"],
                    issue["created_at"]
                ]

                for column, value in enumerate(values):
                    self.history_issues_table.setItem(
                        row,
                        column,
                        QTableWidgetItem(str(value))
                    )

            if not issues:
                self.history_details_label.setText(
                    self.history_details_label.text()
                    + "\n\nNo import issues were recorded for this batch."
                )

            self.history_issues_table.resizeRowsToContents()

        except Exception as exc:
            QMessageBox.critical(
                self,
                "Import Detail Error",
                f"Could not load the selected import details:\n{exc}"
            )

        finally:
            if connection:
                connection.close()

    # ========================================================
    # NAVIGATION
    # ========================================================

    def show_page(self, name):
        if name not in self.pages:
            return

        self.stack.setCurrentWidget(self.pages[name])
        self.page_title.setText(name)

        descriptions = {
            "Dashboard":
                "Overview of telephone expenditure and allowances.",

            "Bill Imports":
                "Import and validate monthly telephone bills.",

            "Employees":
                "Manage employee details, nationality and employment status.",

            "Telephone Number Inventory":
                "Register, classify, assign and track all company telephone numbers.",

            "Telephone Assignments":
                "Manage employee telephone assignments and limits.",

            "Allowance Reports":
                "Review and export monthly allowance reports.",

            "Import History":
                "Review previous billing imports and processing issues.",
        }

        self.page_subtitle.setText(descriptions.get(name, ""))

        if name == "Dashboard":
            self.refresh_dashboard()

        elif name == "Telephone Number Inventory":
            self.load_telephone_inventory()

        elif name == "Telephone Assignments":
            self.load_telephone_assignments()

        elif name == "Employees":
            self.load_employees()

        elif name == "Allowance Reports":
            self.load_report_months()

        elif name == "Import History":
            self.load_import_history()

        for page_name, button in self.navigation_buttons.items():
            button.setProperty("active", page_name == name)
            button.style().unpolish(button)
            button.style().polish(button)


# ============================================================
# APPLICATION STYLING
# ============================================================

def apply_styles(app):
    """Apply the application's shared visual system."""
    app.setStyle("Fusion")
    app.setStyleSheet("""
        /* ----------------------------------------------------
           GLOBAL SURFACES / TYPE
           ---------------------------------------------------- */
        QWidget {
            font-family: "Segoe UI";
            font-size: 12px;
            color: #182235;
        }

        QMainWindow,
        QWidget#applicationRoot,
        QWidget#workspace {
            background-color: #F3F6FB;
        }

        QWidget#workspace {
            background-color: #F3F6FB;
        }

        QFrame#workspaceHeader {
            background-color: #FFFFFF;
            border: 1px solid #E3E9F2;
            border-radius: 15px;
        }

        QFrame#headerAccent {
            background-color: #4169F5;
            border: none;
            border-radius: 2px;
        }

        QLabel#pageTitle {
            color: #121C2F;
            font-size: 26px;
            font-weight: 750;
        }

        QLabel#mutedText {
            color: #758198;
            font-size: 11px;
        }

        QLabel#workspaceStatus {
            color: #2656B8;
            background-color: #EDF3FF;
            border: 1px solid #DCE7FF;
            border-radius: 12px;
            padding: 7px 12px;
            font-size: 9px;
            font-weight: 800;
        }

        QLabel#sectionTitle {
            color: #17233A;
            font-size: 17px;
            font-weight: 750;
            padding-top: 3px;
            padding-bottom: 3px;
        }

        QLabel#warningText {
            color: #9A5700;
            background-color: #FFF5E5;
            border: 1px solid #F4D8A8;
            border-radius: 8px;
            padding: 8px 11px;
            font-size: 11px;
            font-weight: 600;
        }

        QLabel#statValue {
            color: #121C2F;
            font-size: 27px;
            font-weight: 800;
        }

        /* ----------------------------------------------------
           SIDEBAR / NAVIGATION
           ---------------------------------------------------- */
        QFrame#sidebar {
            background-color: #111A2B;
            border: none;
            border-right: 1px solid #202B3E;
        }

        QLabel#brand {
            color: #FFFFFF;
            font-size: 20px;
            font-weight: 850;
            padding: 2px 7px;
        }

        QLabel#brandCaption {
            color: #8FA1BC;
            font-size: 9px;
            font-weight: 750;
            letter-spacing: 1.4px;
            padding-left: 8px;
        }

        QLabel#sidebarSection {
            color: #71829E;
            font-size: 9px;
            font-weight: 800;
            letter-spacing: 1.2px;
            padding: 8px 11px 6px 11px;
        }

        QLabel#sidebarFooter {
            color: #71829E;
            font-size: 8px;
            font-weight: 700;
            letter-spacing: 0.7px;
            padding: 11px 5px 2px 5px;
        }

        QFrame#sidebarRule {
            background-color: #29364B;
            border: none;
        }

        QPushButton#navButton {
            color: #B7C3D5;
            background-color: transparent;
            border: 1px solid transparent;
            border-left: 3px solid transparent;
            border-radius: 9px;
            text-align: left;
            padding: 10px 11px;
            min-height: 22px;
            font-size: 11px;
            font-weight: 600;
        }

        QPushButton#navButton:hover {
            color: #FFFFFF;
            background-color: #202D43;
            border-color: #293A55;
        }

        QPushButton#navButton[active="true"] {
            color: #FFFFFF;
            background-color: #263B62;
            border: 1px solid #344F7D;
            border-left: 3px solid #7D9BFF;
            font-weight: 750;
        }

        QPushButton#navButton:focus {
            border: 1px solid #91A9F8;
            border-left: 3px solid #91A9F8;
        }

        /* ----------------------------------------------------
           BUTTONS: SECONDARY, PRIMARY AND DESTRUCTIVE
           ---------------------------------------------------- */
        QPushButton {
            color: #26344B;
            background-color: #FFFFFF;
            border: 1px solid #D5DEEA;
            border-radius: 9px;
            padding: 9px 14px;
            min-height: 20px;
            font-size: 11px;
            font-weight: 650;
        }

        QPushButton:hover {
            color: #173A87;
            background-color: #F1F5FF;
            border: 1px solid #AFC2F6;
        }

        QPushButton:pressed {
            color: #143274;
            background-color: #E4ECFF;
            border: 1px solid #8EA8EF;
        }

        QPushButton:focus {
            border: 2px solid #6D8CF5;
        }

        QPushButton:disabled {
            color: #9AA5B5;
            background-color: #F0F2F6;
            border: 1px solid #E1E6EE;
        }

        QPushButton#actionButton {
            color: #FFFFFF;
            background-color: #315CEB;
            border: 1px solid #315CEB;
            border-radius: 9px;
            padding: 10px 16px;
            min-height: 20px;
            font-size: 11px;
            font-weight: 750;
        }

        QPushButton#actionButton:hover {
            color: #FFFFFF;
            background-color: #244BD0;
            border-color: #244BD0;
        }

        QPushButton#actionButton:pressed {
            background-color: #1E3FAF;
            border-color: #1E3FAF;
        }

        QPushButton#actionButton:disabled {
            color: #E2E8F5;
            background-color: #9BADEB;
            border-color: #9BADEB;
        }

        QPushButton#dangerButton {
            color: #FFFFFF;
            background-color: #C93636;
            border: 1px solid #C93636;
            border-radius: 9px;
            padding: 10px 15px;
            min-height: 20px;
            font-weight: 750;
        }

        QPushButton#dangerButton:hover {
            color: #FFFFFF;
            background-color: #A9252B;
            border-color: #A9252B;
        }

        QPushButton#dangerButton:pressed {
            background-color: #861E25;
            border-color: #861E25;
        }

        QPushButton#dangerButton:disabled {
            color: #F7E3E3;
            background-color: #DDA0A2;
            border-color: #DDA0A2;
        }

        /* ----------------------------------------------------
           INPUTS / FILTERS
           ---------------------------------------------------- */
        QLineEdit,
        QToolButton#menuSelect {
            color: #1D2A40;
            background-color: #FFFFFF;
            border: 1px solid #D9E1EC;
            border-radius: 9px;
            padding: 9px 12px;
            min-height: 21px;
            text-align: left;
            selection-background-color: #DCE7FF;
            selection-color: #172B55;
        }

        QLineEdit:hover,
        QToolButton#menuSelect:hover {
            border: 1px solid #9FB3D2;
            background-color: #FBFCFF;
        }

        QLineEdit:focus,
        QToolButton#menuSelect:focus {
            border: 2px solid #6D8CF5;
            padding: 8px 11px;
        }

        QLineEdit:disabled,
        QToolButton#menuSelect:disabled {
            color: #9AA5B5;
            background-color: #F0F2F6;
        }

        QMenu#menuSelectPopup {
            color: #1D2A40;
            background-color: #FFFFFF;
            border: 1px solid #D5DEEA;
            border-radius: 10px;
            padding: 6px;
        }

        QMenu#menuSelectPopup::item {
            min-height: 30px;
            padding: 8px 28px 8px 12px;
            border-radius: 6px;
            color: #1D2A40;
            background-color: transparent;
        }

        QMenu#menuSelectPopup::item:selected {
            color: #173A87;
            background-color: #E8EFFF;
            font-weight: 600;
        }

        QMenu#menuSelectPopup::item:disabled {
            color: #A0AABA;
            background-color: #F7F8FA;
        }

        QMenu#menuSelectPopup::separator {
            height: 1px;
            background: #E7ECF3;
            margin: 5px 8px;
        }

        QCheckBox {
            color: #34435B;
            spacing: 8px;
            font-size: 11px;
        }

        QCheckBox::indicator {
            width: 16px;
            height: 16px;
            border: 1px solid #BAC6D8;
            border-radius: 4px;
            background-color: #FFFFFF;
        }

        QCheckBox::indicator:hover {
            border: 1px solid #5577E8;
        }

        QCheckBox::indicator:checked {
            background-color: #315CEB;
            border: 1px solid #315CEB;
        }

        QCheckBox::indicator:disabled {
            background-color: #E9EDF3;
            border: 1px solid #D3DAE5;
        }

        /* ----------------------------------------------------
           SUMMARY SURFACES / TABLES
           ---------------------------------------------------- */
        QFrame#statCard,
        QLabel#statCard {
            color: #182235;
            background-color: #FFFFFF;
            border: 1px solid #E1E8F1;
            border-top: 3px solid #315CEB;
            border-radius: 12px;
        }

        QTableWidget {
            color: #26344B;
            background-color: #FFFFFF;
            alternate-background-color: #F8FAFD;
            border: 1px solid #E0E7F0;
            border-radius: 12px;
            gridline-color: #EDF1F6;
            selection-background-color: #E5EDFF;
            selection-color: #183A86;
            outline: 0;
        }

        QTableWidget::item {
            padding: 8px 9px;
            border-bottom: 1px solid #F0F3F7;
        }

        QTableWidget::item:hover {
            background-color: #F3F6FC;
        }

        QTableWidget::item:selected {
            color: #173A87;
            background-color: #E5EDFF;
        }

        QHeaderView {
            background-color: #F7F9FC;
        }

        QHeaderView::section {
            color: #66758D;
            background-color: #F7F9FC;
            border: none;
            border-bottom: 1px solid #DFE6F0;
            padding: 11px 8px;
            min-height: 18px;
            font-size: 9px;
            font-weight: 800;
        }

        QTableCornerButton::section {
            background-color: #F7F9FC;
            border: none;
            border-bottom: 1px solid #DFE6F0;
        }

        /* ----------------------------------------------------
           PROGRESS / DIALOGS / SCROLLING
           ---------------------------------------------------- */
        QProgressBar {
            color: #24417F;
            background-color: #E7ECF4;
            border: none;
            border-radius: 6px;
            height: 12px;
            text-align: center;
            font-size: 9px;
            font-weight: 700;
        }

        QProgressBar::chunk {
            background-color: #315CEB;
            border-radius: 6px;
        }

        QDialog {
            background-color: #F7F9FC;
        }

        QMessageBox {
            background-color: #FFFFFF;
        }

        QScrollArea {
            border: none;
            background-color: #F3F6FB;
        }

        QScrollBar:vertical {
            background-color: #EDF1F6;
            width: 11px;
            margin: 2px;
            border-radius: 5px;
        }

        QScrollBar::handle:vertical {
            background-color: #B8C3D3;
            min-height: 34px;
            border-radius: 5px;
        }

        QScrollBar::handle:vertical:hover {
            background-color: #8C9BB1;
        }

        QScrollBar::add-line:vertical,
        QScrollBar::sub-line:vertical {
            height: 0;
        }

        QScrollBar:horizontal {
            background-color: #EDF1F6;
            height: 11px;
            margin: 2px;
            border-radius: 5px;
        }

        QScrollBar::handle:horizontal {
            background-color: #B8C3D3;
            min-width: 34px;
            border-radius: 5px;
        }

        QScrollBar::handle:horizontal:hover {
            background-color: #8C9BB1;
        }

        QScrollBar::add-line:horizontal,
        QScrollBar::sub-line:horizontal {
            width: 0;
        }

        QToolTip {
            color: #FFFFFF;
            background-color: #17243A;
            border: 1px solid #33445F;
            border-radius: 6px;
            padding: 6px 8px;
            font-size: 10px;
        }
    """)


# ============================================================
# APPLICATION ENTRY POINT
# ============================================================

def main():
    from pathlib import Path

    # The installer directory is program-only. The live database stays in
    # LocalAppData across upgrades, while the roster template is copied there
    # only when it does not already exist.
    if getattr(sys, "frozen", False):
        import shutil

        resource_dir = Path(sys._MEIPASS)
        migrate_legacy_database()
        # The initializer is idempotent and applies any pending schema
        # migrations while retaining existing rows.
        create_database()

        source_roster = resource_dir / "imports" / "employee_telephone_register.xlsx"
        roster_copy = DATABASE_PATH.parent.parent / "imports" / "employee_telephone_register.xlsx"
        if source_roster.exists() and not roster_copy.exists():
            roster_copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_roster, roster_copy)

    app = QApplication(sys.argv)
    apply_styles(app)

    from PySide6.QtGui import QIcon

    if getattr(sys, "frozen", False):
        BASE_DIR = Path(sys._MEIPASS)
    else:
        BASE_DIR = Path(__file__).resolve().parent
    ICON_PATH = BASE_DIR / "assets" / "nex.ico"

    app.setWindowIcon(QIcon(str(ICON_PATH)))

    window = TelephoneAllowanceApp()
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
