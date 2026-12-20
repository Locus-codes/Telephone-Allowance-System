"""Monthly telephone allowance calculations with assignment-history awareness."""

import re
from datetime import datetime
from collections import Counter, defaultdict

from database.database import get_connection
from modules.allowance_limits import get_effective_assignment_limit


VALID_CALCULATION_STATUSES = {
    "WITHIN_LIMIT",
    "EXCEEDED_LIMIT",
    "UNLIMITED",
}


def validate_period_month(period_month):
    """Validate a billing month in YYYY-MM format."""
    if not isinstance(period_month, str):
        raise ValueError("Billing month must be a string.")
    if not re.fullmatch(r"\d{4}-\d{2}", period_month):
        raise ValueError("Use the YYYY-MM format.")
    try:
        datetime.strptime(period_month, "%Y-%m")
    except ValueError as exc:
        raise ValueError("Invalid billing month.") from exc


def format_ghs(pesewas):
    """Format integer pesewas as Ghana cedis."""
    if pesewas is None:
        return "N/A"
    whole, cents = divmod(pesewas, 100)
    return f"GHS {whole:,}.{cents:02d}"


def _assignment_candidates(connection, telephone_number, period_start, period_end):
    """Return assignment rows that overlap the billing period (inclusive dates)."""
    return connection.execute(
        """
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
            e.is_active,
            d.department_name
        FROM telephone_assignments ta
        LEFT JOIN employees e
            ON e.employee_id = ta.employee_id
        LEFT JOIN departments d
            ON d.department_id = e.department_id
        WHERE ta.telephone_number = ?
          AND (ta.assigned_from IS NULL OR date(ta.assigned_from) <= date(?))
          AND (ta.assigned_to IS NULL OR date(ta.assigned_to) >= date(?))
        ORDER BY
            COALESCE(ta.assigned_from, ta.created_at),
            ta.assignment_id
        """,
        (telephone_number, period_end, period_start),
    ).fetchall()


def _covers_entire_period(assignment, period_start, period_end):
    """Check that the assignment's known dates cover the complete month."""
    starts_before_or_on_period = (
        assignment["assigned_from"] is None
        or assignment["assigned_from"] <= period_start
    )
    ends_after_or_on_period = (
        assignment["assigned_to"] is None
        or assignment["assigned_to"] >= period_end
    )
    return starts_before_or_on_period and ends_after_or_on_period


