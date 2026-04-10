"""
tests/test_parsers.py — Parser unit tests (no real PDFs required).

These tests bypass PDF extraction and test the parsing logic directly by
feeding raw text strings to the parser functions.

Run with:  python -m pytest tests/test_parsers.py -v
"""

import pytest
from datetime import date
from decimal import Decimal

from flextrack.parsers.molitor import parse_molitor, _parse_date, _parse_decimal
from flextrack.parsers.generic import parse_generic
from flextrack.parsers import register, registered_parsers, _REGISTRY


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SAMPLE_MOLITOR_TEXT = """
Matthew L. Molitor, DDS, MS
Orthodontics
1759 Oak Avenue
Davis, CA 95616
(530)758-6420

ACCOUNT HOLDER: Nicholas & Susanna Gunther
PATIENT NAME: John Gunther
ACCOUNT: GU85

Statement Date: 4/9/2026

Current Transactions:
4/9/2026  Ceph/Headfilm           $115.00
4/9/2026  Panorex x-ray           $140.00
4/9/2026  Diagnostic Models       $120.00
4/9/2026  Credit Card RH         ($375.00)
"""

SAMPLE_GENERIC_TEXT = """
Valley Medical Group, MD
123 Main Street, Sacramento, CA 95814

Invoice Date: March 15, 2026

Services:
  Office Visit                $150.00
  Lab Panel                    $85.00

Total Due: $235.00
"""


# ---------------------------------------------------------------------------
# Molitor parser tests
# ---------------------------------------------------------------------------

class TestMolitorParser:

    def test_recognizes_molitor(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert result is not None

    def test_rejects_non_molitor(self):
        result = parse_molitor("Valley Medical Group invoice $500.00", [])
        assert result is None

    def test_provider_name(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert "Molitor" in result.provider_name

    def test_provider_address(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert "Davis" in result.provider_address or "Oak Avenue" in result.provider_address

    def test_provider_phone(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert "530" in result.provider_phone

    def test_account_holder(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert "Gunther" in result.account_holder

    def test_patient_name(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert "John" in result.patient_name or "Gunther" in result.patient_name

    def test_account_number(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert result.account_number == "GU85"

    def test_service_date(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert result.service_date == date(2026, 4, 9)

    def test_line_items_count(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert len(result.line_items) == 4

    def test_line_items_charges(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        charges = [li for li in result.line_items if not li.is_payment]
        assert len(charges) == 3
        charge_amounts = {li.amount for li in charges}
        assert Decimal("115.00") in charge_amounts
        assert Decimal("140.00") in charge_amounts
        assert Decimal("120.00") in charge_amounts

    def test_payment_line_identified(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        payments = [li for li in result.line_items if li.is_payment]
        assert len(payments) == 1
        assert payments[0].amount == Decimal("375.00")

    def test_total_charges(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert result.total_charges == Decimal("375.00")

    def test_total_payments(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert result.total_payments == Decimal("375.00")

    def test_balance_due_zero(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert result.balance_due == Decimal("0.00")

    def test_parse_confidence_auto(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert result.parse_confidence == "auto"

    def test_raw_text_preserved(self):
        result = parse_molitor(SAMPLE_MOLITOR_TEXT, [])
        assert result.raw_text == SAMPLE_MOLITOR_TEXT


# ---------------------------------------------------------------------------
# Generic fallback parser tests
# ---------------------------------------------------------------------------

class TestGenericParser:

    def test_extracts_from_generic_text(self):
        result = parse_generic(SAMPLE_GENERIC_TEXT, [])
        assert result is not None

    def test_confidence_low(self):
        result = parse_generic(SAMPLE_GENERIC_TEXT, [])
        assert result.parse_confidence == "low"

    def test_largest_amount_as_total(self):
        result = parse_generic(SAMPLE_GENERIC_TEXT, [])
        # $235.00 is the largest amount in the text
        assert result.total_charges == Decimal("235.00")

    def test_extracts_date(self):
        result = parse_generic(SAMPLE_GENERIC_TEXT, [])
        # March 15, 2026 should be found
        assert result.service_date is not None
        assert result.service_date.year == 2026

    def test_provider_from_suffix(self):
        result = parse_generic(SAMPLE_GENERIC_TEXT, [])
        assert "MD" in result.provider_name or "Medical" in result.provider_name

    def test_returns_none_for_no_amounts(self):
        result = parse_generic("No dollar amounts here at all.", [])
        assert result is None

    def test_single_amount_text(self):
        result = parse_generic("Dr. Smith charged $150.00 for the visit.", [])
        assert result is not None
        assert result.total_charges == Decimal("150.00")


# ---------------------------------------------------------------------------
# Registry tests
# ---------------------------------------------------------------------------

class TestRegistry:

    def test_parsers_registered(self):
        ids = registered_parsers()
        assert "molitor" in ids
        assert "generic" in ids

    def test_molitor_before_generic(self):
        """Molitor should be tried before generic (more specific first)."""
        ids = registered_parsers()
        assert ids.index("molitor") < ids.index("generic")

    def test_register_decorator(self):
        """@register should add a parser to the registry."""
        initial_count = len(_REGISTRY)

        @register("test_only_parser")
        def _test_parser(raw_text, blocks):
            return None

        assert len(_REGISTRY) == initial_count + 1
        assert any(pid == "test_only_parser" for pid, _ in _REGISTRY)
        # Clean up
        _REGISTRY[:] = [(pid, fn) for pid, fn in _REGISTRY if pid != "test_only_parser"]


# ---------------------------------------------------------------------------
# Helper function tests
# ---------------------------------------------------------------------------

class TestHelpers:

    def test_parse_date_mdy(self):
        assert _parse_date("4/9/2026") == date(2026, 4, 9)

    def test_parse_date_padded(self):
        assert _parse_date("04/09/2026") == date(2026, 4, 9)

    def test_parse_date_invalid(self):
        assert _parse_date("not a date") is None

    def test_parse_decimal_basic(self):
        assert _parse_decimal("375.00") == Decimal("375.00")

    def test_parse_decimal_with_comma(self):
        assert _parse_decimal("1,234.56") == Decimal("1234.56")

    def test_parse_decimal_invalid(self):
        assert _parse_decimal("abc") is None


# ---------------------------------------------------------------------------
# Line item serialization (models)
# ---------------------------------------------------------------------------

class TestLineItemSerialization:

    def test_roundtrip(self):
        from flextrack.models import LineItem, ReceiptData
        li = LineItem("Panorex", Decimal("140.00"), date(2026, 4, 9), is_payment=False)
        d = li.to_dict()
        li2 = LineItem.from_dict(d)
        assert li2.description == li.description
        assert li2.amount == li.amount
        assert li2.date == li.date
        assert li2.is_payment == li.is_payment

    def test_receipt_data_line_items_json(self):
        from flextrack.models import LineItem, ReceiptData
        items = [
            LineItem("Visit", Decimal("150.00"), date(2026, 1, 1)),
            LineItem("Payment", Decimal("150.00"), date(2026, 1, 1), is_payment=True),
        ]
        # Just test serialization/deserialization
        import json
        json_str = json.dumps([li.to_dict() for li in items])
        restored = ReceiptData.line_items_from_json(json_str)
        assert len(restored) == 2
        assert restored[0].description == "Visit"
        assert restored[1].is_payment is True
