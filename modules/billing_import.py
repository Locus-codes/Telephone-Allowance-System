"""Billing import module with editable-preview correction support.

The PDF extraction result remains immutable. The GUI passes a separate list of
reviewed preview rows to import_billing_data(). Corrections are written to the
billing records and audit log in the same SQLite transaction.
"""

from __future__ import annotations

from collections import Counter
from datetime import date
from calendar import monthrange
from decimal import Decimal, InvalidOperation
import hashlib
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

from database.database import get_connection, insert_audit_event
from modules.phone_utils import normalize_phone_number

LOGGER = logging.getLogger(__name__)


def money_to_pesewas(value: Any) -> int:
    """Convert a GHS amount to integer pesewas without floating-point math."""
    if value is None:
        raise ValueError("Monetary value is missing.")
    if isinstance(value, bool):
        raise ValueError("Boolean values are not valid monetary amounts.")

    text = str(value).strip()
    if not text:
        raise ValueError("Monetary value cannot be empty.")

    negative = text.startswith("(") and text.endswith(")")
    if text.startswith("(") != text.endswith(")"):
        raise ValueError("Invalid parentheses in monetary value.")
    if negative:
        text = text[1:-1].strip()

    text = text.upper()
    for symbol in ("GH₵", "GHS", "GHC", "₵"):
        text = text.replace(symbol, "")
    text = re.sub(r"\s+", "", text)

    pattern = r"^[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?$"
    if not re.fullmatch(pattern, text):
        raise ValueError(f"Invalid monetary format: {value}")

    try:
        amount = Decimal(text.replace(",", ""))
    except InvalidOperation as exc:
        raise ValueError("Unable to convert monetary value.") from exc

    if negative:
        amount = -abs(amount)
    if not amount.is_finite():
        raise ValueError("Monetary value must be finite.")

    pesewas = amount * 100
    if pesewas != pesewas.to_integral_value():
        raise ValueError("Use no more than two decimal places.")
    return int(pesewas)


def get_calendar_period(period_month: str) -> tuple[str, str]:
    """Return the first and last ISO dates of a YYYY-MM calendar month."""
    if not isinstance(period_month, str):
        raise ValueError("Billing period must be a string.")
    try:
        start_date = date.fromisoformat(period_month + "-01")
    except ValueError as exc:
        raise ValueError("Billing period must use YYYY-MM format.") from exc
    if start_date.strftime("%Y-%m") != period_month:
        raise ValueError("Invalid billing month.")

    last_day = monthrange(start_date.year, start_date.month)[1]
    end_date = date(start_date.year, start_date.month, last_day)
    return start_date.isoformat(), end_date.isoformat()


def calculate_file_hash(pdf_path: str | Path) -> str:
    """Calculate the SHA-256 fingerprint of the source PDF."""
    sha256 = hashlib.sha256()
    with open(pdf_path, "rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def get_assignment_status(
    connection: sqlite3.Connection,
    telephone_number: str,
    start_date: str,
    end_date: str,
) -> str:
    """Return VALID when one or more assignments overlap the billing month.

    The allowance-calculation module performs the final ownership attribution
    and flags periods with multiple or uncertain assignments. Keeping such
    rows VALID here allows that more detailed review to run instead of hiding
    it behind a generic source-review status.
    """
    assignments = connection.execute(
        """
        SELECT assignment_id
        FROM telephone_assignments
        WHERE telephone_number = ?
          AND (assigned_from IS NULL OR date(assigned_from) <= date(?))
          AND (assigned_to IS NULL OR date(assigned_to) >= date(?))
        ORDER BY assignment_id
        """,
        (telephone_number, end_date, start_date),
    ).fetchall()
    return "VALID" if assignments else "UNMATCHED_TELEPHONE"


def _build_default_preview_rows(extraction_result: dict) -> list[dict]:
    """Flatten the extractor's unique and duplicate records into ordered rows."""
    summaries = extraction_result.get("account_summaries") or {}
    page_numbers = extraction_result.get("summary_page_numbers") or {}
    duplicates = extraction_result.get("duplicate_records") or []

    rows: list[dict] = []
    for phone, amount in summaries.items():
        rows.append({
            "telephone_number": phone,
            "grand_total": amount,
            "source_page": page_numbers.get(phone),
            "original_telephone_number": phone,
            "original_grand_total": amount,
            "correction_reason": "",
        })

    for duplicate in duplicates:
        phone = duplicate.get("telephone_number")
        amount = duplicate.get("grand_total")
        rows.append({
            "telephone_number": phone,
            "grand_total": amount,
            "source_page": duplicate.get("page_number"),
            "original_telephone_number": phone,
            "original_grand_total": amount,
            "correction_reason": "",
        })
    return rows


