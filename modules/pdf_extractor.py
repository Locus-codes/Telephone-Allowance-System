import pdfplumber
import re
from datetime import datetime

from modules.phone_utils import normalize_phone_number


def extract_invoice_grand_total(page):

    page_text = page.extract_text()

    if not page_text:
        raise ValueError("Page 1 contains no extractable text.")

    lines = [
        line.strip()
        for line in page_text.splitlines()
        if line.strip()
    ]

    # Locate Account Summary
    start_index = None

    for i, line in enumerate(lines):
        if line.casefold() == "account summary":
            start_index = i
            break

    if start_index is None:
        raise ValueError("Account Summary not found on page 1.")

    # Locate Grand Total
    for line in lines[start_index + 1:]:

        if line.casefold().startswith("grand total"):

            parts = line.split()

            if len(parts) < 3:
                raise ValueError("Grand Total value is missing.")

            return parts[-1]

    raise ValueError("Grand Total not found on page 1.")


def extract_account_summary(page):

    page_text = page.extract_text()

    if not page_text:
        return None

    # Split text into individual lines
    lines = [
        line.strip()
        for line in page_text.splitlines()
        if line.strip()
    ]

    # Locate Account Summary
    start_index = None

    for i, line in enumerate(lines):
        if line.casefold() == "account summary":
            start_index = i
            break

    if start_index is None:
        return None

    # Extract telephone number from the text before Account Summary
    header = "\n".join(lines[:start_index])

    phone_section = header.casefold().split("mobile no.", 1)

    if len(phone_section) < 2:
        raise ValueError("Mobile number label not found.")

    phone_parts = phone_section[1].replace(":", " ").split()

    if not phone_parts:
        raise ValueError("Telephone number not found.")

    telephone_number = normalize_phone_number(phone_parts[0])

    # Locate Grand Total
    grand_total = None

    for line in lines[start_index + 1:]:

        if line.casefold().startswith("grand total"):

            parts = line.split()

            if len(parts) < 3:
                raise ValueError("Grand Total value is missing.")

            grand_total = parts[-1]
            break

    if grand_total is None:
        raise ValueError("Grand Total not found.")

    # Return only the telephone number and Grand Total
    return {
        telephone_number: grand_total
    }


import re
import pdfplumber

from datetime import datetime


import re
import pdfplumber

from datetime import datetime


def extract_billing_records(pdf_path, progress_callback=None):

    account_summaries = {}
    pages_without_summary = []
    duplicate_records = []
    summary_page_numbers = {}
    extraction_issues = []
    itemised_bill_pages = []

    invoice_grand_total = None
    invoice_total_issue = None

    transaction_dates = set()
    invalid_dates = []

    date_pattern = re.compile(
        r"\b\d{2}-[A-Z]{3}-\d{2}\b",
        re.IGNORECASE
    )

    with pdfplumber.open(pdf_path) as pdf:

        total_pages = len(pdf.pages)

        if not pdf.pages:
            raise ValueError("PDF contains no pages.")

        # Page 1: extract invoice-level Grand Total.
        try:
            invoice_grand_total = extract_invoice_grand_total(
                pdf.pages[0]
            )
        except Exception as exc:
            invoice_total_issue = str(exc)

        # Report page 1 as processed.
        if progress_callback:
            progress_callback(1, total_pages, "Reading invoice summary")

        # Process every remaining page once.
        for page_number, page in enumerate(pdf.pages[1:], start=2):

            try:
                page_text = page.extract_text() or ""
                page_text_lower = page_text.casefold()

                # Detect transaction dates on itemised bill pages.
                if "itemised bill for mobile number" in page_text_lower:

                    itemised_bill_pages.append(page_number)

                    matches = date_pattern.findall(page_text)

                    for value in matches:
                        try:
                            transaction_date = datetime.strptime(
                                value.upper(),
                                "%d-%b-%y"
                            ).date()

                            transaction_dates.add(transaction_date)

                        except ValueError:
                            invalid_dates.append({
                                "page_number": page_number,
                                "date": value
                            })

                # Extract account summary data.
                result = extract_account_summary(page)

                if result is None:

                    if "itemised bill for mobile number" not in page_text_lower:
                        pages_without_summary.append(page_number)

                else:

                    for telephone_number, grand_total in result.items():

                        if telephone_number in account_summaries:

                            duplicate_records.append({
                                "telephone_number": telephone_number,
                                "grand_total": grand_total,
                                "page_number": page_number
                            })

                        else:

                            account_summaries[telephone_number] = grand_total
                            summary_page_numbers[telephone_number] = page_number

            except Exception as exc:

                extraction_issues.append({
                    "page_number": page_number,
                    "error": str(exc)
                })

            finally:
                # Report actual pages completed, including pages with errors.
                if progress_callback:
                    progress_callback(
                        page_number,
                        total_pages,
                        "Extracting billing records and detecting billing period"
                    )

    # Determine the billing period from dates found during this same scan.
    detected_months = sorted({
        transaction_date.strftime("%Y-%m")
        for transaction_date in transaction_dates
    })

    if len(detected_months) == 1:
        period_status = "SINGLE_MONTH"
        billing_period = detected_months[0]

    elif len(detected_months) > 1:
        period_status = "MULTIPLE_MONTHS"
        billing_period = None

    else:
        period_status = "NO_DATES"
        billing_period = None

    period_detection = {
        "status": period_status,
        "billing_period": billing_period,
        "detected_months": detected_months,
        "first_transaction_date": (
            min(transaction_dates).isoformat()
            if transaction_dates else None
        ),
        "last_transaction_date": (
            max(transaction_dates).isoformat()
            if transaction_dates else None
        ),
        "invalid_dates": invalid_dates
    }

    return {
        "pages_processed": total_pages,
        "invoice_grand_total": invoice_grand_total,
        "invoice_total_issue": invoice_total_issue,
        "account_summaries": account_summaries,
        "summary_page_numbers": summary_page_numbers,
        "duplicate_records": duplicate_records,
        "itemised_bill_pages": itemised_bill_pages,
        "pages_without_summary": pages_without_summary,
        "extraction_issues": extraction_issues,
        "period_detection": period_detection
    }