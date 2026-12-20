"""Generate a clean three-sheet monthly telephone allowance report.

Workbook sheets:
    1. Monthly Summary
    2. Allowance Details
    3. Exceeded Limits

The layout deliberately follows the earlier, simpler report style. In
Allowance Details, only Expenditure and Monthly Limit are editable (yellow).
Remaining Allowance, Excess and Allowance Status are formula-driven (grey).
The Exceeded Limits sheet contains exactly two sections: Chinese Employees and
Ghanaian Employees. Hidden COUNTIFS ranking helpers with INDEX/MATCH keep the
sheet compatible with Excel versions that do not support dynamic arrays.
"""

from pathlib import Path
import re

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.formatting.rule import FormulaRule
from openpyxl.utils import get_column_letter

from database.database import get_connection
from modules.allowance_calculation import calculate_monthly_allowances
from modules.nationality_utils import classify_nationality


BASE_DIR = Path(__file__).resolve().parent.parent
REPORTS_DIR = BASE_DIR / "reports"

CURRENCY_FORMAT = '"GHS" #,##0.00;[Red]("GHS" #,##0.00);-'

# Classic report styling: navy title, blue headings, pale-blue banding.
DARK_BLUE = "17365D"
MID_BLUE = "1F4E78"
LIGHT_BLUE = "D9EAF7"
PALE_BLUE = "EAF2F8"
WHITE = "FFFFFF"
DARK_TEXT = "1F2937"
BORDER = "D9E1F2"
EDITABLE_YELLOW = "FFF2CC"
FORMULA_GREY = "E7E6E6"
GREEN = "E2F0D9"
RED = "FCE4D6"
AMBER = "FFF2CC"

SPECIAL_FIRST_NUMBER = "0244339818"

DETAIL_HEADERS = [
    "Telephone Number",
    "Employee Name",
    "Department",
    "Nationality",
    "Expenditure (GHS)",
    "Monthly Limit (GHS)",
    "Remaining Allowance (GHS)",
    "Excess (GHS)",
    "Calculation Status",
    "Source Pages",
    "Limit Type",          # Hidden helper column.
    "Issue Code",          # Hidden helper column.
    "Chinese Excess Rank", # Hidden helper column.
    "Ghanaian Excess Rank",# Hidden helper column.
]

VISIBLE_DETAIL_COLUMNS = 10

VALID_STATUSES = {"WITHIN_LIMIT", "EXCEEDED_LIMIT", "UNLIMITED"}