def _normalise_preview_row(row: dict, index: int) -> dict:
    """Validate and normalize a single edited preview row."""
    if not isinstance(row, dict):
        raise ValueError(f"Preview row {index + 1} is invalid.")

    raw_phone = row.get("telephone_number")
    raw_amount = row.get("grand_total")
    raw_page = row.get("source_page")

    try:
        phone = normalize_phone_number(raw_phone)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Preview row {index + 1}: invalid telephone number: {exc}"
        ) from exc

    try:
        amount_pesewas = money_to_pesewas(raw_amount)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Preview row {index + 1}: invalid expenditure: {exc}"
        ) from exc

    if amount_pesewas < 0:
        raise ValueError(
            f"Preview row {index + 1}: expenditure cannot be negative."
        )

    if isinstance(raw_page, bool):
        page = None
    else:
        try:
            page = int(raw_page)
        except (TypeError, ValueError):
            page = None
    if page is None or page < 2:
        raise ValueError(
            f"Preview row {index + 1}: source page must be a valid PDF page (2 or later)."
        )

    original_phone_raw = row.get("original_telephone_number", raw_phone)
    original_amount_raw = row.get("original_grand_total", raw_amount)
    try:
        original_phone = normalize_phone_number(original_phone_raw)
    except (TypeError, ValueError):
        original_phone = str(original_phone_raw or "").strip()

    try:
        original_amount_pesewas = money_to_pesewas(original_amount_raw)
    except (TypeError, ValueError):
        original_amount_pesewas = None

    changed_fields = {}
    if phone != original_phone:
        changed_fields["telephone_number"] = {
            "original": original_phone_raw,
            "corrected": phone,
        }
    if original_amount_pesewas is None or amount_pesewas != original_amount_pesewas:
        changed_fields["expenditure_pesewas"] = {
            "original": original_amount_raw,
            "corrected_pesewas": amount_pesewas,
        }

    reason = str(row.get("correction_reason") or "").strip()
    if changed_fields and not reason:
        raise ValueError(
            f"Preview row {index + 1} was changed. Enter a correction reason."
        )

    return {
        "telephone_number": phone,
        "grand_total_pesewas": amount_pesewas,
        "source_page": page,
        "original_telephone_number": original_phone_raw,
        "original_grand_total": original_amount_raw,
        "correction_reason": reason,
        "changed_fields": changed_fields,
    }


