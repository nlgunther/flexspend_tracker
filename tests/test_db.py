"""
tests/test_db.py — FlexTrackDB unit tests.

All tests use an in-memory SQLite DB via a tmp_path fixture.
Run with:  python -m pytest tests/test_db.py -v
"""

import pytest
from datetime import date
from decimal import Decimal
from pathlib import Path

from flextrack.db import FlexTrackDB
from flextrack.models import LineItem, ReceiptData


@pytest.fixture
def db(tmp_path):
    return FlexTrackDB(tmp_path / "test.db")


@pytest.fixture
def sample_receipt():
    """A minimal but complete ReceiptData for testing."""
    return ReceiptData(
        provider_name="Matthew L. Molitor, DDS, MS",
        provider_address="1759 Oak Avenue, Davis, CA 95616",
        provider_phone="(530)758-6420",
        patient_name="John Gunther",
        account_holder="Nicholas & Susanna Gunther",
        account_number="GU85",
        service_date=date(2026, 4, 9),
        service_end_date=None,
        line_items=[
            LineItem("Ceph/Headfilm",   Decimal("115.00"), date(2026, 4, 9)),
            LineItem("Panorex x-ray",   Decimal("140.00"), date(2026, 4, 9)),
            LineItem("Diagnostic Models", Decimal("120.00"), date(2026, 4, 9)),
            LineItem("Credit Card RH",  Decimal("375.00"), date(2026, 4, 9), is_payment=True),
        ],
        total_charges=Decimal("375.00"),
        total_payments=Decimal("375.00"),
        balance_due=Decimal("0.00"),
        statement_date=date(2026, 4, 9),
        raw_text="Molitor Orthodontics sample text",
        parser_id="molitor",
        parse_confidence="auto",
    )


# ------------------------------------------------------------------
# Receipt tests
# ------------------------------------------------------------------

def test_add_and_get_receipt(db, sample_receipt):
    rid = db.add_receipt(sample_receipt, "abc123", "molitor.pdf", 12345)
    assert len(rid) == 36  # UUID

    row = db.get_receipt(rid)
    assert row is not None
    assert row["provider_name"] == "Matthew L. Molitor, DDS, MS"
    assert row["patient_name"] == "John Gunther"
    assert row["total_charges"] == "375.00"
    assert row["balance_due"] == "0.00"
    assert row["parser_id"] == "molitor"


def test_duplicate_blob_hash_raises(db, sample_receipt):
    """Adding the same blob_hash twice should raise IntegrityError."""
    import sqlite3
    db.add_receipt(sample_receipt, "same_hash", "molitor.pdf", 100)
    with pytest.raises(sqlite3.IntegrityError):
        db.add_receipt(sample_receipt, "same_hash", "molitor2.pdf", 100)


def test_get_receipt_by_hash(db, sample_receipt):
    db.add_receipt(sample_receipt, "unique_hash_xyz", "molitor.pdf", 100)
    row = db.get_receipt_by_hash("unique_hash_xyz")
    assert row is not None
    assert row["filename"] == "molitor.pdf"


def test_update_receipt(db, sample_receipt):
    rid = db.add_receipt(sample_receipt, "hash1", "molitor.pdf", 100)
    db.update_receipt(rid, notes="Confirmed by Ken", parse_confidence="confirmed")
    row = db.get_receipt(rid)
    assert row["notes"] == "Confirmed by Ken"
    assert row["parse_confidence"] == "confirmed"


def test_update_receipt_bad_column_raises(db, sample_receipt):
    rid = db.add_receipt(sample_receipt, "hash2", "molitor.pdf", 100)
    with pytest.raises(ValueError):
        db.update_receipt(rid, evil_column="DROP TABLE receipts")


def test_list_receipts(db, sample_receipt):
    db.add_receipt(sample_receipt, "h1", "a.pdf", 100)
    # Second receipt with different service date
    r2 = ReceiptData(**{**sample_receipt.__dict__,
                        "service_date": date(2026, 3, 1)})
    db.add_receipt(r2, "h2", "b.pdf", 100)

    rows = db.list_receipts()
    assert len(rows) == 2
    # Newest first
    assert rows[0]["service_date"] == "2026-04-09"
    assert rows[1]["service_date"] == "2026-03-01"


def test_list_receipts_year_filter(db, sample_receipt):
    db.add_receipt(sample_receipt, "h1", "a.pdf", 100)
    r2 = ReceiptData(**{**sample_receipt.__dict__,
                        "service_date": date(2025, 12, 31)})
    db.add_receipt(r2, "h2", "b.pdf", 100)

    rows_2026 = db.list_receipts(year=2026)
    assert len(rows_2026) == 1
    assert rows_2026[0]["service_date"] == "2026-04-09"


# ------------------------------------------------------------------
# Claim tests
# ------------------------------------------------------------------

def test_create_and_get_claim(db, sample_receipt):
    rid = db.add_receipt(sample_receipt, "h1", "molitor.pdf", 100)
    cid = db.create_claim(
        receipt_ids=[rid],
        claim_amount=Decimal("375.00"),
        service_type="dental",
        claimant="Gunther, John",
        service_start=date(2026, 4, 9),
    )
    row = db.get_claim(cid)
    assert row is not None
    assert row["claim_amount"] == "375.00"
    assert row["service_type"] == "dental"
    assert row["status"] == "draft"

    rids = db.claim_receipt_ids(cid)
    assert rid in rids