ISSUE_LABELS = {
    "UNMATCHED_TELEPHONE": "UNMATCHED_TELEPHONE",
    "DUPLICATE_BILLING_RECORD": "DUPLICATE_BILLING_RECORD",
    "ASSIGNMENT_CHANGED_DURING_PERIOD": "ASSIGNMENT_CHANGED_DURING_PERIOD",
    "PARTIAL_PERIOD_ASSIGNMENT": "PARTIAL_PERIOD_ASSIGNMENT",
    "INVALID_LIMIT_CONFIGURATION": "INVALID_LIMIT_CONFIGURATION",
    "REVIEW_REQUIRED": "REVIEW_REQUIRED",
    "SOURCE_REVIEW_REQUIRED": "SOURCE_REVIEW_REQUIRED",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _to_ghs(pesewas):
    if pesewas is None:
        return None
    return int(pesewas) / 100


def _normalise_phone(value):
    return re.sub(r"\D", "", str(value or ""))


def _is_management_department(department):
    value = str(department or "").strip().casefold()
    return (
        "management" in value
        or bool(re.search(r"(?<![a-z])mgmt(?![a-z])", value))
        or value.startswith("公司领导")
    )


def _is_unassigned(record):
    name = str(record.get("employee_name") or "").strip().casefold()
    return (
        record.get("employee_id") is None
        or not name
        or name in {"unassigned / unresolved", "unassigned", "n/a"}
    )


def _record_sort_key(record):
    """Special number first; Management next; other departments A-Z."""
    phone = _normalise_phone(record.get("telephone_number"))
    department = str(record.get("department") or "").strip()
    employee_name = str(record.get("employee_name") or "").strip()

    special_priority = 0 if phone == SPECIAL_FIRST_NUMBER else 1
    management_priority = 0 if _is_management_department(department) else 1
    unassigned_priority = 1 if _is_unassigned(record) else 0

    latin_parts = re.findall(r"[A-Za-z][A-Za-z0-9 &'/-]*", department)
    department_key = (
        latin_parts[-1].strip().casefold()
        if latin_parts
        else department.casefold()
    )
    if management_priority == 0:
        department_key = ""

    return (
        special_priority,
        management_priority,
        unassigned_priority,
        department_key,
        employee_name.casefold(),
        phone,
    )


def _source_pages(record):
    return ", ".join(
        str(page) for page in record.get("source_pages", []) if page is not None
    )


def _issue_code(record):
    status = str(record.get("calculation_status") or "").upper()
    if status in VALID_STATUSES:
        return ""
    return ISSUE_LABELS.get(status, "REVIEW_REQUIRED")


def _nationality(record):
    """Return the agreed employee group, falling back to name classification.

    A saved CHINESE/GHANAIAN value is respected so an authorized manual
    correction in Employee Management remains effective. Legacy UNKNOWN or
    OTHER values are inferred from the employee name. This organization has
    only two employee groups: CHINESE and GHANAIAN. UNKNOWN is retained only
    for records with no resolvable employee (for example, unmatched numbers).
    """
    value = str(record.get("nationality") or "").strip().upper()
    if value in {"CHINESE", "GHANAIAN"}:
        return value

    employee_name = record.get("employee_name")
    if employee_name:
        return classify_nationality(employee_name)

    return "UNKNOWN"


def _allowance_row(record):
    employee_name = record.get("employee_name") or "Unassigned / unresolved"
    department = record.get("department") or "Unassigned / unresolved"
    limit_type = str(record.get("limit_type") or "REVIEW_REQUIRED").upper()
    if limit_type not in {"FIXED", "UNLIMITED", "REVIEW_REQUIRED"}:
        limit_type = "REVIEW_REQUIRED"

    return [
        _normalise_phone(record.get("telephone_number")),
        str(employee_name),
        str(department),
        _nationality(record),
        _to_ghs(record.get("expenditure_pesewas")),
        _to_ghs(record.get("monthly_limit_pesewas")),
        None,  # Remaining allowance formula.
        None,  # Excess formula.
        None,  # Calculation status formula.
        _source_pages(record),
        limit_type,
        _issue_code(record),
    ]


def _get_invoice_grand_total(import_batch_id):
    connection = get_connection()
    try:
        row = connection.execute(
            """
            SELECT invoice_grand_total_pesewas
            FROM import_batches
            WHERE import_batch_id = ?
            """,
            (import_batch_id,),
        ).fetchone()
        return None if row is None else _to_ghs(row["invoice_grand_total_pesewas"])
    finally:
        connection.close()


def _get_inactive_numbers():
    """Return inactive/suspended/retired numbers for the details-sheet appendix."""
    connection = get_connection()
    try:
        return connection.execute(
            """
            SELECT
                tn.telephone_number,
                tn.service_status,
                COALESCE(e.full_name, '') AS employee_name,
                COALESCE(d.department_name, '') AS department_name,
                COALESCE(tn.notes, '') AS notes
            FROM telephone_numbers tn
            LEFT JOIN telephone_assignments ta
                ON ta.telephone_number = tn.telephone_number
               AND ta.assigned_to IS NULL
            LEFT JOIN employees e
                ON e.employee_id = ta.employee_id
            LEFT JOIN departments d
                ON d.department_id = e.department_id
            WHERE tn.service_status IN ('INACTIVE', 'SUSPENDED', 'RETIRED')
            ORDER BY
                CASE tn.service_status
                    WHEN 'INACTIVE' THEN 1
                    WHEN 'SUSPENDED' THEN 2
                    WHEN 'RETIRED' THEN 3
                    ELSE 4
                END,
                tn.telephone_number
            """
        ).fetchall()
    except Exception:
        # Do not prevent the monthly financial export if an older database
        # does not yet contain the telephone-number inventory table.
        return []
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Styling
# ---------------------------------------------------------------------------


def _style_title(sheet, title, last_column):
    sheet.merge_cells(
        start_row=1, start_column=1,
        end_row=1, end_column=last_column,
    )
    cell = sheet.cell(row=1, column=1, value=title)
    cell.font = Font(name="Arial", size=16, bold=True, color=WHITE)
    cell.fill = PatternFill("solid", fgColor=DARK_BLUE)
    cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[1].height = 32


def _style_note(sheet, text, last_column, row=2):
    sheet.merge_cells(
        start_row=row, start_column=1,
        end_row=row, end_column=last_column,
    )
    cell = sheet.cell(row=row, column=1, value=text)
    cell.font = Font(name="Arial", size=9, italic=True, color=DARK_TEXT)
    cell.fill = PatternFill("solid", fgColor=PALE_BLUE)
    cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[row].height = 27


def _style_header(sheet, row, column_count):
    for column in range(1, column_count + 1):
        cell = sheet.cell(row=row, column=column)
        cell.font = Font(bold=True, color=WHITE)
        cell.fill = PatternFill("solid", fgColor=MID_BLUE)
        cell.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )
        cell.border = Border(bottom=Side(style="thin", color=WHITE))
    sheet.row_dimensions[row].height = 30


