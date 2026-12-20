"""Excel roster upload, validation, editable preview and transactional import.

Workbook format:
  - Instructions
  - Employees: Employee Name, Department, Nationality
  - Telephone Assignments: Employee Name, Department, Telephone Number,
    Limit Type, Monthly Limit (GHS), Effective Month

No email address or invitation workflow is included.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from database.database import get_connection, insert_audit_event
from modules.allowance_limits import (
    add_assignment_limit_change,
    ensure_limit_history_table,
    get_effective_assignment_limit,
    next_billing_month,
    normalize_limit,
    validate_effective_month,
)
from modules.billing_import import money_to_pesewas
from modules.nationality_utils import classify_nationality
from modules.phone_utils import normalize_phone_number


MAX_ROSTER_ROWS = 5000
EMPLOYEE_HEADERS = ["Employee Name", "Department", "Nationality"]
ASSIGNMENT_HEADERS = [
    "Employee Name", "Department", "Telephone Number", "Limit Type",
    "Monthly Limit (GHS)", "Effective Month",
]


def _key(value: Any) -> str:
    value = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(value.strip().casefold().split())


def _display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (date,)):
        return value.strftime("%Y-%m")
    # openpyxl may return datetime for Excel date-formatted cells.
    if hasattr(value, "strftime") and value.__class__.__name__ == "datetime":
        return value.strftime("%Y-%m")
    return str(value).strip()


def _sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _month_start(month: str) -> str:
    month = validate_effective_month(month)
    return month + "-01"


def _default_limit_from_row(limit_type_value, amount_value):
    raw_type = _display(limit_type_value).upper().replace(" ", "_")
    aliases = {
        "FIXED": "FIXED", "FIXED_LIMIT": "FIXED",
        "UNLIMITED": "UNLIMITED", "NO_LIMIT": "UNLIMITED",
        "REVIEW_REQUIRED": "REVIEW_REQUIRED", "REQUIRES_REVIEW": "REVIEW_REQUIRED",
        "REVIEW": "REVIEW_REQUIRED",
    }
    raw_type = aliases.get(raw_type, raw_type)
    amount_pesewas = None
    if amount_value not in (None, ""):
        amount_pesewas = money_to_pesewas(amount_value)
        if amount_pesewas < 0:
            raise ValueError("Monthly limit cannot be negative.")
    if not raw_type:
        if amount_pesewas == 0:
            raw_type = "UNLIMITED"
        elif amount_pesewas is not None:
            raw_type = "FIXED"
        else:
            raw_type = "REVIEW_REQUIRED"
    if raw_type == "FIXED" and amount_pesewas is None:
        raise ValueError("A Fixed limit requires Monthly Limit (GHS).")
    if raw_type in {"UNLIMITED", "REVIEW_REQUIRED"} and amount_pesewas not in (None, 0):
        raise ValueError(f"{raw_type.replace('_', ' ').title()} must not have a monetary amount.")
    return normalize_limit(raw_type, amount_pesewas)


def create_roster_template(output_path: str | Path) -> Path:
    """Create the official three-sheet roster template."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    instructions = wb.active
    instructions.title = "Instructions"
    instructions.append(["EMPLOYEE ROSTER IMPORT TEMPLATE"])
    instructions.append(["Complete the Employees and Telephone Assignments sheets."])
    instructions.append(["Do not rename the worksheets or the column headings."])
    instructions.append(["One row per employee on Employees. Do not repeat employees there."])
    instructions.append(["One row per telephone number on Telephone Assignments. An employee may have multiple numbers."])
    instructions.append(["Telephone numbers must be stored as text and must retain the leading zero."])
    instructions.append(["Department must match an existing department in the application."])
    instructions.append(["Nationality may be blank; the application will suggest a value from the name."])
    instructions.append(["Limit Type: FIXED, UNLIMITED or REVIEW_REQUIRED."])
    instructions.append(["For FIXED, enter Monthly Limit (GHS). GHS 0.00 is treated as UNLIMITED."])
    instructions.append(["Effective Month is optional and must use YYYY-MM. Blank defaults to next billing month."])
    instructions.append(["Numbers not in inventory will be added as UNKNOWN and require explicit confirmation before assignment."])
    instructions.append(["Inactive, Suspended and Retired numbers cannot be assigned."])
    instructions.column_dimensions["A"].width = 115
    instructions["A1"].font = Font(bold=True, size=16, color="FFFFFF")
    instructions["A1"].fill = PatternFill("solid", fgColor="1F4E78")
    for cell in instructions["A"]:
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    instructions.row_dimensions[1].height = 28

    employees = wb.create_sheet("Employees")
    employees.append(EMPLOYEE_HEADERS)
    assignments = wb.create_sheet("Telephone Assignments")
    assignments.append(ASSIGNMENT_HEADERS)

    for ws, headers in ((employees, EMPLOYEE_HEADERS), (assignments, ASSIGNMENT_HEADERS)):
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{chr(64 + len(headers))}1"
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E78")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[1].height = 30

    for col, width in {"A": 30, "B": 28, "C": 18}.items():
        employees.column_dimensions[col].width = width
    for col, width in {"A": 30, "B": 28, "C": 20, "D": 22, "E": 22, "F": 18}.items():
        assignments.column_dimensions[col].width = width
    for row_number in range(2, MAX_ROSTER_ROWS + 2):
        assignments.cell(row=row_number, column=3).number_format = "@"

    nationality_validation = DataValidation(type="list", formula1='"CHINESE,GHANAIAN,OTHER,UNKNOWN"', allow_blank=True)
    employees.add_data_validation(nationality_validation)
    nationality_validation.add("C2:C5001")
    limit_validation = DataValidation(type="list", formula1='"FIXED,UNLIMITED,REVIEW_REQUIRED"', allow_blank=True)
    assignments.add_data_validation(limit_validation)
    limit_validation.add("D2:D5001")

    wb.save(output_path)
    return output_path


