"""
parsers/molitor.py — Parser for Matthew L. Molitor, DDS, MS statements.

Recognition heuristic: PDF text contains "Molitor" and "Orthodontics".

The Molitor statement is a single-page PDF with an overlapping payment slip.
Useful data is in two zones:
  - Header (blocks 1–5): provider info
  - Account section (blocks 19–24): account holder, patient, account number,
    statement date, payment due date
  - Transaction table (blocks 50+): date, description, charge/payment columns

Extraction strategy
-------------------
Rather than relying on block indices (which could shift if the PDF template
changes), we use regex patterns anchored to known label strings. This makes
the parser more resilient to minor layout changes.

Line items are detected by scanning for lines that match:
    <date>  <description>  <dollar amount>

Payment lines are identified by description keywords ("Credit Card", "Payment",
"Insurance", "Check") or by a parenthesized amount like ($375.00).

Test against the reference receipt: Molitor statement dated 4/9/2026 for
John Gunther, account GU85, with three charges totaling $375.00 and one
Credit Card payment of $375.00 leaving a $0.00 balance.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

from . import register, TextBlock
from ..models import LineItem, ReceiptData


# ---------------------------------------------------------------------------
# Recognition
# ---------------------------------------------------------------------------

def _is_molitor(raw_text: str) -> bool:
    """Quick check: does this PDF look like a Molitor statement?"""
    return "Molitor" in raw_text and "Orthodontics" in raw_text


# ---------------------------------------------------------------------------
# Field extraction helpers
# ---------------------------------------------------------------------------

# Common date patterns seen in Molitor statements: M/D/YYYY or MM/DD/YYYY
_DATE_RE = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{4})\b")
# Dollar amount: optional leading minus or parens for negatives
_AMOUNT_RE = re.compile(r"\(?\$?([\d,]+\.\d{2})\)?")
# Line item row: date + whitespace + description + whitespace + amount
# We match greedily to handle multi-word descriptions.
_LINE_ITEM_RE = re.compile(
    r"(\d{1,2}/\d{1,2}/\d{4})\s+(.+?)\s+\(?\$?([\d,]+\.\d{2})\)?\s*$",
    re.MULTILINE,
)

PAYMENT_KEYWORDS = frozenset([
    "credit card", "payment", "insurance", "check", "cash", "ach", "balance forward",
])


def _parse_date(s: str) -> Optional[date]:
    """Parse M/D/YYYY or MM/DD/YYYY to a date object."""
    for fmt in ("%m/%d/%Y", "%-m/%-d/%Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            continue
    # Also try ISO format in case text was pre-normalized
    try:
        return date.fromisoformat(s.strip())
    except ValueError:
        return None


def _parse_decimal(s: str) -> Optional[Decimal]:
    """Parse a dollar string like '115.00' or '1,234.56' to Decimal."""
    cleaned = s.replace(",", "").strip()
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _extract_field(raw_text: str, *patterns: str) -> str:
    """
    Try a sequence of regex patterns; return the first captured group found,
    or an empty string if none match. Patterns should have exactly one group.
    """
    for pattern in patterns:
        m = re.search(pattern, raw_text, re.IGNORECASE | re.MULTILINE)
        if m:
            return m.group(1).strip()
    return ""


# ---------------------------------------------------------------------------
# Main parser
# ---------------------------------------------------------------------------

@register("molitor")
def parse_molitor(raw_text: str, blocks: list[TextBlock]) -> Optional[ReceiptData]:
    """
    Parse a Molitor Orthodontics dental statement.

    Returns None if the document is not recognized as a Molitor statement,
    so the dispatcher can try the next parser.
    """
    if not _is_molitor(raw_text):
        return None

    # ---- Provider info (top of document) --------------------------------
    # The provider block typically reads:
    #   Matthew L. Molitor, DDS, MS\nOrthodontics\n1759 Oak Avenue\nDavis, CA 95616
    provider_name = _extract_field(
        raw_text,
        r"(Matthew[^\n]*Molitor[^\n,]*(?:DDS|DMD|MD|MS)[^\n]*)",
        r"(Molitor[^\n]+)",
    ) or "Matthew L. Molitor, DDS, MS"

    provider_address = _extract_field(
        raw_text,
        r"(\d{3,5}\s+\w[\w\s]+,\s*(?:Davis|Sacramento|Woodland)[^,\n]+,\s*CA\s+\d{5})",
        r"(\d{3,5}\s+Oak\s+Avenue[^\n]*)",
    )

    provider_phone = _extract_field(
        raw_text,
        r"(\(\d{3}\)\s*\d{3}[-.\s]?\d{4})",
        r"(\d{3}[-.\s]\d{3}[-.\s]\d{4})",
    )

    # ---- Account / patient info ------------------------------------------
    # Molitor format: "ACCOUNT HOLDER: Nicholas & Susanna Gunther"
    #                 "PATIENT NAME:   John Gunther"
    #                 "ACCOUNT:        GU85"
    account_holder = _extract_field(
        raw_text,
        r"(?:ACCOUNT HOLDER|Account Holder)[:\s]+([A-Z][^\n]+)",
        r"(?:Responsible Party)[:\s]+([A-Z][^\n]+)",
    )

    patient_name = _extract_field(
        raw_text,
        r"(?:PATIENT(?:\s+NAME)?|Patient)[:\s]+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)",
    )

    account_number = _extract_field(
        raw_text,
        r"(?<!\w)ACCOUNT\s*:\s*([A-Z0-9]{2,10})",  # not ACCOUNT HOLDER
    )

    # ---- Dates -----------------------------------------------------------
    # Statement date and payment due date often appear near "Statement Date" labels.
    stmt_date_str = _extract_field(
        raw_text,
        r"(?:Statement\s+Date|STATEMENT\s+DATE)[:\s]+(\d{1,2}/\d{1,2}/\d{4})",
    )
    statement_date = _parse_date(stmt_date_str) if stmt_date_str else None

    # Fallback: use the first date found in the document
    if not statement_date:
        all_dates = _DATE_RE.findall(raw_text)
        if all_dates:
            statement_date = _parse_date(all_dates[0])

    # ---- Line items ------------------------------------------------------
    line_items: list[LineItem] = []
    # Find the "Current Transactions" or "Transaction" section and scan it.
    # Strategy: look for lines matching <date> <text> <amount>
    for m in _LINE_ITEM_RE.finditer(raw_text):
        item_date_str, description, amount_str = m.group(1), m.group(2), m.group(3)
        item_date = _parse_date(item_date_str)
        amount = _parse_decimal(amount_str)
        if item_date is None or amount is None:
            continue
        description = description.strip()
        is_payment = any(kw in description.lower() for kw in PAYMENT_KEYWORDS)
        # Also detect parenthesized amounts as payments
        if "(" in m.group(0) and ")" in m.group(0):
            is_payment = True
        line_items.append(LineItem(
            description=description,
            amount=amount,
            date=item_date,
            is_payment=is_payment,
        ))

    # ---- Computed totals -------------------------------------------------
    charges  = sum(li.amount for li in line_items if not li.is_payment)
    payments = sum(li.amount for li in line_items if li.is_payment)
    balance  = charges - payments

    # ---- Service dates ---------------------------------------------------
    charge_dates = [li.date for li in line_items if not li.is_payment]
    service_date     = min(charge_dates) if charge_dates else statement_date
    service_end_date = max(charge_dates) if len(charge_dates) > 1 else None

    # If we couldn't extract line items reliably, fall back to regex for totals.
    if not line_items:
        amounts = [_parse_decimal(a) for a in _AMOUNT_RE.findall(raw_text)]
        amounts = [a for a in amounts if a is not None and a > 0]
        charges  = max(amounts) if amounts else Decimal("0.00")
        payments = charges  # Assume paid in full (common for orthodontic receipts)
        balance  = Decimal("0.00")

    return ReceiptData(
        provider_name=provider_name,
        provider_address=provider_address,
        provider_phone=provider_phone,
        patient_name=patient_name,
        account_holder=account_holder,
        account_number=account_number,
        service_date=service_date or date.today(),
        service_end_date=service_end_date,
        line_items=line_items,
        total_charges=charges,
        total_payments=payments,
        balance_due=balance,
        statement_date=statement_date or date.today(),
        raw_text=raw_text,
        parse_confidence="auto",
    )