def _set_print_layout(sheet, orientation="landscape"):
    sheet.page_setup.orientation = orientation
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_margins.left = 0.25
    sheet.page_margins.right = 0.25
    sheet.page_margins.top = 0.45
    sheet.page_margins.bottom = 0.45


def _format_currency(sheet, column, first_row, last_row):
    for row in range(first_row, last_row + 1):
        sheet.cell(row=row, column=column).number_format = CURRENCY_FORMAT


# ---------------------------------------------------------------------------
# Sheet 1: Monthly Summary
# ---------------------------------------------------------------------------


def _create_summary_sheet(workbook, result, invoice_total, records):
    sheet = workbook.active
    sheet.title = "Monthly Summary"
    _style_title(sheet, "MONTHLY TELEPHONE ALLOWANCE REPORT", 4)

    metadata = [
        ("Billing Month", result.get("period_month", "")),
        ("Import Batch ID", result.get("import_batch_id", "")),
        ("Source File", result.get("source_file", "")),
        ("Import Status", result.get("import_status", "")),
    ]
    for row_number, (label, value) in enumerate(metadata, start=3):
        left = sheet.cell(row=row_number, column=1, value=label)
        left.font = Font(bold=True, color=DARK_TEXT)
        left.fill = PatternFill("solid", fgColor=LIGHT_BLUE)
        right = sheet.cell(row=row_number, column=2, value=value)
        right.alignment = Alignment(vertical="center", wrap_text=True)

    header_row = 8
    sheet.cell(row=header_row, column=1, value="METRIC")
    sheet.cell(row=header_row, column=2, value="VALUE")
    _style_header(sheet, header_row, 2)

    summary = result.get("summary", {})
    last_detail_row = 4 + len(records)
    has_records = bool(records)
    # Reserve a practical range so summary formulas keep working when users
    # append rows to the Excel Table after export.
    exp_range = "'Allowance Details'!$E$5:$E$1000"
    status_range = "'Allowance Details'!$I$5:$I$1000"
    excess_range = "'Allowance Details'!$H$5:$H$1000"

    metrics = [
        ("Billing Records", summary.get("billing_record_count", 0), "value"),
        ("Unique Telephone Numbers", summary.get("unique_telephone_numbers", len(records)), "value"),
        ("Invoice Grand Total (GHS)", invoice_total, "currency"),
        ("Total Telephone Expenditure (GHS)", f"=SUM({exp_range})" if has_records else 0, "formula_currency"),
        ("Within Limit", f'=COUNTIF({status_range},"Within Limit")' if has_records else 0, "formula"),
        ("Exceeded Limit", f'=COUNTIF({status_range},"Exceeded")' if has_records else 0, "formula"),
        ("Unlimited", f'=COUNTIF({status_range},"Unlimited")' if has_records else 0, "formula"),
        ("Unmatched", f'=COUNTIF({status_range},"Unmatched")' if has_records else 0, "formula"),
        ("Review Required", f'=COUNTIF({status_range},"Review Required")' if has_records else 0, "formula"),
        ("Total Excess (GHS)", f"=SUM({excess_range})" if has_records else 0, "formula_currency"),
        (
            "Unmatched Expenditure (GHS)",
            f'=SUMIF({status_range},"Unmatched",{exp_range})' if has_records else 0,
            "formula_currency",
        ),
    ]

    for row_number, (label, value, value_type) in enumerate(metrics, start=header_row + 1):
        label_cell = sheet.cell(row=row_number, column=1, value=label)
        label_cell.font = Font(bold=True, color=DARK_TEXT)
        value_cell = sheet.cell(row=row_number, column=2, value=value)
        if value_type.endswith("currency") or value_type == "currency":
            value_cell.number_format = CURRENCY_FORMAT

    sheet.column_dimensions["A"].width = 43
    sheet.column_dimensions["B"].width = 27
    sheet.column_dimensions["C"].width = 16
    sheet.column_dimensions["D"].width = 16
    sheet.freeze_panes = "A9"
    _set_print_layout(sheet, "portrait")