def read_roster_workbook(path: str | Path, default_month: str | None = None) -> dict:
    """Read the workbook into editable employee and assignment dictionaries."""
    path = Path(path)
    if path.suffix.lower() != ".xlsx":
        raise ValueError("Only .xlsx workbooks are supported. Download the official template.")
    if not path.is_file():
        raise FileNotFoundError(path)
    if path.stat().st_size > 15 * 1024 * 1024:
        raise ValueError("The workbook is larger than the 15 MB upload limit.")

    default_month = validate_effective_month(default_month or next_billing_month())
    try:
        wb = load_workbook(path, data_only=False, read_only=True)
    except Exception as exc:
        raise ValueError(f"The workbook could not be opened: {exc}") from exc

    required_sheets = {"Employees", "Telephone Assignments"}
    missing = required_sheets.difference(wb.sheetnames)
    if missing:
        raise ValueError("Missing worksheet(s): " + ", ".join(sorted(missing)))

    def load_rows(sheet_name, required_headers):
        ws = wb[sheet_name]
        if ws.max_row > MAX_ROSTER_ROWS + 1:
            raise ValueError(f"{sheet_name} exceeds the {MAX_ROSTER_ROWS:,}-row limit.")
        iterator = ws.iter_rows(values_only=False)
        first = next(iterator, None)
        if not first:
            raise ValueError(f"The {sheet_name} worksheet is empty.")
        headers = {_key(cell.value): index for index, cell in enumerate(first) if cell.value is not None}
        missing_headers = [header for header in required_headers if _key(header) not in headers]
        if missing_headers:
            raise ValueError(
                f"{sheet_name} is missing required column(s): {', '.join(missing_headers)}. "
                "Use the official template."
            )
        rows = []
        for excel_row, cells in enumerate(iterator, start=2):
            values = {}
            all_empty = True
            for header in required_headers:
                index = headers[_key(header)]
                cell = cells[index] if index < len(cells) else None
                value = cell.value if cell else None
                if cell and cell.data_type == "f":
                    raise ValueError(f"{sheet_name} row {excel_row}: formulas are not allowed in input fields.")
                values[header] = value
                if value not in (None, ""):
                    all_empty = False
            if all_empty:
                continue
            values["_source_row"] = excel_row
            rows.append(values)
        return rows

    try:
        employee_raw = load_rows("Employees", EMPLOYEE_HEADERS[:2])
        # Nationality is optional in the employee sheet.
        try:
            employee_raw = load_rows("Employees", EMPLOYEE_HEADERS)
        except ValueError as exc:
            if "Nationality" not in str(exc):
                raise
            employee_raw = load_rows("Employees", EMPLOYEE_HEADERS[:2])
            for row in employee_raw:
                row["Nationality"] = None

        # Effective Month is optional; blank cells default to the next billing month.
        try:
            assignment_raw = load_rows("Telephone Assignments", ASSIGNMENT_HEADERS)
        except ValueError as exc:
            if "Effective Month" not in str(exc):
                raise
            assignment_raw = load_rows("Telephone Assignments", ASSIGNMENT_HEADERS[:5])
            for row in assignment_raw:
                row["Effective Month"] = None
    finally:
        wb.close()

    if not employee_raw and not assignment_raw:
        raise ValueError("The workbook contains no employee or telephone assignment rows.")

    employees = []
    for raw in employee_raw:
        name = _display(raw.get("Employee Name"))
        department = _display(raw.get("Department"))
        raw_nationality = _display(raw.get("Nationality")).upper()
        nationality = raw_nationality or classify_nationality(name)
        employees.append({
            "source_row": raw["_source_row"],
            "full_name": name,
            "department": department,
            "nationality": nationality,
            "original": {
                "full_name": name,
                "department": department,
                "nationality": raw_nationality,
            },
            "validation": "NOT VALIDATED",
            "errors": [],
            "warnings": [],
            "employee_id": None,
            "is_new": False,
            "match_decision": "",
            "match_candidates": [],
        })

    assignments = []
    for raw in assignment_raw:
        amount_value = raw.get("Monthly Limit (GHS)")
        assignments.append({
            "source_row": raw["_source_row"],
            "employee_name": _display(raw.get("Employee Name")),
            "department": _display(raw.get("Department")),
            "telephone_number": _display(raw.get("Telephone Number")),
            "limit_type_input": _display(raw.get("Limit Type")),
            "limit_amount_input": amount_value,
            "effective_month": _display(raw.get("Effective Month")) or default_month,
            "original": {
                "employee_name": _display(raw.get("Employee Name")),
                "department": _display(raw.get("Department")),
                "telephone_number": _display(raw.get("Telephone Number")),
                "limit_type": _display(raw.get("Limit Type")),
                "monthly_limit": amount_value,
                "effective_month": _display(raw.get("Effective Month")) or default_month,
            },
            "validation": "NOT VALIDATED",
            "errors": [],
            "warnings": [],
            "resolved_employee_id": None,
            "resolved_employee_key": None,
            "normalized_phone": None,
            "limit_type": None,
            "monthly_limit_pesewas": None,
            "operation": None,
            "unknown_confirmation_required": False,
        })

    return {
        "source_path": str(path.resolve()),
        "source_filename": path.name,
        "file_hash": _sha256(path),
        "default_effective_month": default_month,
        "employees": employees,
        "assignments": assignments,
        "unknown_assignment_count": 0,
        "errors": [],
        "warnings": [],
    }


def _database_snapshot(connection):
    departments = connection.execute(
        "SELECT department_id, department_name FROM departments"
    ).fetchall()
    employees = connection.execute(
        """SELECT e.employee_id, e.full_name, e.department_id, e.nationality,
                  e.is_active, d.department_name
           FROM employees e LEFT JOIN departments d ON d.department_id=e.department_id"""
    ).fetchall()
    numbers = connection.execute(
        "SELECT telephone_number, service_status FROM telephone_numbers"
    ).fetchall()
    current_assignments = connection.execute(
        """SELECT ta.assignment_id, ta.telephone_number, ta.employee_id,
                  ta.limit_type, ta.monthly_limit_pesewas
           FROM telephone_assignments ta WHERE ta.assigned_to IS NULL"""
    ).fetchall()
    return {
        "departments": {_key(row["department_name"]): dict(row) for row in departments},
        "employees_by_key": {},
        "employees_by_id": {row["employee_id"]: dict(row) for row in employees},
        "numbers": {row["telephone_number"]: dict(row) for row in numbers},
        "current_assignments": {row["telephone_number"]: dict(row) for row in current_assignments},
        "all_employees": [dict(row) for row in employees],
    }


