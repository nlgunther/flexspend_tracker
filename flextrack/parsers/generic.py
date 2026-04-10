"""
parsers/generic.py — Regex-based fallback parser for unrecognized receipt formats.

This parser is always registered LAST (it runs after all provider-specific parsers
have had a chance). It will produce a ReceiptData for any PDF that contains at
least one dollar amount, but with `parse_confidence = 'low'` — so the CLI knows
to prompt the user for confirmation.

Extraction strategy:
    1. Find all dollar amounts via regex; the largest is the candidate total.
    2. Find lines that look like provider names (contain professional suffixes
       like "MD", "DDS", "Dr.", LLC, etc. or are title-cased business strings).
    3. Find all dates; earliest non-payment date = service_date.
    4. Return the best guesses with confidence='low'.

The generic parser never returns None — it will always produce *something*,
which ensures the user gets a starting point for manual correction rather than
a blank form. The CLI's confirmation step is the quality gate.

If even the generic parser finds nothing useful (no amounts), it returns None
so the CLI can show a "completely unreadable" message.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

from . import register, TextBlock
from ..models import LineItem, ReceiptData


# Patterns
_AMOUNT_RE = re.compile(r"\$\s*([\d,]+\.\d{2})")
_DATE_MDY   = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{4})\b")
_DATE_ISO   = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_DATE_LONG  = re.compile(r"\b((?:January|February|March|April|May|June|July|August|"
                         r"September|October|November|December)\s+\d{1,2},?\s+\d{4})\b",
                         re.IGNORECASE)

# Professional suffixes that suggest a provider name line
_PROVIDER_RE = re.compile(
    r"\b(?:Dr\.?|MD|DDS|DMD|DO|NP|PA|RN|OD|PhD|LCSW|Inc\.?|LLC|LLP|"
    r"Medical|Dental|Health|Clinic|Center|Hospital|Pharmacy|Optical)\b",
    re.IGNORECASE,
)

PAYMENT_KEYWORDS = frozenset([
    "payment", "credit", "insurance", "check", "cash", "ach", "copay",
])


def _parse_date(s: str) -> Optional[date]:
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%B %d, %Y", "%B %d %Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _parse_decimal(s: str) -> Optional[Decimal]:
    try:
        return Decimal(s.replace(",", ""))
    except InvalidOperation:
        return None


def _extract_dates(raw_text: str) -> list[date]:
    """Collect all dates found in the text, deduplicated and sorted."""
    found = set()
    for m in _DATE_MDY.finditer(raw_text):
        d = _parse_date(m.group(1))
        if d:
            found.add(d)
    for m in _DATE_ISO.finditer(raw_text):
        d = _parse_date(m.group(1))
        if d:
            found.add(d)
    for m in _DATE_LONG.finditer(raw_text):
        d = _parse_date(m.group(1))
        if d:
            found.add(d)
    return sorted(found)


def _extract_provider(raw_text: str) -> str:
    """
    Heuristic: scan lines for provider-like strings.
    Return the first line that contains a professional suffix.
    """
    for line in raw_text.splitlines():
        line = line.strip()
        if len(line) < 3 or len(line) > 80:
            continue
        if _PROVIDER_RE.search(line):
            return line
    return ""


def _extract_amounts(raw_text: str) -> list[Decimal]:
    """Return all dollar amounts found in the text, sorted descending."""
    amounts = []
    for m in _AMOUNT_RE.finditer(raw_text):
        d = _parse_decimal(m.group(1))
        if d is not None and d > 0:
            amounts.append(d)
    return sorted(amounts, reverse=True)


@register("generic")
def parse_generic(raw_text: str, blocks: list[TextBlock]) -> Optional[ReceiptData]:
    """
    Fallback parser — tries to extract the minimum viable fields from any PDF.

    Always returns parse_confidence='low' so the CLI prompts for confirmation.
    Returns None only if the document contains no dollar amounts at all.
    """
    amounts = _extract_amounts(raw_text)
    if not amounts:
        return None  # Truly unreadable — can't make any useful guess

    # Best guesses
    total_charges = amounts[0]  # Largest amount = probably the total
    total_payments = Decimal("0.00")
    balance_due = total_charges

    # Build a single synthetic line item from the largest amount
    line_items = [
        LineItem(
            description="(unrecognized — please edit)",
            amount=total_charges,
            date=date.today(),
            is_payment=False,
        )
    ]

    all_dates = _extract_dates(raw_text)
    service_date = all_dates[0] if all_dates else date.today()
    statement_date = all_dates[-1] if all_dates else date.today()

    provider_name = _extract_provider(raw_text)

    return ReceiptData(
        provider_name=provider_name,
        provider_address="",
        provider_phone="",
        patient_name="",
        account_holder="",
        account_number="",
        service_date=service_date,
        service_end_date=None,
        line_items=line_items,
        total_charges=total_charges,
        total_payments=total_payments,
        balance_due=balance_due,
        statement_date=statement_date,
        raw_text=raw_text,
        parse_confidence="low",
    )