def test_claim_receipt_link(db, sample_receipt):
    """A claim can be linked to multiple receipts."""
    r1 = db.add_receipt(sample_receipt, "h1", "a.pdf", 100)
    r2 = db.add_receipt(
        ReceiptData(**{**sample_receipt.__dict__}), "h2", "b.pdf", 100
    )
    cid = db.create_claim(
        receipt_ids=[r1, r2],
        claim_amount=Decimal("750.00"),
        service_type="dental",
        claimant="Gunther, Susanna",
        service_start=date(2026, 4, 9),
    )
    linked = db.claim_receipt_ids(cid)
    assert set(linked) == {r1, r2}


def test_unclaimed_receipts(db, sample_receipt):
    r1 = db.add_receipt(sample_receipt, "h1", "a.pdf", 100)
    r2 = db.add_receipt(
        ReceiptData(**{**sample_receipt.__dict__}), "h2", "b.pdf", 100
    )
    # Claim only r1
    db.create_claim(
        receipt_ids=[r1],
        claim_amount=Decimal("375.00"),
        service_type="dental",
        claimant="Gunther, John",
        service_start=date(2026, 4, 9),
    )
    unclaimed = db.unclaimed_receipts()
    assert len(unclaimed) == 1
    assert unclaimed[0]["id"] == r2


# ------------------------------------------------------------------
# Status transition tests
# ------------------------------------------------------------------

def test_valid_transition_draft_to_submitted(db, sample_receipt):
    rid = db.add_receipt(sample_receipt, "h1", "molitor.pdf", 100)
    cid = db.create_claim([rid], Decimal("375.00"), "dental", "Gunther, John",
                          date(2026, 4, 9))
    db.transition(cid, "submitted", note="Portal ref #001",
                  submitted_date="2026-04-09")
    row = db.get_claim(cid)
    assert row["status"] == "submitted"
    assert row["submitted_date"] == "2026-04-09"


def test_invalid_transition_raises(db, sample_receipt):
    rid = db.add_receipt(sample_receipt, "h1", "molitor.pdf", 100)
    cid = db.create_claim([rid], Decimal("375.00"), "dental", "Gunther, John",
                          date(2026, 4, 9))
    with pytest.raises(ValueError, match="Cannot transition"):
        db.transition(cid, "reimbursed")  # Can't jump draft → reimbursed


def test_full_lifecycle(db, sample_receipt):
    """
    Walk a claim through: draft → submitted → denied → resubmitted → reimbursed
    Verify status_log has an entry for each transition.
    """
    rid = db.add_receipt(sample_receipt, "h1", "molitor.pdf", 100)
    cid = db.create_claim([rid], Decimal("375.00"), "dental", "Gunther, John",
                          date(2026, 4, 9))

    db.transition(cid, "submitted",   note="First attempt")
    db.transition(cid, "denied",      note="Missing documentation",
                  denial_reason="Needs prior auth")
    db.transition(cid, "resubmitted", note="Added prior auth letter")
    db.transition(cid, "reimbursed",  note="Check #5678",
                  reimbursed_amount="375.00",
                  reimbursed_date="2026-05-01")

    row = db.get_claim(cid)
    assert row["status"] == "reimbursed"
    assert row["reimbursed_amount"] == "375.00"

    log = db.get_status_log(cid)
    statuses = [e["new_status"] for e in log]
    assert statuses == ["draft", "submitted", "denied", "resubmitted", "reimbursed"]


def test_terminal_status_no_further_transitions(db, sample_receipt):
    rid = db.add_receipt(sample_receipt, "h1", "molitor.pdf", 100)
    cid = db.create_claim([rid], Decimal("375.00"), "dental", "Gunther, John",
                          date(2026, 4, 9))
    db.transition(cid, "void")
    with pytest.raises(ValueError):
        db.transition(cid, "submitted")  # Terminal: void


def test_initial_status_submitted(db, sample_receipt):
    """create_claim with initial_status='submitted' works (for ft add --submit)."""
    rid = db.add_receipt(sample_receipt, "h1", "molitor.pdf", 100)
    cid = db.create_claim([rid], Decimal("375.00"), "dental", "Gunther, John",
                          date(2026, 4, 9), initial_status="submitted")
    row = db.get_claim(cid)
    assert row["status"] == "submitted"


# ------------------------------------------------------------------
# Notes and summary
# ------------------------------------------------------------------

def test_add_note_receipt(db, sample_receipt):
    rid = db.add_receipt(sample_receipt, "h1", "molitor.pdf", 100)
    db.add_note("receipts", rid, "First note")
    db.add_note("receipts", rid, "Second note")
    row = db.get_receipt(rid)
    assert "First note" in row["notes"]
    assert "Second note" in row["notes"]


def test_add_note_bad_table(db):
    with pytest.raises(ValueError):
        db.add_note("transactions", "some-id", "bad")


def test_summary_stats(db, sample_receipt):
    rid = db.add_receipt(sample_receipt, "h1", "molitor.pdf", 100)
    cid = db.create_claim([rid], Decimal("375.00"), "dental", "Gunther, John",
                          date(2026, 4, 9))
    db.transition(cid, "submitted")
    db.transition(cid, "reimbursed",
                  reimbursed_amount="375.00", reimbursed_date="2026-04-20")

    stats = db.summary_stats(2026)
    assert stats["total_receipts"] == 1
    assert stats["total_charges"] == Decimal("375.00")
    assert stats["total_reimbursed"] == Decimal("375.00")
    assert stats["counts_by_status"].get("reimbursed", 0) == 1