def validate_roster(data: dict, connection=None) -> dict:
    """Validate employee and assignment rows against one database snapshot."""
    close_connection = connection is None
    connection = connection or get_connection()
    try:
        snapshot = _database_snapshot(connection)
        for employee in data["employees"]:
            employee["errors"] = []
            employee["warnings"] = []
            employee["employee_id"] = None
            employee["is_new"] = False
            employee["match_candidates"] = []

        roster_keys = {}
        employee_by_source_row = {row["source_row"]: row for row in data["employees"]}
        for index, employee in enumerate(data["employees"]):
            name = _display(employee.get("full_name"))
            department = _display(employee.get("department"))
            if not name:
                employee["errors"].append("Employee Name is required.")
            if not department:
                employee["errors"].append("Department is required.")
            department_row = snapshot["departments"].get(_key(department)) if department else None
            if department and department_row is None:
                employee["errors"].append(f"Department '{department}' does not exist. Map it to an existing department.")

            nationality = _display(employee.get("nationality")).upper()
            if not nationality:
                nationality = classify_nationality(name)
                employee["nationality"] = nationality
            elif nationality not in {"CHINESE", "GHANAIAN", "OTHER", "UNKNOWN"}:
                employee["errors"].append("Nationality must be CHINESE, GHANAIAN, OTHER or UNKNOWN.")

            employee_key = (_key(name), _key(department))
            employee["_employee_key"] = employee_key
            if name and department:
                if employee_key in roster_keys:
                    employee["errors"].append(
                        f"Duplicate employee in this workbook (also row {roster_keys[employee_key]})."
                    )
                    prior_row = employee_by_source_row.get(roster_keys[employee_key])
                    if prior_row is not None:
                        prior_row["errors"].append(
                            f"Duplicate employee in this workbook (also row {employee['source_row']})."
                        )
                else:
                    roster_keys[employee_key] = employee["source_row"]

            if department_row and name:
                db_matches = [
                    item for item in snapshot["all_employees"]
                    if _key(item["full_name"]) == _key(name)
                    and item["department_id"] == department_row["department_id"]
                ]
                if len(db_matches) > 1:
                    employee["errors"].append("More than one existing employee matches this name and department. Resolve the duplicate records first.")
                elif len(db_matches) == 1:
                    existing_employee = db_matches[0]
                    employee["employee_id"] = existing_employee["employee_id"]
                    employee["match_decision"] = f"EXISTING:{existing_employee['employee_id']}"
                    employee["is_new"] = False
                    stored_nationality = existing_employee["nationality"] or "UNKNOWN"
                    if nationality != stored_nationality:
                        employee["warnings"].append(
                            f"Roster nationality ({nationality}) differs from the existing record ({stored_nationality}); the existing value will be retained."
                        )
                        employee["nationality"] = stored_nationality
                    employee["full_name"] = existing_employee["full_name"]
                    employee["department"] = existing_employee["department_name"] or department
                    employee["warnings"].append("Existing employee matched by exact name and department; existing history will be retained.")
                    if not existing_employee["is_active"]:
                        employee["warnings"].append("The matched employee is inactive; telephone assignment is not allowed.")
                else:
                    same_name_candidates = [
                        item for item in snapshot["all_employees"]
                        if _key(item["full_name"]) == _key(name)
                    ]
                    employee["match_candidates"] = same_name_candidates
                    decision = str(employee.get("match_decision") or "").strip()
                    if decision.startswith("EXISTING:"):
                        try:
                            selected_id = int(decision.split(":", 1)[1])
                        except ValueError:
                            selected_id = None
                        selected = next((item for item in same_name_candidates if item["employee_id"] == selected_id), None)
                        if selected is not None:
                            employee["employee_id"] = selected["employee_id"]
                            employee["is_new"] = False
                            employee["warnings"].append(
                                f"Confirmed existing employee #{selected['employee_id']} ({selected['department_name']}); department will be updated to '{department}' if different."
                            )
                            stored_nationality = selected["nationality"] or "UNKNOWN"
                            if nationality != stored_nationality:
                                employee["warnings"].append(
                                    f"Roster nationality ({nationality}) differs from the existing record ({stored_nationality}); the existing value will be retained."
                                )
                                employee["nationality"] = stored_nationality
                            if not selected["is_active"]:
                                employee["warnings"].append("The matched employee is inactive; telephone assignment is not allowed.")
                        else:
                            employee["errors"].append("The selected existing employee is no longer a valid match. Review the match decision.")
                    elif decision == "CREATE_NEW":
                        employee["is_new"] = True
                        if same_name_candidates:
                            employee["warnings"].append("You explicitly chose to create a separate employee despite an existing employee with the same name.")
                    elif same_name_candidates:
                        employee["errors"].append(
                            "Possible existing employee: the name matches a record in another department. Select the correct existing employee or explicitly choose Create New Employee in Match Decision."
                        )
                    else:
                        employee["is_new"] = True
                        employee["match_decision"] = "CREATE_NEW"

            employee["validation"] = "ERROR" if employee["errors"] else (
                "EXISTING" if not employee["is_new"] else "NEW"
            )

        employee_resolution = {}
        for employee in data["employees"]:
            if employee.get("_employee_key"):
                employee_resolution[employee["_employee_key"]] = employee

        data["unknown_assignment_count"] = 0
        for assignment in data["assignments"]:
            assignment["errors"] = []
            assignment["warnings"] = []
            assignment["resolved_employee_id"] = None
            assignment["resolved_employee_key"] = None
            assignment["normalized_phone"] = None
            assignment["limit_type"] = None
            assignment["monthly_limit_pesewas"] = None
            assignment["operation"] = None
            assignment["unknown_confirmation_required"] = False

            name = _display(assignment.get("employee_name"))
            department = _display(assignment.get("department"))
            employee_key = (_key(name), _key(department))
            employee_row = employee_resolution.get(employee_key)
            if employee_row:
                if employee_row["errors"]:
                    assignment["errors"].append("The referenced employee row has validation errors.")
                else:
                    assignment["resolved_employee_id"] = employee_row["employee_id"]
                    assignment["resolved_employee_key"] = employee_key
                    if employee_row["is_new"]:
                        assignment["resolved_employee_id"] = None
                    elif employee_row["employee_id"] is not None:
                        matched = snapshot["employees_by_id"].get(employee_row["employee_id"])
                        if matched and not matched["is_active"]:
                            assignment["errors"].append("An inactive employee cannot receive a telephone assignment.")
            else:
                department_row = snapshot["departments"].get(_key(department)) if department else None
                db_matches = [
                    item for item in snapshot["all_employees"]
                    if _key(item["full_name"]) == _key(name)
                    and department_row is not None
                    and item["department_id"] == department_row["department_id"]
                ]
                if len(db_matches) == 1:
                    assignment["resolved_employee_id"] = db_matches[0]["employee_id"]
                    assignment["resolved_employee_key"] = employee_key
                    if not db_matches[0]["is_active"]:
                        assignment["errors"].append("An inactive employee cannot receive a telephone assignment.")
                else:
                    assignment["errors"].append("Employee and Department do not match an employee in this roster or the existing Employee Directory.")

            if not department or _key(department) not in snapshot["departments"]:
                assignment["errors"].append(f"Department '{department}' does not exist.")

            try:
                phone = normalize_phone_number(assignment.get("telephone_number"))
                assignment["normalized_phone"] = phone
            except (TypeError, ValueError) as exc:
                assignment["errors"].append(f"Invalid telephone number: {exc}")

            try:
                ltype, amount = _default_limit_from_row(
                    assignment.get("limit_type_input"),
                    assignment.get("limit_amount_input"),
                )
                assignment["limit_type"] = ltype
                assignment["monthly_limit_pesewas"] = amount
            except (TypeError, ValueError, InvalidOperation) as exc:
                assignment["errors"].append(str(exc))

            try:
                assignment["effective_month"] = validate_effective_month(
                    assignment.get("effective_month") or data["default_effective_month"]
                )
            except ValueError as exc:
                assignment["errors"].append(str(exc))

            phone = assignment.get("normalized_phone")
            if phone:
                number = snapshot["numbers"].get(phone)
                current = snapshot["current_assignments"].get(phone)
                if number is None:
                    assignment["unknown_confirmation_required"] = True
                    assignment["warnings"].append("Number is not in the inventory. It will be registered as UNKNOWN and requires confirmation before assignment.")
                elif number["service_status"] == "UNKNOWN" and current is None:
                    assignment["unknown_confirmation_required"] = True
                    assignment["warnings"].append("Number service status is UNKNOWN. Assignment requires confirmation; service status will remain UNKNOWN.")

                if current:
                    same_employee = (
                        assignment.get("resolved_employee_id") is not None
                        and current["employee_id"] == assignment["resolved_employee_id"]
                    )
                    if same_employee:
                        if number and number["service_status"] in {"UNKNOWN", "INACTIVE", "SUSPENDED", "RETIRED"}:
                            assignment["unknown_confirmation_required"] = False
                            assignment["warnings"] = [
                                warning for warning in assignment["warnings"]
                                if "requires confirmation" not in warning.casefold()
                            ]
                            assignment["warnings"].append(
                                f"Service status remains {number['service_status']}; this row changes only the existing allowance limit and does not reactivate or reassign the number."
                            )
                        fallback_type, fallback_amount = current["limit_type"], current["monthly_limit_pesewas"]
                        effective_type, effective_amount, _ = get_effective_assignment_limit(
                            connection,
                            current["assignment_id"],
                            assignment.get("effective_month") or data["default_effective_month"],
                            fallback_type,
                            fallback_amount,
                        )
                        if (effective_type, effective_amount) != (assignment.get("limit_type"), assignment.get("monthly_limit_pesewas")):
                            assignment["operation"] = "LIMIT_CHANGE"
                            assignment["warnings"].append("Number is already assigned to this employee; the new allowance limit will take effect in the selected month.")
                        else:
                            assignment["operation"] = "NO_CHANGE"
                            assignment["warnings"].append("This number is already assigned to this employee with the same limit; no database change is needed.")
                    else:
                        assignment["errors"].append("Number is currently assigned to another employee. End the existing assignment before reassignment.")
                elif phone and number and number["service_status"] in {"ACTIVE", "UNKNOWN"}:
                    assignment["operation"] = "NEW_ASSIGNMENT"
                elif phone and number is None:
                    assignment["operation"] = "NEW_ASSIGNMENT"
                elif phone and number and number["service_status"] in {"INACTIVE", "SUSPENDED", "RETIRED"}:
                    assignment["errors"].append(f"Number is {number['service_status']}; it cannot be assigned to a new employee.")

                if assignment.get("operation") == "NEW_ASSIGNMENT" and assignment.get("effective_month"):
                    overlapping = connection.execute(
                        """SELECT COUNT(*) FROM telephone_assignments
                           WHERE telephone_number = ?
                             AND (assigned_to IS NULL OR date(assigned_to) >= date(?))""",
                        (phone, _month_start(assignment["effective_month"])),
                    ).fetchone()[0]
                    if overlapping:
                        assignment["errors"].append("An existing assignment overlaps the selected effective month.")

        phone_counts = {}
        for assignment in data["assignments"]:
            phone = assignment.get("normalized_phone")
            if phone:
                phone_counts[phone] = phone_counts.get(phone, 0) + 1
        for assignment in data["assignments"]:
            if assignment.get("normalized_phone") and phone_counts.get(assignment["normalized_phone"], 0) > 1:
                assignment["errors"].append("Telephone number is repeated in this workbook. Each number can have only one assignment row.")

        for assignment in data["assignments"]:
            assignment["validation"] = "ERROR" if assignment["errors"] else (
                "WARNING" if assignment["warnings"] else "READY"
            )
            if assignment["unknown_confirmation_required"] and not assignment["errors"]:
                data["unknown_assignment_count"] += 1

        data["error_count"] = sum(len(row["errors"]) for row in data["employees"]) + sum(
            len(row["errors"]) for row in data["assignments"]
        )
        data["warning_count"] = sum(len(row["warnings"]) for row in data["employees"]) + sum(
            len(row["warnings"]) for row in data["assignments"]
        )
        return data
    finally:
        if close_connection:
            connection.close()