# ---------------------------------------------------------------------------
# Sheet 2: Allowance Details
# ---------------------------------------------------------------------------


def _create_allowance_sheet(workbook, records):
    sheet = workbook.create_sheet("Allowance Details")
    _style_title(sheet, "EMPLOYEE AND TELEPHONE ALLOWANCE DETAILS", VISIBLE_DETAIL_COLUMNS)
    _style_note(
        sheet,
        "Edit the yellow Expenditure and Monthly Limit cells only. Remaining Allowance, Excess and Calculation Status are calculated automatically.",
        VISIBLE_DETAIL_COLUMNS,
    )

    header_row = 4
    for column, header in enumerate(DETAIL_HEADERS, start=1):
        sheet.cell(row=header_row, column=column, value=header)
    _style_header(sheet, header_row, VISIBLE_DETAIL_COLUMNS)
    # Helper headings are included in the Excel Table, then hidden.
    for helper_column in range(VISIBLE_DETAIL_COLUMNS + 1, len(DETAIL_HEADERS) + 1):
        helper_cell = sheet.cell(row=header_row, column=helper_column)
        helper_cell.font = Font(bold=True, color=WHITE)

    rows = [_allowance_row(record) for record in records]
    for row_values in rows:
        sheet.append(row_values)

    first_data_row = header_row + 1
    last_data_row = header_row + len(rows)

    for row_number in range(first_data_row, last_data_row + 1):
        # Hidden helper columns K and L retain limit/review configuration.
        # K is formula-driven so changing the editable Monthly Limit cell
        # switches between FIXED and UNLIMITED for otherwise valid records.
        sheet.cell(
            row=row_number,
            column=11,
            value=f'=IF($F{row_number}="","UNLIMITED","FIXED")',
        )

        # G: Remaining allowance.
        sheet.cell(
            row=row_number,
            column=7,
            value=(
                f'=IF($L{row_number}<>"","",'
                f'IF($K{row_number}="UNLIMITED","",'
                f'IF($K{row_number}<>"FIXED","",'
                f'IF(OR($E{row_number}="",$F{row_number}=""),"",'
                f'MAX($F{row_number}-$E{row_number},0)))))'
            ),
        )

        # H: Excess.
        sheet.cell(
            row=row_number,
            column=8,
            value=(
                f'=IF($L{row_number}<>"","",'
                f'IF($K{row_number}="UNLIMITED",0,'
                f'IF($K{row_number}<>"FIXED","",'
                f'IF(OR($E{row_number}="",$F{row_number}=""),"",'
                f'MAX($E{row_number}-$F{row_number},0)))))'
            ),
        )

        # I: Status.
        sheet.cell(
            row=row_number,
            column=9,
            value=(
                f'=IF($L{row_number}="UNMATCHED_TELEPHONE","Unmatched",'
                f'IF($L{row_number}<>"","Review Required",'
                f'IF($K{row_number}="UNLIMITED","Unlimited",'
                f'IF($K{row_number}<>"FIXED","Review Required",'
                f'IF(OR($E{row_number}="",$F{row_number}=""),"Review Required",'
                f'IF($E{row_number}>$F{row_number},"Exceeded","Within Limit"))))))'
            ),
        )

        # M:N: Rank exceeded records independently for the two employee groups.
        # COUNTIFS is broadly supported and produces sequential, unique ranks.
        sheet.cell(
            row=row_number,
            column=13,
            value=(
                f'=IF(AND($D{row_number}="CHINESE",$I{row_number}="Exceeded"),'
                f'COUNTIFS($D$5:$D{row_number},"CHINESE",'
                f'$I$5:$I{row_number},"Exceeded"),"")'
            ),
        )
        sheet.cell(
            row=row_number,
            column=14,
            value=(
                f'=IF(AND($D{row_number}="GHANAIAN",$I{row_number}="Exceeded"),'
                f'COUNTIFS($D$5:$D{row_number},"GHANAIAN",'
                f'$I$5:$I{row_number},"Exceeded"),"")'
            ),
        )

    # Table uses the visible columns plus hidden calculation/ranking helpers.
    # Excel Tables preserve calculated-column formulas when rows are appended.
    table_last_row = max(last_data_row, header_row + 1)
    table = Table(
        displayName="tblAllowance",
        ref=f"A{header_row}:N{table_last_row}",
    )
    table.tableStyleInfo = TableStyleInfo(
        name="TableStyleMedium2",
        showFirstColumn=False,
        showLastColumn=False,
        showRowStripes=True,
        showColumnStripes=False,
    )
    sheet.add_table(table)

    # Input columns are yellow, formula columns grey.
    for row_number in range(first_data_row, last_data_row + 1):
        for column in (5, 6):
            cell = sheet.cell(row=row_number, column=column)
            cell.fill = PatternFill("solid", fgColor=EDITABLE_YELLOW)
            cell.font = Font(color="7F6000")
        for column in (7, 8, 9):
            cell = sheet.cell(row=row_number, column=column)
            cell.fill = PatternFill("solid", fgColor=FORMULA_GREY)
        for column in (5, 6, 7, 8):
            sheet.cell(row=row_number, column=column).number_format = CURRENCY_FORMAT
        sheet.cell(row=row_number, column=1).number_format = "@"
        for column in range(1, VISIBLE_DETAIL_COLUMNS + 1):
            sheet.cell(row=row_number, column=column).alignment = Alignment(
                vertical="center", wrap_text=False
            )

    # Hide internal helper columns; users see the clean, familiar report.
    for helper_column in ("K", "L", "M", "N"):
        sheet.column_dimensions[helper_column].hidden = True

    widths = {
        "A": 18,
        "B": 28,
        "C": 27,
        "D": 15,
        "E": 17,
        "F": 18,
        "G": 20,
        "H": 16,
        "I": 20,
        "J": 13,
    }
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width

    if rows:
        sheet.conditional_formatting.add(
            f"I{first_data_row}:I{last_data_row}",
            FormulaRule(
                formula=[f'I{first_data_row}="Exceeded"'],
                fill=PatternFill("solid", fgColor=RED),
                font=Font(color="9C0006", bold=True),
            ),
        )
        sheet.conditional_formatting.add(
            f"I{first_data_row}:I{last_data_row}",
            FormulaRule(
                formula=[f'I{first_data_row}="Within Limit"'],
                fill=PatternFill("solid", fgColor=GREEN),
            ),
        )
        sheet.conditional_formatting.add(
            f"I{first_data_row}:I{last_data_row}",
            FormulaRule(
                formula=[f'I{first_data_row}="Review Required"'],
                fill=PatternFill("solid", fgColor=AMBER),
            ),
        )

    sheet.freeze_panes = "A5"
    # The Allowance Details Excel Table owns its AutoFilter (A:N). Do not
    # also define a worksheet-level AutoFilter over A:J: Excel treats the
    # overlapping, differently-sized filter ranges as an invalid table.
    sheet.auto_filter.ref = None
    sheet.sheet_view.showGridLines = False
    _set_print_layout(sheet)

    # Keep the inactive/service-unavailable inventory in this same worksheet
    # so the workbook remains exactly three sheets.
    inactive_numbers = _get_inactive_numbers()
    if inactive_numbers:
        section_row = max(last_data_row + 4, 9)
        sheet.merge_cells(
            start_row=section_row,
            start_column=1,
            end_row=section_row,
            end_column=5,
        )
        title_cell = sheet.cell(
            row=section_row,
            column=1,
            value="INACTIVE / SUSPENDED / RETIRED NUMBERS",
        )
        title_cell.font = Font(bold=True, color=WHITE)
        title_cell.fill = PatternFill("solid", fgColor=DARK_BLUE)
        title_cell.alignment = Alignment(vertical="center")

        inv_headers = [
            "Telephone Number", "Service Status", "Assigned Employee",
            "Department", "Notes",
        ]
        for column, header in enumerate(inv_headers, start=1):
            sheet.cell(row=section_row + 1, column=column, value=header)
        _style_header(sheet, section_row + 1, len(inv_headers))

        for row_offset, record in enumerate(inactive_numbers, start=section_row + 2):
            values = [
                record["telephone_number"],
                record["service_status"],
                record["employee_name"],
                record["department_name"],
                record["notes"],
            ]
            for column, value in enumerate(values, start=1):
                cell = sheet.cell(row=row_offset, column=column, value=value)
                cell.alignment = Alignment(vertical="center", wrap_text=True)
            sheet.cell(row=row_offset, column=1).number_format = "@"
        inv_table_end = section_row + 1 + len(inactive_numbers)
        inv_table = Table(
            displayName="tblUnavailableNumbers",
            ref=f"A{section_row + 1}:E{inv_table_end}",
        )
        inv_table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=True,
            showColumnStripes=False,
        )
        sheet.add_table(inv_table)


