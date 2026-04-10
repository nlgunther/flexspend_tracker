"""
db.py — FlexTrack SQLite database layer.

Single class `FlexTrackDB` owns all schema creation and CRUD operations.
No SQL leaks into other modules.

Conventions:
  - _now()          → ISO 8601 timestamp string; single source of truth for timestamps.
  - Decimal values  → stored as TEXT, restored via Decimal(row["col"]).
  - date values     → stored as ISO 8601 TEXT, restored via date.fromisoformat().
  - All UPDATE paths set updated_at explicitly (DEFAULT CURRENT_TIMESTAMP only
    fires on INSERT).
  - Dynamic UPDATE uses a column whitelist to prevent SQL injection.

Usage:
    db = FlexTrackDB("~/.flextrack/flextrack.db")
    receipt_id = db.add_receipt(receipt_data, blob_hash, filename, file_size)
    claim_id   = db.create_claim(claim_data, [receipt_id])
    db.transition(claim_id, "submitted", note="Submitted via AF portal")
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Optional

from .models import (
    Claim, ReceiptData, StatusEntry, VALID_TRANSITIONS
)


# Columns we allow in dynamic UPDATE calls (injection guard).
_RECEIPT_UPDATE_COLS = {
    "provider_name", "provider_address", "provider_phone", "patient_name",
    "account_holder", "account_number", "service_date", "service_end_date",
    "total_charges", "total_payments", "balance_due", "statement_date",
    "line_items", "parser_id", "parse_confidence", "raw_text", "notes", "tags",
}

_CLAIM_UPDATE_COLS = {
    "claim_amount", "service_type", "claimant", "service_start", "service_end",
    "pay_to", "provider_name", "account_number", "comments", "status",
    "submitted_date", "reimbursed_date", "reimbursed_amount", "denial_reason", "notes",
}

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS receipts (
    id               TEXT PRIMARY KEY,
    blob_hash        TEXT NOT NULL UNIQUE,
    filename         TEXT NOT NULL,
    file_size        INTEGER,
    mime_type        TEXT DEFAULT 'application/pdf',

    -- Extracted fields
    provider_name    TEXT,
    provider_address TEXT,
    provider_phone   TEXT,
    patient_name     TEXT,
    account_holder   TEXT,
    account_number   TEXT,
    service_date     TEXT,
    service_end_date TEXT,
    total_charges    TEXT,
    total_payments   TEXT,
    balance_due      TEXT,
    statement_date   TEXT,
    line_items       TEXT DEFAULT '[]',

    -- Parser metadata
    parser_id        TEXT,
    parse_confidence TEXT DEFAULT 'auto',
    raw_text         TEXT,

    -- User fields
    notes            TEXT DEFAULT '',
    tags             TEXT DEFAULT '[]',

    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claims (
    id               TEXT PRIMARY KEY,
    claim_amount     TEXT NOT NULL,

    -- FSA form fields
    service_type     TEXT,
    claimant         TEXT,
    service_start    TEXT NOT NULL,
    service_end      TEXT,
    pay_to           TEXT DEFAULT 'me',
    provider_name    TEXT,
    account_number   TEXT,
    comments         TEXT DEFAULT '',

    -- Status (denormalized from status_log for fast queries)
    status           TEXT DEFAULT 'draft',
    submitted_date   TEXT,
    reimbursed_date  TEXT,
    reimbursed_amount TEXT,
    denial_reason    TEXT DEFAULT '',

    notes            TEXT DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claim_receipts (
    claim_id   TEXT NOT NULL REFERENCES claims(id),
    receipt_id TEXT NOT NULL REFERENCES receipts(id),
    PRIMARY KEY (claim_id, receipt_id)
);

CREATE TABLE IF NOT EXISTS status_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id   TEXT NOT NULL REFERENCES claims(id),
    old_status TEXT,
    new_status TEXT NOT NULL,
    note       TEXT DEFAULT '',
    changed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_status_log_claim    ON status_log(claim_id);
CREATE INDEX IF NOT EXISTS idx_receipts_svc_date   ON receipts(service_date);
CREATE INDEX IF NOT EXISTS idx_claims_status        ON claims(status);
CREATE INDEX IF NOT EXISTS idx_claims_svc_start     ON claims(service_start);
"""