def _write_roster_workbook(data: dict, output_path: str | Path, include_validation: bool = False) -> Path:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ins = wb.active
    ins.title = "Instructions"
    instructions = [
        "REVIEWED EMPLOYEE ROSTER",
        "This workbook contains the corrected values from the application preview.",
        "Employees and Telephone Assignments are separate so each employee may have multiple numbers.",
        "Effective Month uses YYYY-MM. Empty values defaulted to the month shown in the application preview.",
        "GHS 0.00 is treated as UNLIMITED.",
        "The workbook export does not import records into the database. Return to the application to confirm import.",
    ]
    for line in instructions:
        ins.append([line])
    ins.column_dimensions["A"].width = 115
    ins["A1"].font = Font(bold=True, size=15, color="FFFFFF")
    ins["A1"].fill = PatternFill("solid", fgColor="1F4E78")

    emp_ws = wb.create_sheet("Employees")
    emp_ws.append(EMPLOYEE_HEADERS)
    for row in data["employees"]:
        emp_ws.append([row["full_name"], row["department"], row["nationality"]])

    ass_ws = wb.create_sheet("Telephone Assignments")
    ass_ws.append(ASSIGNMENT_HEADERS)
    for row in data["assignments"]:
        amount = row.get("monthly_limit_pesewas")
        limit_ghs = amount / 100 if row.get("limit_type") == "FIXED" and amount is not None else None
        ass_ws.append([
            row["employee_name"], row["department"], row.get("normalized_phone") or row["telephone_number"],
            row.get("limit_type") or row["limit_type_input"], limit_ghs,
            row.get("effective_month") or data["default_effective_month"],
        ])

    # Export a third data view that mirrors the read-only Allowance Preview
    # shown in the application. The upload template itself remains simpler;
    # this worksheet is specifically for the administrator's reviewed copy.
    allowance_ws = wb.create_sheet("Allowance Preview")
    allowance_headers = [
        "Employee Name", "Department", "Telephone Number", "Limit Type",
        "Monthly Limit (GHS)", "Effective Month", "Allowance Action",
        "Validation / Notes",
    ]
    allowance_ws.append(allowance_headers)
    for row in data["assignments"]:
        amount = row.get("monthly_limit_pesewas")
        limit_ghs = amount / 100 if row.get("limit_type") == "FIXED" and amount is not None else None
        notes = "; ".join(row.get("errors", []) + row.get("warnings", []))
        allowance_ws.append([
            row.get("employee_name", ""),
            row.get("department", ""),
            row.get("normalized_phone") or row.get("telephone_number", ""),
            row.get("limit_type") or row.get("limit_type_input", ""),
            limit_ghs,
            row.get("effective_month") or data["default_effective_month"],
            row.get("operation") or "NOT READY",
            row.get("validation", "") + (f": {notes}" if notes else ""),
        ])

    for ws in (emp_ws, ass_ws, allowance_ws):
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{chr(64 + ws.max_column)}{max(1, ws.max_row)}"
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E78")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[1].height = 30
    for col, width in {"A": 30, "B": 28, "C": 18}.items():
        emp_ws.column_dimensions[col].width = width
    for col, width in {"A": 30, "B": 28, "C": 20, "D": 22, "E": 22, "F": 18}.items():
        ass_ws.column_dimensions[col].width = width
    allowance_ws.auto_filter.ref = f"A1:H{max(1, allowance_ws.max_row)}"
    for col, width in {
        "A": 30, "B": 28, "C": 20, "D": 22,
        "E": 22, "F": 18, "G": 22, "H": 70,
    }.items():
        allowance_ws.column_dimensions[col].width = width
    for row_index in range(2, allowance_ws.max_row + 1):
        allowance_ws.cell(row=row_index, column=5).number_format = '"GHS" #,##0.00'
        allowance_ws.cell(row=row_index, column=8).alignment = Alignment(wrap_text=True, vertical="top")
    wb.save(output_path)
    return output_path


def export_reviewed_roster(data: dict, output_path: str | Path) -> Path:
    """Export the current edited roster preview without importing it."""
    return _write_roster_workbook(data, output_path)