def import_billing_data(
    extraction_result: dict,
    pdf_path: str | Path,
    period_month: str,
    corrected_records: list[dict] | None = None,
) -> dict:
    """Import billing rows, optionally using reviewed/edited preview rows.

    ``corrected_records`` is a list of dictionaries with telephone_number,
    grand_total, source_page, original_telephone_number,
    original_grand_total and correction_reason. When omitted, the original
    extractor output is imported without edits for backward compatibility.

    Any preview corrections and their audit entries are committed atomically
    with the import. A failed import leaves no partial batch or corrections.
    """
    pdf_path = Path(pdf_path).resolve()
    if not pdf_path.is_file():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    if not isinstance(extraction_result, dict):
        raise ValueError("Invalid PDF extraction result.")

    start_date, end_date = get_calendar_period(period_month)
    file_hash = calculate_file_hash(pdf_path)

    invoice_total = None
    invoice_issue = extraction_result.get("invoice_total_issue")
    try:
        raw_invoice_total = extraction_result.get("invoice_grand_total")
        if raw_invoice_total is None:
            raise ValueError("Invoice Grand Total is missing.")
        invoice_total = money_to_pesewas(raw_invoice_total)
        if invoice_total < 0:
            raise ValueError("Invoice Grand Total cannot be negative.")
    except ValueError as exc:
        invoice_issue = str(exc)

    source_rows = (
        corrected_records
        if corrected_records is not None
        else _build_default_preview_rows(extraction_result)
    )
    if not isinstance(source_rows, list):
        raise ValueError("Corrected preview records must be a list.")
    if not source_rows:
        raise ValueError("There are no billing records to import.")

    validated_rows = [
        _normalise_preview_row(row, index)
        for index, row in enumerate(source_rows)
    ]
    phone_counts = Counter(row["telephone_number"] for row in validated_rows)

    connection = get_connection()
    try:
        existing_batch = connection.execute(
            "SELECT import_batch_id FROM import_batches WHERE file_hash = ?",
            (file_hash,),
        ).fetchone()
        if existing_batch:
            raise ValueError(
                "This PDF has already been imported. "
                f"Import batch ID: {existing_batch['import_batch_id']}"
            )

        connection.execute(
            """
            INSERT OR IGNORE INTO billing_periods (
                period_month, start_date, end_date
            ) VALUES (?, ?, ?)
            """,
            (period_month, start_date, end_date),
        )
        period = connection.execute(
            "SELECT period_id FROM billing_periods WHERE period_month = ?",
            (period_month,),
        ).fetchone()

        cursor = connection.execute(
            """
            INSERT INTO import_batches (
                period_id, source_file, file_hash,
                invoice_grand_total_pesewas, import_status
            ) VALUES (?, ?, ?, ?, 'REVIEW_REQUIRED')
            """,
            (period["period_id"], pdf_path.name, file_hash, invoice_total),
        )
        batch_id = int(cursor.lastrowid)

        def record_issue(page: int | None, issue_type: str, details: Any) -> None:
            connection.execute(
                """
                INSERT OR IGNORE INTO import_issues (
                    import_batch_id, source_page, issue_type, details
                ) VALUES (?, ?, ?, ?)
                """,
                (batch_id, page, issue_type, str(details)),
            )

        if invoice_issue:
            record_issue(1, "INVOICE_TOTAL_ERROR", invoice_issue)
        for page in extraction_result.get("pages_without_summary") or []:
            record_issue(page, "PAGE_WITHOUT_SUMMARY", "Account Summary not found on this page.")
        for issue in extraction_result.get("extraction_issues") or []:
            record_issue(
                issue.get("page_number"),
                "EXTRACTION_ERROR",
                issue.get("error", "Unknown extraction error."),
            )

        inserted_records = 0
        correction_count = 0
        duplicate_number_set = {
            phone for phone, count in phone_counts.items() if count > 1
        }

        for row in validated_rows:
            number = row["telephone_number"]
            amount_pesewas = row["grand_total_pesewas"]
            page = row["source_page"]

            status = (
                "DUPLICATE_REVIEW"
                if number in duplicate_number_set
                else get_assignment_status(connection, number, start_date, end_date)
            )

            record_cursor = connection.execute(
                """
                INSERT INTO billing_records (
                    import_batch_id, telephone_number,
                    grand_total_pesewas, source_page, record_status
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (batch_id, number, amount_pesewas, page, status),
            )
            billing_record_id = int(record_cursor.lastrowid)
            inserted_records += 1

            if status == "DUPLICATE_REVIEW":
                record_issue(
                    page,
                    "DUPLICATE_TELEPHONE",
                    f"Repeated telephone number after preview review: {number}",
                )

            if row["changed_fields"]:
                insert_audit_event(
                    connection=connection,
                    entity_type="BILLING_RECORD",
                    entity_id=billing_record_id,
                    action="PREVIEW_CORRECTION_IMPORTED",
                    old_values={
                        "telephone_number": row["original_telephone_number"],
                        "expenditure": row["original_grand_total"],
                    },
                    new_values={
                        "telephone_number": number,
                        "expenditure_pesewas": amount_pesewas,
                        "source_page": page,
                        "changed_fields": row["changed_fields"],
                    },
                    reason=row["correction_reason"],
                    changed_by="BILLING_OPERATOR",
                )
                correction_count += 1

        issue_count = connection.execute(
            "SELECT COUNT(*) FROM import_issues WHERE import_batch_id = ?",
            (batch_id,),
        ).fetchone()[0]
        review_count = connection.execute(
            """
            SELECT COUNT(*) FROM billing_records
            WHERE import_batch_id = ? AND record_status != 'VALID'
            """,
            (batch_id,),
        ).fetchone()[0]

        batch_status = "REVIEW_REQUIRED" if issue_count or review_count else "IMPORTED"
        connection.execute(
            "UPDATE import_batches SET import_status = ? WHERE import_batch_id = ?",
            (batch_status, batch_id),
        )
        connection.commit()

        LOGGER.info(
            "Import batch %s completed: %s rows, %s preview corrections.",
            batch_id,
            inserted_records,
            correction_count,
        )
        return {
            "import_batch_id": batch_id,
            "period_month": period_month,
            "invoice_grand_total_pesewas": invoice_total,
            "records_imported": inserted_records,
            "issues_recorded": issue_count,
            "records_requiring_review": review_count,
            "corrections_applied": correction_count,
            "duplicate_telephone_numbers": len(duplicate_number_set),
            "import_status": batch_status,
        }

    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