# ---------------------------------------------------------------------------
# Sheet 3: Exceeded Limits
# ---------------------------------------------------------------------------


def _create_exceeded_sheet(workbook, records):
    """Create compact exceeded-record sections using COUNTIFS + INDEX/MATCH.

    Each row in Allowance Details has a hidden sequential rank for its
    Chinese or Ghanaian group when its calculated status is "Exceeded". INDEX/MATCH
    retrieves the 1st, 2nd, 3rd, ... matching record for each section.

    This avoids FILTER/VSTACK dynamic arrays and AGGREGATE array expressions,
    making the third sheet compatible with older Excel versions and reducing
    formula complexity. Editing Expenditure or Monthly Limit updates the status,
    rank and corresponding row on this sheet automatically.
    """
    sheet = workbook.create_sheet("Exceeded Limits")
    _style_title(
        sheet,
        "EMPLOYEES WHO EXCEEDED THEIR MONTHLY ALLOWANCE",
        VISIBLE_DETAIL_COLUMNS,
    )
    _style_note(
        sheet,
        "Only records currently exceeding their limits are listed. Edit Expenditure or Monthly Limit in Allowance Details; these sections update automatically.",
        VISIBLE_DETAIL_COLUMNS,
    )

    source_first = 5
    # Match the source range used by the Allowance Details helper formulas.
    source_last = max(1000, source_first + len(records) + 49)
    source_columns = {
        column: f"'Allowance Details'!${get_column_letter(column)}${source_first}:${get_column_letter(column)}${source_last}"
        for column in range(1, VISIBLE_DETAIL_COLUMNS + 1)
    }
    rank_columns = {
        "CHINESE": f"'Allowance Details'!$M${source_first}:$M${source_last}",
        "GHANAIAN": f"'Allowance Details'!$N${source_first}:$N${source_last}",
    }

    # The organization has two employee nationality groups only. The shared
    # nationality helper resolves legacy UNKNOWN/OTHER values from the employee
    # name. Only Chinese and Ghanaian employee sections are generated.
    groups = [
        ("CHINESE EMPLOYEES", "CHINESE"),
        ("GHANAIAN EMPLOYEES", "GHANAIAN"),
    ]

    group_counts = {"CHINESE": 0, "GHANAIAN": 0}
    for record in records:
        nationality = _nationality(record)
        if nationality in group_counts:
            group_counts[nationality] += 1

    current_row = 4
    for title, group in groups:
        sheet.merge_cells(
            start_row=current_row,
            start_column=1,
            end_row=current_row,
            end_column=VISIBLE_DETAIL_COLUMNS,
        )
        title_cell = sheet.cell(row=current_row, column=1, value=title)
        title_cell.font = Font(bold=True, color=WHITE)
        title_cell.fill = PatternFill("solid", fgColor=DARK_BLUE)
        title_cell.alignment = Alignment(vertical="center")
        sheet.row_dimensions[current_row].height = 23

        header_row = current_row + 1
        for column, header in enumerate(
            DETAIL_HEADERS[:VISIBLE_DETAIL_COLUMNS], start=1
        ):
            sheet.cell(row=header_row, column=column, value=header)
        _style_header(sheet, header_row, VISIBLE_DETAIL_COLUMNS)

        data_start = header_row + 1
        # Every current source record could become exceeded after the user
        # changes a limit or expenditure. Spare rows support a modest number
        # of rows appended to the Allowance Details table after export.
        capacity = min(
            source_last - source_first + 1,
            max(10, group_counts[group] + 20),
        )
        rank_range = rank_columns[group]

        for offset in range(capacity):
            destination_row = data_start + offset
            nth_match = f"ROWS($A${data_start}:A{destination_row})"
            match_position = f"MATCH({nth_match},{rank_range},0)"

            for column in range(1, VISIBLE_DETAIL_COLUMNS + 1):
                source_values = source_columns[column]
                if column == 1:
                    formula = (
                        f'=IF(COUNT({rank_range})=0,"No exceeded records",'
                        f'IFERROR(INDEX({source_values},{match_position}),""))'
                    )
                else:
                    formula = (
                        f'=IFERROR(INDEX({source_values},{match_position}),"")'
                    )

                cell = sheet.cell(
                    row=destination_row,
                    column=column,
                    value=formula,
                )
                cell.alignment = Alignment(vertical="center", wrap_text=False)
                if column in (5, 6, 7, 8):
                    cell.number_format = CURRENCY_FORMAT
                if offset % 2 == 1:
                    cell.fill = PatternFill("solid", fgColor=PALE_BLUE)

        current_row = data_start + capacity + 2

    widths = {
        "A": 18, "B": 28, "C": 27, "D": 15, "E": 17,
        "F": 18, "G": 20, "H": 16, "I": 20, "J": 13,
    }
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width

    sheet.conditional_formatting.add(
        "H1:H1000",
        FormulaRule(
            formula=["H1>0"],
            fill=PatternFill("solid", fgColor=RED),
            font=Font(color="9C0006", bold=True),
        ),
    )
    sheet.freeze_panes = "A4"
    sheet.sheet_view.showGridLines = False
    _set_print_layout(sheet)