def import_reviewed_roster(data: dict, confirm_unknown_assignments: bool = False, imported_by: str = "DESKTOP_USER") -> dict:
    """Atomically create new employees, new assignments and limit changes."""
    if data.get("error_count", 0):
        raise ValueError("Resolve all blocking validation errors before importing.")
    if data.get("unknown_assignment_count", 0) and not confirm_unknown_assignments:
        raise ValueError("Explicit confirmation is required to assign Unknown numbers.")

    path = Path(data["source_path"])
    if not path.is_file():
        raise FileNotFoundError("The original uploaded roster file is no longer available. Re-upload it before importing.")
    file_hash = _sha256(path)
    if data.get("file_hash") and file_hash != data["file_hash"]:
        raise ValueError("The uploaded workbook changed after preview. Re-upload the workbook and review it again before importing.")

    connection = get_connection()
    try:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS employee_roster_imports (
                roster_import_id INTEGER PRIMARY KEY,
                source_filename TEXT NOT NULL,
                file_hash TEXT NOT NULL,
                imported_by TEXT NOT NULL,
                imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                status TEXT NOT NULL DEFAULT 'COMPLETED'
                    CHECK (status IN ('COMPLETED', 'FAILED')),
                employee_rows INTEGER NOT NULL DEFAULT 0,
                employees_created INTEGER NOT NULL DEFAULT 0,
                existing_employees INTEGER NOT NULL DEFAULT 0,
                assignment_rows INTEGER NOT NULL DEFAULT 0,
                assignments_created INTEGER NOT NULL DEFAULT 0,
                limit_changes INTEGER NOT NULL DEFAULT 0,
                review_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_employee_roster_completed_file_hash
            ON employee_roster_imports(file_hash) WHERE status = 'COMPLETED'
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS employee_roster_import_rows (
                roster_import_row_id INTEGER PRIMARY KEY,
                roster_import_id INTEGER NOT NULL,
                sheet_name TEXT NOT NULL,
                source_row INTEGER NOT NULL,
                original_values TEXT,
                final_values TEXT,
                outcome TEXT NOT NULL,
                details TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (roster_import_id)
                    REFERENCES employee_roster_imports(roster_import_id) ON DELETE RESTRICT
            )
        """)
        ensure_limit_history_table(connection)
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        duplicate = connection.execute(
            "SELECT roster_import_id FROM employee_roster_imports WHERE file_hash = ? AND status = 'COMPLETED' LIMIT 1",
            (file_hash,),
        ).fetchone()
        if duplicate:
            raise ValueError(f"This roster file has already been imported (batch {duplicate['roster_import_id']}).")

        # Revalidate inside the transaction to catch database changes since preview.
        latest = validate_roster(data, connection=connection)
        if latest.get("error_count", 0):
            messages = [error for row in latest["employees"] + latest["assignments"] for error in row["errors"]]
            raise ValueError("The roster changed or conflicts were introduced after preview.\n" + "\n".join(messages[:12]))
        if latest.get("unknown_assignment_count", 0) and not confirm_unknown_assignments:
            raise ValueError("Unknown number assignments require explicit confirmation.")

        cursor = connection.execute(
            """INSERT INTO employee_roster_imports (
                source_filename, file_hash, imported_by, employee_rows,
                assignment_rows, review_count
            ) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                data["source_filename"], file_hash, imported_by,
                len(data["employees"]), len(data["assignments"]),
                int(latest.get("warning_count", 0)),
            ),
        )
        roster_import_id = int(cursor.lastrowid)

        department_rows = connection.execute(
            "SELECT department_id, department_name FROM departments"
        ).fetchall()
        departments = {_key(row["department_name"]): row["department_id"] for row in department_rows}
        employee_ids_by_key = {}
        employees_created = 0
        existing_employees = 0

        for row in data["employees"]:
            key = (_key(row["full_name"]), _key(row["department"]))
            dept_id = departments.get(_key(row["department"]))
            if row.get("employee_id") is not None and not row.get("is_new"):
                employee_id = int(row["employee_id"])
                existing = connection.execute(
                    "SELECT employee_id, department_id, full_name FROM employees WHERE employee_id = ?",
                    (employee_id,),
                ).fetchone()
                if existing is None:
                    raise ValueError(f"Selected employee #{employee_id} no longer exists. Revalidate the roster.")
                existing_employees += 1
                outcome = "EXISTING_EMPLOYEE_REUSED"
                if existing["department_id"] != dept_id:
                    old_department = connection.execute(
                        "SELECT department_name FROM departments WHERE department_id = ?",
                        (existing["department_id"],),
                    ).fetchone()
                    connection.execute(
                        "UPDATE employees SET department_id = ? WHERE employee_id = ?",
                        (dept_id, employee_id),
                    )
                    insert_audit_event(
                        connection, "EMPLOYEE", employee_id, "DEPARTMENT_UPDATED_FROM_ROSTER",
                        old_values={"department": old_department["department_name"] if old_department else None},
                        new_values={"department": row["department"], "roster_import_id": roster_import_id},
                        reason=f"Department change explicitly confirmed in roster preview, row {row['source_row']}.",
                        changed_by=imported_by,
                    )
                    outcome = "EXISTING_EMPLOYEE_DEPARTMENT_UPDATED"
            else:
                employee_cursor = connection.execute(
                    """INSERT INTO employees (full_name, department_id, nationality, is_active)
                       VALUES (?, ?, ?, 1)""",
                    (row["full_name"], dept_id, row["nationality"]),
                )
                employee_id = int(employee_cursor.lastrowid)
                employees_created += 1
                outcome = "EMPLOYEE_CREATED"
                insert_audit_event(
                    connection, "EMPLOYEE", employee_id, "CREATED_FROM_ROSTER",
                    new_values={
                        "full_name": row["full_name"], "department": row["department"],
                        "nationality": row["nationality"], "roster_import_id": roster_import_id,
                    },
                    reason="Employee created through reviewed Excel roster import.",
                    changed_by=imported_by,
                )
            employee_ids_by_key[key] = employee_id
            connection.execute(
                """INSERT INTO employee_roster_import_rows (
                    roster_import_id, sheet_name, source_row, original_values,
                    final_values, outcome, details
                ) VALUES (?, 'Employees', ?, ?, ?, ?, ?)""",
                (
                    roster_import_id, row["source_row"],
                    json.dumps(row["original"], ensure_ascii=False),
                    json.dumps({"full_name": row["full_name"], "department": row["department"], "nationality": row["nationality"]}, ensure_ascii=False),
                    outcome, "; ".join(row["warnings"]),
                ),
            )

        assignments_created = 0
        limit_changes = 0
        for row in data["assignments"]:
            key = (_key(row["employee_name"]), _key(row["department"]))
            employee_id = employee_ids_by_key.get(key)
            if employee_id is None:
                dept_id = departments.get(_key(row["department"]))
                matches = connection.execute(
                    """SELECT employee_id FROM employees
                       WHERE LOWER(TRIM(full_name)) = LOWER(TRIM(?)) AND department_id = ? AND is_active = 1""",
                    (row["employee_name"], dept_id),
                ).fetchall()
                if len(matches) != 1:
                    raise ValueError(f"Could not uniquely resolve employee '{row['employee_name']}' in '{row['department']}'.")
                employee_id = int(matches[0]["employee_id"])

            phone = row["normalized_phone"]
            effective_month = row["effective_month"]
            start_date = _month_start(effective_month)
            number = connection.execute(
                "SELECT service_status FROM telephone_numbers WHERE telephone_number = ?",
                (phone,),
            ).fetchone()
            if number is None:
                connection.execute(
                    """INSERT INTO telephone_numbers (telephone_number, service_status, notes)
                       VALUES (?, 'UNKNOWN', 'Registered through employee roster import; service status not verified.')""",
                    (phone,),
                )
                number_status = "UNKNOWN"
                insert_audit_event(
                    connection, "TELEPHONE_NUMBER", phone, "REGISTERED_FROM_ROSTER",
                    new_values={"service_status": "UNKNOWN", "roster_import_id": roster_import_id},
                    reason="Telephone number added from reviewed employee roster; network status remains unverified.",
                    changed_by=imported_by,
                )
            else:
                number_status = number["service_status"]

            current = connection.execute(
                """SELECT assignment_id, employee_id, limit_type, monthly_limit_pesewas
                   FROM telephone_assignments WHERE telephone_number = ? AND assigned_to IS NULL""",
                (phone,),
            ).fetchone()
            if number_status in {"INACTIVE", "SUSPENDED", "RETIRED"} and current is None:
                raise ValueError(f"Telephone number {phone} is {number_status} and cannot be assigned to a new employee.")
            if number_status == "UNKNOWN" and current is None and not confirm_unknown_assignments:
                raise ValueError(f"Telephone number {phone} is Unknown; explicit confirmation is required.")
            if current:
                if int(current["employee_id"]) != employee_id:
                    raise ValueError(f"Telephone number {phone} is currently assigned to another employee.")
                new_type = row["limit_type"]
                new_amount = row["monthly_limit_pesewas"]
                current_type, current_amount, _ = get_effective_assignment_limit(
                    connection, current["assignment_id"], effective_month,
                    current["limit_type"], current["monthly_limit_pesewas"],
                )
                if (current_type, current_amount) != (new_type, new_amount):
                    limit_change_id = add_assignment_limit_change(
                        connection, current["assignment_id"], new_type, new_amount,
                        effective_month,
                        reason=f"Allowance limit updated through roster import row {row['source_row']}.",
                        roster_import_id=roster_import_id,
                    )
                    insert_audit_event(
                        connection, "TELEPHONE_ASSIGNMENT_LIMIT", limit_change_id, "LIMIT_CHANGED_FROM_ROSTER",
                        old_values={"limit_type": current_type, "monthly_limit_pesewas": current_amount},
                        new_values={"limit_type": new_type, "monthly_limit_pesewas": new_amount, "effective_from_month": effective_month},
                        reason=f"Roster import row {row['source_row']}.",
                        changed_by=imported_by,
                    )
                    limit_changes += 1
                outcome = "EXISTING_ASSIGNMENT_LIMIT_UPDATED" if (current_type, current_amount) != (new_type, new_amount) else "EXISTING_ASSIGNMENT_UNCHANGED"
                assignment_id = int(current["assignment_id"])
            else:
                overlap = connection.execute(
                    """SELECT COUNT(*) FROM telephone_assignments
                       WHERE telephone_number = ?
                         AND assigned_to IS NOT NULL
                         AND date(assigned_to) >= date(?)""",
                    (phone, start_date),
                ).fetchone()[0]
                if overlap:
                    raise ValueError(f"Telephone number {phone} has a historical assignment that overlaps {effective_month}.")
                assignment_cursor = connection.execute(
                    """INSERT INTO telephone_assignments (
                        telephone_number, employee_id, monthly_limit_pesewas,
                        limit_type, assigned_from, assigned_to, assignment_date_basis
                    ) VALUES (?, ?, ?, ?, ?, NULL, 'CONFIRMED')""",
                    (phone, employee_id, row["monthly_limit_pesewas"], row["limit_type"], start_date),
                )
                assignment_id = int(assignment_cursor.lastrowid)
                ensure_limit_history_table(connection)
                add_assignment_limit_change(
                    connection, assignment_id, row["limit_type"], row["monthly_limit_pesewas"],
                    effective_month,
                    reason=f"Initial allowance limit from roster import row {row['source_row']}.",
                    roster_import_id=roster_import_id,
                )
                insert_audit_event(
                    connection, "TELEPHONE_ASSIGNMENT", assignment_id, "CREATED_FROM_ROSTER",
                    new_values={
                        "telephone_number": phone, "employee_id": employee_id,
                        "limit_type": row["limit_type"], "monthly_limit_pesewas": row["monthly_limit_pesewas"],
                        "assigned_from": start_date, "roster_import_id": roster_import_id,
                    },
                    reason=f"Assignment created from reviewed roster row {row['source_row']}.",
                    changed_by=imported_by,
                )
                assignments_created += 1
                outcome = "ASSIGNMENT_CREATED"

            connection.execute(
                """INSERT INTO employee_roster_import_rows (
                    roster_import_id, sheet_name, source_row, original_values,
                    final_values, outcome, details
                ) VALUES (?, 'Telephone Assignments', ?, ?, ?, ?, ?)""",
                (
                    roster_import_id, row["source_row"],
                    json.dumps(row["original"], ensure_ascii=False),
                    json.dumps({
                        "employee_name": row["employee_name"], "department": row["department"],
                        "telephone_number": phone, "limit_type": row["limit_type"],
                        "monthly_limit_pesewas": row["monthly_limit_pesewas"],
                        "effective_month": effective_month,
                    }, ensure_ascii=False),
                    outcome, "; ".join(row["warnings"]),
                ),
            )

        connection.execute(
            """UPDATE employee_roster_imports
               SET employees_created = ?, existing_employees = ?,
                   assignments_created = ?, limit_changes = ?, status = 'COMPLETED'
               WHERE roster_import_id = ?""",
            (employees_created, existing_employees, assignments_created, limit_changes, roster_import_id),
        )
        insert_audit_event(
            connection, "EMPLOYEE_ROSTER_IMPORT", roster_import_id, "COMPLETED",
            new_values={
                "source_filename": data["source_filename"],
                "employees_created": employees_created,
                "existing_employees": existing_employees,
                "assignments_created": assignments_created,
                "limit_changes": limit_changes,
            },
            reason="Employee roster import committed successfully.",
            changed_by=imported_by,
        )
        connection.commit()
        return {
            "roster_import_id": roster_import_id,
            "employees_created": employees_created,
            "existing_employees": existing_employees,
            "assignments_created": assignments_created,
            "limit_changes": limit_changes,
            "unknown_assignments_confirmed": int(data.get("unknown_assignment_count", 0)),
        }
    except Exception as exc:
        connection.rollback()
        # Keep a failed import attempt in history when the failure happened
        # after the file passed preview and a batch could be identified.
        try:
            has_import_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='employee_roster_imports'"
            ).fetchone()
            if has_import_table:
                prior = connection.execute(
                    "SELECT 1 FROM employee_roster_imports WHERE file_hash = ? AND status = 'COMPLETED' LIMIT 1",
                    (file_hash,),
                ).fetchone()
                if prior is None:
                    connection.execute("BEGIN IMMEDIATE")
                    failed_cursor = connection.execute(
                        """INSERT INTO employee_roster_imports (
                            source_filename, file_hash, imported_by, status,
                            employee_rows, assignment_rows, review_count
                        ) VALUES (?, ?, ?, 'FAILED', ?, ?, ?)""",
                        (
                            data.get("source_filename", path.name), file_hash, imported_by,
                            len(data.get("employees", [])), len(data.get("assignments", [])),
                            int(data.get("warning_count", 0)),
                        ),
                    )
                    failed_batch_id = int(failed_cursor.lastrowid)
                    insert_audit_event(
                        connection, "EMPLOYEE_ROSTER_IMPORT", failed_batch_id, "FAILED",
                        new_values={"source_filename": data.get("source_filename", path.name),
                                    "error": str(exc)},
                        reason="Roster import failed and was rolled back; no employee or assignment changes were committed.",
                        changed_by=imported_by,
                    )
                    connection.commit()
        except Exception:
            connection.rollback()
        raise
    finally:
        connection.close()