def calculate_monthly_allowances(period_month, import_batch_id=None):
    """Calculate monthly allowance results using dated assignment history.

    A telephone number with one assignment covering the whole billing period can
    be calculated normally. A single legacy/assumed assignment is still used for
    continuity, but an attribution warning is attached because its start date
    was not verified. If two or more assignments overlap a billing period, the
    full-month bill cannot safely be divided between employees and is flagged
    for review rather than duplicated or attributed to multiple employees.

    When multiple imports exist for a month, import_batch_id is mandatory.
    """
    validate_period_month(period_month)

    if import_batch_id is not None:
        if (
            not isinstance(import_batch_id, int)
            or isinstance(import_batch_id, bool)
            or import_batch_id <= 0
        ):
            raise ValueError("Invalid import batch ID.")

    connection = get_connection()
    try:
        batches = connection.execute(
            """
            SELECT
                ib.import_batch_id,
                ib.source_file,
                ib.import_status,
                bp.period_month,
                bp.start_date,
                bp.end_date
            FROM import_batches ib
            JOIN billing_periods bp
                ON bp.period_id = ib.period_id
            WHERE bp.period_month = ?
            ORDER BY ib.import_batch_id
            """,
            (period_month,),
        ).fetchall()

        if not batches:
            raise ValueError(
                f"No imported billing records found for {period_month}."
            )

        if import_batch_id is None:
            if len(batches) > 1:
                available = [row["import_batch_id"] for row in batches]
                raise ValueError(
                    "Multiple imports exist for this month. "
                    f"Specify an import_batch_id from: {available}"
                )
            selected_batch = batches[0]
        else:
            selected_batch = next(
                (row for row in batches if row["import_batch_id"] == import_batch_id),
                None,
            )
            if selected_batch is None:
                raise ValueError(
                    f"Import batch {import_batch_id} does not belong to {period_month}."
                )

        selected_batch_id = selected_batch["import_batch_id"]
        period_start = selected_batch["start_date"]
        period_end = selected_batch["end_date"]

        rows = connection.execute(
            """
            SELECT
                billing_record_id,
                telephone_number,
                grand_total_pesewas,
                source_page,
                record_status
            FROM billing_records
            WHERE import_batch_id = ?
            ORDER BY telephone_number, source_page, billing_record_id
            """,
            (selected_batch_id,),
        ).fetchall()

        if not rows:
            raise ValueError(
                f"Import batch {selected_batch_id} contains no billing records."
            )

        grouped_records = defaultdict(list)
        for row in rows:
            grouped_records[row["telephone_number"]].append(row)

        results = []
        status_counts = Counter()
        assumed_assignment_count = 0
        assumed_assignment_expenditure = 0

        for telephone_number, phone_records in grouped_records.items():
            first = phone_records[0]
            expenditure = sum(
                int(record["grand_total_pesewas"])
                for record in phone_records
            )

            employee_id = None
            employee_name = None
            department = None
            nationality = "UNKNOWN"
            assignment_id = None
            assignment_ids = []
            assigned_from = None
            assigned_to = None
            assignment_date_basis = None
            limit_type = None
            monthly_limit = None
            limit_effective_from_month = None
            attribution_warning = None

            excess = None
            remaining = None

            if len(phone_records) > 1:
                calculation_status = "DUPLICATE_BILLING_RECORD"

            else:
                source_status = first["record_status"]
                if source_status not in {"VALID", "UNMATCHED_TELEPHONE"}:
                    calculation_status = "SOURCE_REVIEW_REQUIRED"
                else:
                    assignments = _assignment_candidates(
                        connection,
                        telephone_number,
                        period_start,
                        period_end,
                    )
                    assignment_ids = [row["assignment_id"] for row in assignments]

                    if not assignments:
                        calculation_status = "UNMATCHED_TELEPHONE"
                    elif len(assignments) > 1:
                        calculation_status = "ASSIGNMENT_CHANGED_DURING_PERIOD"
                        attribution_warning = (
                            "More than one assignment overlaps this billing month. "
                            "The monthly bill cannot be split safely without itemised ownership data."
                        )
                    else:
                        assignment = assignments[0]
                        employee_id = assignment["employee_id"]
                        employee_name = assignment["full_name"]
                        department = assignment["department_name"]
                        nationality = assignment["nationality"] or "UNKNOWN"
                        assignment_id = assignment["assignment_id"]
                        assigned_from = assignment["assigned_from"]
                        assigned_to = assignment["assigned_to"]
                        assignment_date_basis = assignment["assignment_date_basis"]
                        limit_type, monthly_limit, limit_effective_from_month = get_effective_assignment_limit(
                            connection,
                            assignment["assignment_id"],
                            period_month,
                            assignment["limit_type"],
                            assignment["monthly_limit_pesewas"],
                        )

                        if not _covers_entire_period(
                            assignment, period_start, period_end
                        ):
                            calculation_status = "PARTIAL_PERIOD_ASSIGNMENT"
                            attribution_warning = (
                                "The assignment covers only part of the billing month. "
                                "The monthly bill cannot be attributed accurately without itemised dates."
                            )
                        else:
                            if (
                                assigned_from is None
                                or assignment_date_basis != "CONFIRMED"
                            ):
                                attribution_warning = (
                                    "Assignment ownership dates are assumed or unconfirmed. "
                                    "The calculation uses the only matching assignment, but ownership should be verified."
                                )
                                assumed_assignment_count += 1
                                assumed_assignment_expenditure += expenditure

                            if limit_type == "FIXED":
                                if (
                                    not isinstance(monthly_limit, int)
                                    or isinstance(monthly_limit, bool)
                                    or monthly_limit < 0
                                ):
                                    calculation_status = "INVALID_LIMIT_CONFIGURATION"
                                else:
                                    excess = max(0, expenditure - monthly_limit)
                                    remaining = max(0, monthly_limit - expenditure)
                                    calculation_status = (
                                        "EXCEEDED_LIMIT"
                                        if expenditure > monthly_limit
                                        else "WITHIN_LIMIT"
                                    )
                            elif limit_type == "UNLIMITED":
                                if monthly_limit is not None:
                                    calculation_status = "INVALID_LIMIT_CONFIGURATION"
                                else:
                                    calculation_status = "UNLIMITED"
                                    excess = 0
                                    remaining = None
                            elif limit_type == "REVIEW_REQUIRED":
                                calculation_status = "REVIEW_REQUIRED"
                            else:
                                calculation_status = "INVALID_LIMIT_CONFIGURATION"

            result = {
                "telephone_number": telephone_number,
                "employee_id": employee_id,
                "employee_name": employee_name,
                "department": department,
                "nationality": nationality,
                "assignment_id": assignment_id,
                "assignment_ids": assignment_ids,
                "assigned_from": assigned_from,
                "assigned_to": assigned_to,
                "assignment_date_basis": assignment_date_basis,
                "attribution_warning": attribution_warning,
                "record_count": len(phone_records),
                "expenditure_pesewas": expenditure,
                "limit_type": limit_type,
                "monthly_limit_pesewas": monthly_limit,
                "limit_effective_from_month": limit_effective_from_month,
                "excess_pesewas": excess,
                "remaining_pesewas": remaining,
                "calculation_status": calculation_status,
                "billing_record_ids": [
                    record["billing_record_id"] for record in phone_records
                ],
                "source_pages": [
                    record["source_page"] for record in phone_records
                ],
            }
            results.append(result)
            status_counts[calculation_status] += 1

        # Special number first, then Management department, then other
        # departments using departments.sort_order and employee name.
        department_order_rows = connection.execute(
            "SELECT department_name, sort_order FROM departments"
        ).fetchall()
        department_order = {
            row["department_name"]: row["sort_order"]
            for row in department_order_rows
        }

        results.sort(
            key=lambda item: (
                0 if item["telephone_number"] == "0244339818" else 1,
                0 if (
                    "management" in (item["department"] or "").casefold()
                    or "mgmt" in (item["department"] or "").casefold()
                ) else 1,
                department_order.get(item["department"], 100),
                (item["department"] or "").casefold(),
                (item["employee_name"] or "").casefold(),
                item["telephone_number"],
            )
        )

        extracted_expenditure = sum(
            record["expenditure_pesewas"] for record in results
        )
        validated_expenditure = sum(
            record["expenditure_pesewas"]
            for record in results
            if record["calculation_status"] in VALID_CALCULATION_STATUSES
        )
        review_expenditure = extracted_expenditure - validated_expenditure

        attribution_review_statuses = {
            "ASSIGNMENT_CHANGED_DURING_PERIOD",
            "PARTIAL_PERIOD_ASSIGNMENT",
        }
        review_statuses = {
            "REVIEW_REQUIRED",
            "SOURCE_REVIEW_REQUIRED",
            "INVALID_LIMIT_CONFIGURATION",
            "DUPLICATE_BILLING_RECORD",
            "ASSIGNMENT_CHANGED_DURING_PERIOD",
            "PARTIAL_PERIOD_ASSIGNMENT",
        }

        summary = {
            "billing_record_count": len(rows),
            "unique_telephone_numbers": len(grouped_records),
            "total_expenditure_pesewas": extracted_expenditure,
            "extracted_expenditure_pesewas": extracted_expenditure,
            "validated_expenditure_pesewas": validated_expenditure,
            "review_expenditure_pesewas": review_expenditure,
            "within_limit": status_counts["WITHIN_LIMIT"],
            "exceeded_limit": status_counts["EXCEEDED_LIMIT"],
            "unlimited": status_counts["UNLIMITED"],
            "unmatched": status_counts["UNMATCHED_TELEPHONE"],
            "review_required": sum(status_counts[status] for status in review_statuses),
            "duplicate_billing_numbers": status_counts["DUPLICATE_BILLING_RECORD"],
            "assignment_changed_during_period": status_counts["ASSIGNMENT_CHANGED_DURING_PERIOD"],
            "partial_period_assignment": status_counts["PARTIAL_PERIOD_ASSIGNMENT"],
            "assumed_assignment_dates": assumed_assignment_count,
            "assumed_assignment_expenditure_pesewas": assumed_assignment_expenditure,
            "attribution_review_required": sum(
                status_counts[status] for status in attribution_review_statuses
            ),
        }

        return {
            "period_month": period_month,
            "import_batch_id": selected_batch_id,
            "source_file": selected_batch["source_file"],
            "import_status": selected_batch["import_status"],
            "attribution_basis": "ASSIGNMENT_HISTORY_WITH_ASSUMPTIONS",
            "summary": summary,
            "records": results,
        }
    finally:
        connection.close()