class FlexTrackDB:
    """
    All database access for FlexTrack.

    Instantiate once per process; the connection is kept open.

        db = FlexTrackDB(Path("~/.flextrack/flextrack.db"))

    All write methods are transactional (commit on success, rollback on error).
    """

    def __init__(self, db_path: Path):
        db_path = Path(db_path).expanduser()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        self._apply_schema()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _now() -> str:
        """ISO 8601 UTC timestamp. Single source of truth for all timestamps."""
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _new_id() -> str:
        return str(uuid.uuid4())

    def _apply_schema(self):
        """Idempotently create tables and indexes."""
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def _opt_date(self, d: Optional[date]) -> Optional[str]:
        """Convert optional date to ISO string for storage."""
        return d.isoformat() if d else None

    def _opt_dec(self, v: Optional[Decimal]) -> Optional[str]:
        return str(v) if v is not None else None

    def _safe_update(self, table: str, record_id: str,
                     updates: dict, whitelist: set[str]):
        """
        Generic UPDATE with column whitelist guard.

        `updates` keys must all be in `whitelist`; unknown columns raise ValueError.
        `updated_at` is automatically added.
        """
        bad = set(updates) - whitelist
        if bad:
            raise ValueError(f"Unknown column(s) for {table}: {bad}")
        updates["updated_at"] = self._now()
        clauses = ", ".join(f"{col} = ?" for col in updates)
        sql = f"UPDATE {table} SET {clauses} WHERE id = ?"
        self._conn.execute(sql, list(updates.values()) + [record_id])
        self._conn.commit()

    # ------------------------------------------------------------------
    # Receipts
    # ------------------------------------------------------------------

    def add_receipt(self, data: ReceiptData, blob_hash: str,
                    filename: str, file_size: int) -> str:
        """
        Insert a parsed receipt. Returns the new receipt UUID.
        Raises sqlite3.IntegrityError if blob_hash already exists (duplicate file).
        """
        rid = self._new_id()
        now = self._now()
        self._conn.execute("""
            INSERT INTO receipts (
                id, blob_hash, filename, file_size,
                provider_name, provider_address, provider_phone,
                patient_name, account_holder, account_number,
                service_date, service_end_date,
                total_charges, total_payments, balance_due, statement_date,
                line_items, parser_id, parse_confidence, raw_text,
                notes, tags, created_at, updated_at
            ) VALUES (
                ?,?,?,?,  ?,?,?,  ?,?,?,  ?,?,  ?,?,?,?,  ?,?,?,?,  ?,?,?,?
            )
        """, (
            rid, blob_hash, filename, file_size,
            data.provider_name, data.provider_address, data.provider_phone,
            data.patient_name, data.account_holder, data.account_number,
            self._opt_date(data.service_date),
            self._opt_date(data.service_end_date),
            str(data.total_charges), str(data.total_payments),
            str(data.balance_due),
            self._opt_date(data.statement_date),
            data.line_items_json(),
            data.parser_id, data.parse_confidence, data.raw_text,
            "", "[]", now, now,
        ))
        self._conn.commit()
        return rid

    def update_receipt(self, receipt_id: str, **kwargs):
        """
        Partial update of a receipt row.
        Only columns in _RECEIPT_UPDATE_COLS are accepted.

        Example:
            db.update_receipt(rid, notes="Confirmed by Ken", parse_confidence="confirmed")
        """
        self._safe_update("receipts", receipt_id, kwargs, _RECEIPT_UPDATE_COLS)

    def get_receipt(self, receipt_id: str) -> Optional[sqlite3.Row]:
        """Fetch a single receipt row by UUID (or None if not found)."""
        cur = self._conn.execute(
            "SELECT * FROM receipts WHERE id = ?", (receipt_id,)
        )
        return cur.fetchone()

    def get_receipt_by_hash(self, blob_hash: str) -> Optional[sqlite3.Row]:
        """Look up a receipt by its blob hash (for dedup detection)."""
        cur = self._conn.execute(
            "SELECT * FROM receipts WHERE blob_hash = ?", (blob_hash,)
        )
        return cur.fetchone()

    def list_receipts(self, year: Optional[int] = None) -> list[sqlite3.Row]:
        """
        List all receipts, optionally filtered to a plan year.
        Results are ordered by service_date descending (newest first).
        """
        if year:
            cur = self._conn.execute("""
                SELECT * FROM receipts
                WHERE service_date >= ? AND service_date < ?
                ORDER BY service_date DESC
            """, (f"{year}-01-01", f"{year + 1}-01-01"))
        else:
            cur = self._conn.execute(
                "SELECT * FROM receipts ORDER BY service_date DESC"
            )
        return cur.fetchall()

    def unclaimed_receipts(self, year: Optional[int] = None) -> list[sqlite3.Row]:
        """
        Receipts that have no associated claim (the "you forgot these" list).
        Optionally scoped to a single plan year.
        """
        base = """
            SELECT r.* FROM receipts r
            WHERE r.id NOT IN (
                SELECT receipt_id FROM claim_receipts
            )
        """
        if year:
            cur = self._conn.execute(
                base + " AND r.service_date >= ? AND r.service_date < ?"
                     + " ORDER BY r.service_date DESC",
                (f"{year}-01-01", f"{year + 1}-01-01")
            )
        else:
            cur = self._conn.execute(base + " ORDER BY r.service_date DESC")
        return cur.fetchall()

    # ------------------------------------------------------------------
    # Claims
    # ------------------------------------------------------------------

    def create_claim(self, receipt_ids: list[str], claim_amount: Decimal,
                     service_type: str, claimant: str,
                     service_start: date, service_end: Optional[date] = None,
                     pay_to: str = "me", provider_name: str = "",
                     account_number: str = "", comments: str = "",
                     initial_status: str = "draft") -> str:
        """
        Create a claim and link it to one or more receipts.
        Returns new claim UUID.

        `initial_status` can be 'draft' (default) or 'submitted' for the
        ft add --submit shortcut.
        """
        cid = self._new_id()
        now = self._now()
        self._conn.execute("""
            INSERT INTO claims (
                id, claim_amount, service_type, claimant,
                service_start, service_end, pay_to,
                provider_name, account_number, comments,
                status, notes, created_at, updated_at
            ) VALUES (?,?,?,?, ?,?,?,  ?,?,?,  ?,?,?,?)
        """, (
            cid, str(claim_amount), service_type, claimant,
            service_start.isoformat(),
            service_end.isoformat() if service_end else None,
            pay_to, provider_name, account_number, comments,
            initial_status, "", now, now,
        ))
        # Link receipts
        self._conn.executemany(
            "INSERT INTO claim_receipts (claim_id, receipt_id) VALUES (?, ?)",
            [(cid, rid) for rid in receipt_ids]
        )
        # Seed the status log
        self._conn.execute("""
            INSERT INTO status_log (claim_id, old_status, new_status, note, changed_at)
            VALUES (?, NULL, ?, ?, ?)
        """, (cid, initial_status, "Created", now))
        self._conn.commit()
        return cid

    def get_claim(self, claim_id: str) -> Optional[sqlite3.Row]:
        cur = self._conn.execute("SELECT * FROM claims WHERE id = ?", (claim_id,))
        return cur.fetchone()

    def list_claims(self, status: Optional[str] = None,
                    year: Optional[int] = None) -> list[sqlite3.Row]:
        """List claims, optionally filtered by status and/or plan year."""
        conditions, params = [], []
        if status:
            conditions.append("status = ?")
            params.append(status)
        if year:
            conditions.append("service_start >= ? AND service_start < ?")
            params += [f"{year}-01-01", f"{year + 1}-01-01"]
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        cur = self._conn.execute(
            f"SELECT * FROM claims {where} ORDER BY service_start DESC", params
        )
        return cur.fetchall()

    def claim_receipt_ids(self, claim_id: str) -> list[str]:
        """Return the receipt IDs linked to a claim."""
        cur = self._conn.execute(
            "SELECT receipt_id FROM claim_receipts WHERE claim_id = ?", (claim_id,)
        )
        return [row["receipt_id"] for row in cur.fetchall()]

    def transition(self, claim_id: str, new_status: str, note: str = "",
                   **extra_fields) -> None:
        """
        Transition a claim to a new status.

        Validates the transition against VALID_TRANSITIONS. Appends a status_log
        entry. Updates the denormalized `status` column plus any extra_fields
        (e.g., submitted_date, reimbursed_amount).

        Raises ValueError for invalid transitions.

        Example:
            db.transition(cid, "submitted",
                          note="Portal ref #ABC", submitted_date="2026-04-09")
            db.transition(cid, "reimbursed",
                          reimbursed_amount="375.00",
                          reimbursed_date="2026-04-20")
        """
        row = self._conn.execute(
            "SELECT status FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"Claim not found: {claim_id}")

        old_status = row["status"]
        allowed = VALID_TRANSITIONS.get(old_status, set()) | {"void"}
        if new_status not in allowed:
            raise ValueError(
                f"Cannot transition from '{old_status}' → '{new_status}'. "
                f"Allowed: {sorted(allowed) or '(terminal)'}"
            )

        now = self._now()
        updates = {"status": new_status, **extra_fields}
        self._safe_update("claims", claim_id, updates, _CLAIM_UPDATE_COLS)

        self._conn.execute("""
            INSERT INTO status_log (claim_id, old_status, new_status, note, changed_at)
            VALUES (?, ?, ?, ?, ?)
        """, (claim_id, old_status, new_status, note, now))
        self._conn.commit()

    def get_status_log(self, claim_id: str) -> list[sqlite3.Row]:
        """Full audit trail for a claim, oldest-first."""
        cur = self._conn.execute("""
            SELECT * FROM status_log WHERE claim_id = ? ORDER BY id ASC
        """, (claim_id,))
        return cur.fetchall()

    def add_note(self, table: str, record_id: str, note: str):
        """
        Append a note to a receipt or claim.
        `table` must be 'receipts' or 'claims'.
        """
        if table not in ("receipts", "claims"):
            raise ValueError(f"Invalid table: {table}")
        now = self._now()
        self._conn.execute(
            f"UPDATE {table} SET notes = notes || ?, updated_at = ? WHERE id = ?",
            (("\n" if note else "") + note, now, record_id)
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Summary / reporting queries
    # ------------------------------------------------------------------

    def summary_stats(self, year: int) -> dict:
        """
        Aggregate stats for a plan year.

        Returns a dict with:
            total_receipts, total_charges, total_claimed, total_reimbursed,
            counts_by_status  (dict of status → count)
        """
        start, end = f"{year}-01-01", f"{year + 1}-01-01"

        # Receipt totals
        rec = self._conn.execute("""
            SELECT COUNT(*) AS cnt,
                   SUM(CAST(total_charges AS REAL)) AS charges
            FROM receipts WHERE service_date >= ? AND service_date < ?
        """, (start, end)).fetchone()

        # Claim totals by status
        rows = self._conn.execute("""
            SELECT status, COUNT(*) AS cnt,
                   SUM(CAST(claim_amount AS REAL)) AS amt
            FROM claims WHERE service_start >= ? AND service_start < ?
            GROUP BY status
        """, (start, end)).fetchall()

        counts_by_status = {r["status"]: r["cnt"] for r in rows}
        claimed  = sum(Decimal(str(r["amt"] or 0)) for r in rows
                       if r["status"] not in ("void",))
        reimbursed = self._conn.execute("""
            SELECT SUM(CAST(reimbursed_amount AS REAL))
            FROM claims WHERE status = 'reimbursed'
              AND service_start >= ? AND service_start < ?
        """, (start, end)).fetchone()[0] or 0

        return {
            "total_receipts":   rec["cnt"] or 0,
            "total_charges":    Decimal(str(rec["charges"] or 0)),
            "total_claimed":    claimed,
            "total_reimbursed": Decimal(str(reimbursed)),
            "counts_by_status": counts_by_status,
        }

    def close(self):
        self._conn.close()