# ---------------------------------------------------------------------------
# Public export function
# ---------------------------------------------------------------------------


def export_monthly_report(period_month, import_batch_id=None, output_dir=None):
    """Generate a clean three-sheet monthly telephone allowance workbook."""
    result = calculate_monthly_allowances(
        period_month=period_month,
        import_batch_id=import_batch_id,
    )

    records = sorted(result.get("records", []), key=_record_sort_key)
    invoice_total = _get_invoice_grand_total(result["import_batch_id"])

    workbook = Workbook()
    workbook.properties.title = f"Telephone Allowance Report - {period_month}"
    workbook.properties.subject = "Monthly telephone expenditure and allowance report"
    workbook.properties.creator = "Telephone Allowance System"

    try:
        workbook.calculation.calcMode = "auto"
        workbook.calculation.fullCalcOnLoad = True
        workbook.calculation.forceFullCalc = True
    except AttributeError:
        pass

    _create_summary_sheet(workbook, result, invoice_total, records)
    _create_allowance_sheet(workbook, records)
    _create_exceeded_sheet(workbook, records)

    if output_dir is None:
        output_dir = REPORTS_DIR
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    filename = (
        f"telephone_allowance_report_{period_month}_"
        f"batch_{result['import_batch_id']}.xlsx"
    )
    output_path = output_dir / filename
    workbook.save(output_path)
    return output_path