# ----------------------- PySide6 preview dialog -----------------------
try:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtWidgets import (
        QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFileDialog,
        QMessageBox, QTableWidget, QTableWidgetItem, QTabWidget, QHeaderView,
        QAbstractItemView, QComboBox,
    )
except ImportError:  # Keep pure validation/import functions usable without Qt.
    QDialog = object  # type: ignore[assignment,misc]


if QDialog is not object:
    class EmployeeRosterImportDialog(QDialog):
        """Four-stage roster import dialog with editable preview and export."""

        def __init__(self, parent=None):
            super().__init__(parent)
            self.setWindowTitle("Import Employee Roster")
            self.resize(1180, 760)
            self.data = None
            self.file_path = None
            self._updating = False
            self._validation_timer = QTimer(self)
            self._validation_timer.setSingleShot(True)
            self._validation_timer.setInterval(350)
            self._validation_timer.timeout.connect(self._apply_preview_edits_and_validate)

            root = QVBoxLayout(self)
            heading = QLabel("Import Employees and Telephone Assignments")
            heading.setStyleSheet("font-size: 18px; font-weight: 700;")
            root.addWidget(heading)
            self.status_label = QLabel("Upload an .xlsx roster using the official template.")
            self.status_label.setWordWrap(True)
            root.addWidget(self.status_label)

            top = QHBoxLayout()
            self.upload_button = QPushButton("Choose Excel File")
            self.upload_button.clicked.connect(self.choose_file)
            self.template_button = QPushButton("Download Template")
            self.template_button.clicked.connect(self.download_template)
            self.export_button = QPushButton("Export Reviewed Roster")
            self.export_button.clicked.connect(self.export_reviewed)
            self.export_button.setEnabled(False)
            top.addWidget(self.upload_button)
            top.addWidget(self.template_button)
            top.addWidget(self.export_button)
            top.addStretch()
            root.addLayout(top)

            self.tabs = QTabWidget()
            self.employee_table = self._make_table(
                ["Employee Name", "Department", "Nationality", "Match Decision", "Validation / Message"],
                editable_columns={0, 1, 2},
            )
            self.assignment_table = self._make_table(
                ["Employee Name", "Department", "Telephone Number", "Limit Type", "Monthly Limit (GHS)", "Effective Month", "Validation / Message"],
                editable_columns={0, 1, 2, 3, 4, 5},
            )
            self.allowance_table = self._make_table(
                ["Employee Name", "Department", "Telephone Number", "Limit Type", "Monthly Limit (GHS)", "Effective Month", "Allowance Action", "Status"],
                editable_columns=set(),
            )
            self.tabs.addTab(self.employee_table, "Employees")
            self.tabs.addTab(self.assignment_table, "Telephone Assignments")
            self.tabs.addTab(self.allowance_table, "Allowance Preview")
            root.addWidget(self.tabs, 1)

            self.summary_label = QLabel("No roster loaded.")
            self.summary_label.setWordWrap(True)
            root.addWidget(self.summary_label)

            buttons = QHBoxLayout()
            self.cancel_button = QPushButton("Cancel")
            self.cancel_button.clicked.connect(self.reject)
            self.import_button = QPushButton("Confirm and Import")
            self.import_button.setObjectName("actionButton")
            self.import_button.setEnabled(False)
            self.import_button.clicked.connect(self.confirm_import)
            buttons.addStretch()
            buttons.addWidget(self.cancel_button)
            buttons.addWidget(self.import_button)
            root.addLayout(buttons)

            self.employee_table.cellChanged.connect(self._employee_cell_changed)
            self.assignment_table.cellChanged.connect(self._assignment_cell_changed)

        def _make_table(self, headers, editable_columns):
            table = QTableWidget(0, len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
            table.horizontalHeader().setStretchLastSection(True)
            table.verticalHeader().setVisible(False)
            table.setAlternatingRowColors(True)
            table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            table.setEditTriggers(
                QAbstractItemView.EditTrigger.DoubleClicked
                | QAbstractItemView.EditTrigger.EditKeyPressed
                | QAbstractItemView.EditTrigger.AnyKeyPressed
            )
            table.setSortingEnabled(False)
            table._editable_columns = editable_columns
            return table

        def choose_file(self):
            path, _ = QFileDialog.getOpenFileName(
                self, "Select Employee Roster", "", "Excel Workbooks (*.xlsx)"
            )
            if not path:
                return
            try:
                self.data = read_roster_workbook(path)
                self.file_path = path
                self._render_all()
                self.export_button.setEnabled(True)
                self.status_label.setText(f"Loaded: {Path(path).name}")
            except Exception as exc:
                QMessageBox.critical(self, "Roster Upload Error", str(exc))

        def download_template(self):
            path, _ = QFileDialog.getSaveFileName(
                self, "Save Employee Roster Template", "employee_roster_template.xlsx",
                "Excel Workbooks (*.xlsx)"
            )
            if not path:
                return
            if not path.lower().endswith(".xlsx"):
                path += ".xlsx"
            try:
                create_roster_template(path)
                QMessageBox.information(self, "Template Created", f"Template saved to:\n{path}")
            except Exception as exc:
                QMessageBox.critical(self, "Template Error", str(exc))

        def _render_all(self):
            if self.data is None:
                return
            self._updating = True
            try:
                self.employee_table.blockSignals(True)
                self.employee_table.setRowCount(0)
                for row in self.data["employees"]:
                    index = self.employee_table.rowCount()
                    self.employee_table.insertRow(index)
                    vals = [row["full_name"], row["department"], row["nationality"], "", ""]
                    for col, value in enumerate(vals):
                        item = QTableWidgetItem(str(value or ""))
                        if col in (3, 4):
                            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                        self.employee_table.setItem(index, col, item)
                self.employee_table.blockSignals(False)

                self.assignment_table.blockSignals(True)
                self.assignment_table.setRowCount(0)
                for row in self.data["assignments"]:
                    index = self.assignment_table.rowCount()
                    self.assignment_table.insertRow(index)
                    amount = row.get("limit_amount_input")
                    if row.get("limit_type") == "FIXED" and row.get("monthly_limit_pesewas") is not None:
                        amount = f"{row['monthly_limit_pesewas'] / 100:.2f}"
                    vals = [
                        row["employee_name"], row["department"], row["telephone_number"],
                        row.get("limit_type") or row["limit_type_input"],
                        amount if amount is not None else "",
                        row.get("effective_month") or self.data["default_effective_month"], "",
                    ]
                    for col, value in enumerate(vals):
                        item = QTableWidgetItem(str(value or ""))
                        if col == 6:
                            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                        self.assignment_table.setItem(index, col, item)
                self.assignment_table.blockSignals(False)
            finally:
                self._updating = False
            self._synchronize_from_tables()
            self._revalidate_and_render()

        def _synchronize_from_tables(self):
            if self.data is None:
                return
            for index, row in enumerate(self.data["employees"]):
                row["full_name"] = self.employee_table.item(index, 0).text().strip() if self.employee_table.item(index, 0) else ""
                row["department"] = self.employee_table.item(index, 1).text().strip() if self.employee_table.item(index, 1) else ""
                row["nationality"] = self.employee_table.item(index, 2).text().strip().upper() if self.employee_table.item(index, 2) else ""
                if not row["nationality"]:
                    row["nationality"] = classify_nationality(row["full_name"])
                decision_widget = self.employee_table.cellWidget(index, 3)
                if decision_widget is not None:
                    row["match_decision"] = decision_widget.currentData() or ""
            for index, row in enumerate(self.data["assignments"]):
                row["employee_name"] = self.assignment_table.item(index, 0).text().strip() if self.assignment_table.item(index, 0) else ""
                row["department"] = self.assignment_table.item(index, 1).text().strip() if self.assignment_table.item(index, 1) else ""
                row["telephone_number"] = self.assignment_table.item(index, 2).text().strip() if self.assignment_table.item(index, 2) else ""
                row["limit_type_input"] = self.assignment_table.item(index, 3).text().strip() if self.assignment_table.item(index, 3) else ""
                row["limit_amount_input"] = self.assignment_table.item(index, 4).text().strip() if self.assignment_table.item(index, 4) else ""
                row["effective_month"] = self.assignment_table.item(index, 5).text().strip() or self.data["default_effective_month"]

        def _schedule_preview_validation(self):
            """Debounce table edits so each keystroke does not rescan the roster."""
            if self._updating or self.data is None:
                return
            self.import_button.setEnabled(False)
            self.summary_label.setText(
                "Changes detected. Updating validation and allowance preview..."
            )
            self._validation_timer.start()

        def _match_decision_changed(self, _index):
            if self._updating:
                return
            self._schedule_preview_validation()

        def _employee_cell_changed(self, row_index, column):
            if self._updating:
                return
            self._schedule_preview_validation()

        def _assignment_cell_changed(self, row_index, column):
            if self._updating:
                return
            self._schedule_preview_validation()

        def _flush_preview_validation(self):
            """Apply pending edits synchronously before export or import."""
            if self._validation_timer.isActive():
                self._validation_timer.stop()
                self._apply_preview_edits_and_validate()

        def _apply_preview_edits_and_validate(self):
            """Sync table values, update linked assignment names and validate once."""
            if self.data is None or self._updating:
                return

            try:
                # Employee changes are propagated to assignment rows only after
                # the administrator pauses typing, not on every character.
                self._updating = True
                self.employee_table.blockSignals(True)
                self.assignment_table.blockSignals(True)
                try:
                    for index, employee in enumerate(self.data["employees"]):
                        name_item = self.employee_table.item(index, 0)
                        department_item = self.employee_table.item(index, 1)
                        nationality_item = self.employee_table.item(index, 2)
                        new_name = name_item.text().strip() if name_item else ""
                        new_department = department_item.text().strip() if department_item else ""
                        current_nationality = nationality_item.text().strip().upper() if nationality_item else ""
                        old_name = employee.get("full_name", "")
                        old_department = employee.get("department", "")
                        old_key = (_key(old_name), _key(old_department))
                        new_key = (_key(new_name), _key(new_department))

                        # Refresh an automatically suggested nationality when
                        # the name changes; retain a deliberate manual override.
                        if new_name != old_name and (
                            not current_nationality
                            or current_nationality == classify_nationality(old_name)
                        ) and nationality_item is not None:
                            nationality_item.setText(classify_nationality(new_name))

                        if new_name != old_name:
                            employee["match_decision"] = ""
                            decision_widget = self.employee_table.cellWidget(index, 3)
                            if decision_widget is not None:
                                decision_widget.blockSignals(True)
                                decision_widget.clear()
                                decision_widget.addItem("Select match decision...", "")
                                decision_widget.setEnabled(True)
                                decision_widget.blockSignals(False)
                        if old_key != new_key:
                            for assignment_index, assignment in enumerate(self.data["assignments"]):
                                assignment_key = (
                                    _key(assignment.get("employee_name")),
                                    _key(assignment.get("department")),
                                )
                                if assignment_key == old_key:
                                    assignment_name = self.assignment_table.item(assignment_index, 0)
                                    assignment_department = self.assignment_table.item(assignment_index, 1)
                                    if assignment_name is not None:
                                        assignment_name.setText(new_name)
                                    if assignment_department is not None:
                                        assignment_department.setText(new_department)
                finally:
                    self.employee_table.blockSignals(False)
                    self.assignment_table.blockSignals(False)
                    self._updating = False

                self._synchronize_from_tables()
                self._revalidate_and_render()
            except Exception as exc:
                self.import_button.setEnabled(False)
                QMessageBox.critical(
                    self, "Preview Validation Error",
                    f"The edited roster could not be validated. Correct the issue or reload the workbook.\n\n{exc}"
                )

        def _revalidate_and_render(self):
            self.data = validate_roster(self.data)
            self._updating = True
            try:
                self.employee_table.blockSignals(True)
                for index, row in enumerate(self.data["employees"]):
                    status = row["validation"]
                    message = "; ".join(row["errors"] + row["warnings"])
                    self.employee_table.item(index, 4).setText(status + (f": {message}" if message else ""))
                    for column in (0, 1, 2):
                        item = self.employee_table.item(index, column)
                        if item is not None:
                            editable = (
                                column == 1
                                or (column in (0, 2) and (row.get("is_new") or row.get("employee_id") is None))
                            )
                            if editable:
                                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
                            else:
                                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if row.get("employee_id") is not None and not row.get("is_new"):
                        self.employee_table.item(index, 0).setText(row["full_name"])
                        self.employee_table.item(index, 2).setText(row["nationality"])
                    combo = self.employee_table.cellWidget(index, 3)
                    if combo is None:
                        combo = QComboBox(self.employee_table)
                        combo.currentIndexChanged.connect(self._match_decision_changed)
                        self.employee_table.setCellWidget(index, 3, combo)
                    previous = row.get("match_decision", "")
                    combo.blockSignals(True)
                    combo.clear()
                    candidates = row.get("match_candidates", [])
                    if candidates:
                        combo.addItem("Select match decision...", "")
                        for candidate in candidates:
                            label = f"Use existing #{candidate['employee_id']} — {candidate['department_name'] or 'No department'}"
                            combo.addItem(label, f"EXISTING:{candidate['employee_id']}")
                        combo.addItem("Create New Employee", "CREATE_NEW")
                    elif row.get("employee_id") is not None:
                        combo.addItem(f"Existing employee #{row['employee_id']}", f"EXISTING:{row['employee_id']}")
                        combo.setEnabled(False)
                    else:
                        combo.addItem("Create New Employee", "CREATE_NEW")
                        combo.setEnabled(False)
                    selected_index = combo.findData(previous)
                    if selected_index < 0 and not candidates and row.get("employee_id") is None:
                        selected_index = 0
                    combo.setCurrentIndex(max(0, selected_index))
                    combo.blockSignals(False)
                self.employee_table.blockSignals(False)

                self.assignment_table.blockSignals(True)
                for index, row in enumerate(self.data["assignments"]):
                    status = row["validation"]
                    message = "; ".join(row["errors"] + row["warnings"])
                    self.assignment_table.item(index, 6).setText(status + (f": {message}" if message else ""))
                self.assignment_table.blockSignals(False)
                self._render_allowance_preview()
            finally:
                self._updating = False

            new_employees = sum(1 for row in self.data["employees"] if row["is_new"] and not row["errors"])
            existing_employees = sum(1 for row in self.data["employees"] if not row["is_new"] and not row["errors"])
            ready_assignments = sum(1 for row in self.data["assignments"] if row["operation"] in {"NEW_ASSIGNMENT", "LIMIT_CHANGE", "NO_CHANGE"} and not row["errors"])
            self.summary_label.setText(
                f"New employees: {new_employees:,}  |  Existing employees: {existing_employees:,}  |  "
                f"Assignments ready: {ready_assignments:,}  |  Errors: {self.data['error_count']:,}  |  "
                f"Warnings: {self.data['warning_count']:,}  |  "
                f"Unknown numbers requiring confirmation: {self.data['unknown_assignment_count']:,}  |  "
                f"Default effective month: {self.data['default_effective_month']}"
            )
            self.import_button.setEnabled(bool(self.data["employees"] or self.data["assignments"]) and self.data["error_count"] == 0)

        def _render_allowance_preview(self):
            self.allowance_table.blockSignals(True)
            self.allowance_table.setRowCount(0)
            for row in self.data["assignments"]:
                index = self.allowance_table.rowCount()
                self.allowance_table.insertRow(index)
                amount = row.get("monthly_limit_pesewas")
                if row.get("limit_type") == "UNLIMITED":
                    amount_text = "Unlimited"
                elif row.get("limit_type") == "REVIEW_REQUIRED":
                    amount_text = "Review Required"
                else:
                    amount_text = f"GHS {(amount or 0) / 100:,.2f}"
                vals = [
                    row["employee_name"], row["department"],
                    row.get("normalized_phone") or row["telephone_number"],
                    row.get("limit_type") or row["limit_type_input"], amount_text,
                    row.get("effective_month") or self.data["default_effective_month"],
                    row.get("operation") or "Not Ready", row["validation"],
                ]
                for col, value in enumerate(vals):
                    self.allowance_table.setItem(index, col, QTableWidgetItem(str(value or "")))
            self.allowance_table.blockSignals(False)

        def export_reviewed(self):
            if not self.data:
                return
            self._flush_preview_validation()
            self._synchronize_from_tables()
            self.data = validate_roster(self.data)
            path, _ = QFileDialog.getSaveFileName(
                self, "Export Reviewed Roster", "reviewed_employee_roster.xlsx",
                "Excel Workbooks (*.xlsx)"
            )
            if not path:
                return
            if not path.lower().endswith(".xlsx"):
                path += ".xlsx"
            try:
                export_reviewed_roster(self.data, path)
                QMessageBox.information(
                    self, "Reviewed Roster Exported",
                    f"The corrected employee and assignment preview was exported to:\n{path}\n\n"
                    "This export does not import records into the database."
                )
            except Exception as exc:
                QMessageBox.critical(self, "Export Error", str(exc))

        def confirm_import(self):
            if not self.data:
                return
            self._flush_preview_validation()
            self._synchronize_from_tables()
            self.data = validate_roster(self.data)
            if self.data["error_count"]:
                QMessageBox.warning(self, "Validation Errors", "Resolve all validation errors before importing.")
                return
            if self.data["unknown_assignment_count"]:
                answer = QMessageBox.question(
                    self, "Confirm Unknown Number Assignments",
                    f"{self.data['unknown_assignment_count']} telephone number(s) have UNKNOWN service status or are not yet in inventory.\n\n"
                    "They will be assigned only after your confirmation, and their service status will remain UNKNOWN. Continue?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            answer = QMessageBox.question(
                self, "Confirm Employee Roster Import",
                f"Create {sum(1 for r in self.data['employees'] if r['is_new'] and not r['errors'])} new employee(s), "
                f"create {sum(1 for r in self.data['assignments'] if r['operation'] == 'NEW_ASSIGNMENT' and not r['errors'])} new assignment(s), "
                f"and apply {sum(1 for r in self.data['assignments'] if r['operation'] == 'LIMIT_CHANGE' and not r['errors'])} effective-dated limit change(s)?\n\n"
                f"Default effective month: {self.data['default_effective_month']}\n"
                "Existing employees selected in Match Decision may have their department updated. Their names and nationality remain unchanged. Assignment and billing history are preserved. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            self.import_button.setEnabled(False)
            try:
                self.import_summary = import_reviewed_roster(
                    self.data,
                    confirm_unknown_assignments=bool(self.data["unknown_assignment_count"]),
                )
                summary = self.import_summary
                QMessageBox.information(
                    self, "Roster Import Completed",
                    f"Roster batch: {summary['roster_import_id']}\n"
                    f"Employees created: {summary['employees_created']}\n"
                    f"Existing employees reused: {summary['existing_employees']}\n"
                    f"Telephone assignments created: {summary['assignments_created']}\n"
                    f"Allowance limit changes: {summary['limit_changes']}\n"
                    f"Unknown numbers confirmed: {summary['unknown_assignments_confirmed']}"
                )
                super().accept()
            except Exception as exc:
                self.import_button.setEnabled(True)
                QMessageBox.critical(self, "Roster Import Failed", str(exc))
