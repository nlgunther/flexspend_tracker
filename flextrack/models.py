"""
models.py — FlexTrack data structures.

All domain objects are plain dataclasses with no I/O or business logic.
Keeping models pure makes them easy to test, serialize, and pass between layers.

Money is always Decimal — never float.
Dates are always datetime.date — never strings at the model layer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional


# ---------------------------------------------------------------------------
# Receipt-level structures
# ---------------------------------------------------------------------------

@dataclass
class LineItem:
    """One line on a provider statement (charge or payment)."""
    description: str          # "Ceph/Headfilm", "Credit Card RH"
    amount: Decimal           # Positive for charges, positive for payments too
    date: date                # Service or payment date
    is_payment: bool = False  # True → this line reduces the balance

    def to_dict(self) -> dict:
        return {
            "description": self.description,
            "amount": str(self.amount),
            "date": self.date.isoformat(),
            "is_payment": self.is_payment,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "LineItem":
        return cls(
            description=d["description"],
            amount=Decimal(d["amount"]),
            date=date.fromisoformat(d["date"]),
            is_payment=d.get("is_payment", False),
        )


@dataclass
class ReceiptData:
    """
    Parsed content of a single receipt file.

    Produced by a parser plugin and stored (mostly) as columns in the receipts
    table.  The `line_items` list is serialized to JSON for storage.

    `parse_confidence` values:
        'auto'      — parser ran without errors and matched with high confidence
        'low'       — generic fallback; user should confirm fields
        'confirmed' — user has reviewed and confirmed the fields
        'manual'    — user entered all fields manually
    """
    provider_name: str
    provider_address: str
    provider_phone: str
    patient_name: str
    account_holder: str
    account_number: str
    service_date: date                    # Earliest service date in line items
    service_end_date: Optional[date]
    line_items: list[LineItem]
    total_charges: Decimal                # Sum of non-payment lines
    total_payments: Decimal               # Sum of payment lines
    balance_due: Decimal                  # total_charges − total_payments
    statement_date: date
    raw_text: str                         # Full extracted PDF text (for debugging)
    parser_id: str = "unknown"            # Set by dispatcher after successful parse
    parse_confidence: str = "auto"        # 'auto' | 'low' | 'confirmed' | 'manual'

    # Convenience -------------------------------------------------------

    def line_items_json(self) -> str:
        """Serialize line items to JSON string for SQLite storage."""
        return json.dumps([li.to_dict() for li in self.line_items])

    @staticmethod
    def line_items_from_json(s: str) -> list[LineItem]:
        """Deserialize line items from JSON string."""
        return [LineItem.from_dict(d) for d in json.loads(s or "[]")]


# ---------------------------------------------------------------------------
# Claim-level structures
# ---------------------------------------------------------------------------

# Valid status transitions. Any state can also go → 'void'.
VALID_TRANSITIONS: dict[str, set[str]] = {
    "draft":       {"submitted", "void"},
    "submitted":   {"reimbursed", "denied", "void"},
    "denied":      {"resubmitted", "void"},
    "resubmitted": {"reimbursed", "denied", "void"},
    "reimbursed":  set(),          # Terminal
    "void":        set(),          # Terminal
}

TERMINAL_STATUSES = {"reimbursed", "void"}
ACTIVE_STATUSES   = {"draft", "submitted", "denied", "resubmitted"}


@dataclass
class StatusEntry:
    """One row in the status_log table (append-only audit trail)."""
    id: Optional[int]          # AUTOINCREMENT — None before INSERT
    claim_id: str
    old_status: Optional[str]
    new_status: str
    note: str
    changed_at: str            # ISO 8601 timestamp string


@dataclass
class Claim:
    """
    One FSA/HSA reimbursement claim.

    A claim may cover multiple receipts (see claim_receipts join table).
    Fields map directly to the American Fidelity claim form fields so a future
    Playwright automation can read them without any transformation.
    """
    id: str
    claim_amount: Decimal
    service_type: str          # "dental" | "vision" | "medical" | "pharmacy" | ...
    claimant: str              # "Gunther, John" (portal dropdown format)
    service_start: date
    service_end: Optional[date]
    pay_to: str                # "me" | "provider"
    provider_name: str
    account_number: str
    comments: str
    status: str                # Current status (denormalized from status_log)
    submitted_date: Optional[date]
    reimbursed_date: Optional[date]
    reimbursed_amount: Optional[Decimal]
    denial_reason: str
    notes: str
    created_at: str
    updated_at: str
    receipt_ids: list[str] = field(default_factory=list)  # Populated by db.py

    def can_transition_to(self, new_status: str) -> bool:
        allowed = VALID_TRANSITIONS.get(self.status, set())
        return new_status in (allowed | {"void"})
