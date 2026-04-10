"""
cli.py — FlexTrack command-line interface.

Entry point: `ft` (configured in pyproject.toml)

Command tree:
    ft add <file> [--submit]   Ingest a receipt PDF
    ft claim <receipt-id>      Create a claim from a receipt (interactive)
    ft submit <claim-id>       Mark claim as submitted
    ft reimburse <claim-id>    Mark claim as reimbursed
    ft deny <claim-id>         Mark claim as denied
    ft resubmit <claim-id>     Mark claim as resubmitted
    ft void <claim-id>         Void a claim
    ft receipts                List all receipts
    ft status [claim-id]       Show claim status (or all pending)
    ft summary                 Year-end summary
    ft export <claim-id>       Export receipt PDF(s) from blob store
    ft note <id> <text>        Add a note to a receipt or claim
    ft log <claim-id>          Show status history

ID handling: commands accept either a full UUID or a unique prefix (first 8 chars).

Rich is used for all table output. Confirm prompts use click.confirm().
"""

from __future__ import annotations

import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

import click
from rich.console import Console
from rich.table import Table
from rich import box

from .config import config
from .db import FlexTrackDB
from .store import BlobStore
from .parsers import parse_receipt, registered_parsers
from .models import ACTIVE_STATUSES, TERMINAL_STATUSES

console = Console()


# ---------------------------------------------------------------------------
# Shared context / lazy initialization
# ---------------------------------------------------------------------------

class _Context:
    """Lazily initialized DB + BlobStore, shared across commands in one invocation."""
    _db: Optional[FlexTrackDB] = None
    _store: Optional[BlobStore] = None

    @property
    def db(self) -> FlexTrackDB:
        if self._db is None:
            self._db = FlexTrackDB(config.db_path)
        return self._db

    @property
    def store(self) -> BlobStore:
        if self._store is None:
            self._store = BlobStore(config.blob_dir)
        return self._store


_ctx = _Context()


def _db() -> FlexTrackDB:
    return _ctx.db


def _store() -> BlobStore:
    return _ctx.store


# ---------------------------------------------------------------------------
# ID resolution helpers
# ---------------------------------------------------------------------------

def _resolve_id(table: str, prefix: str) -> str:
    """
    Resolve a UUID prefix to a full UUID.
    Accepts either a full UUID or at least 4 leading characters.
    Exits with an error if zero or multiple matches found.
    """
    import sqlite3
    db = _db()
    cur = db._conn.execute(
        f"SELECT id FROM {table} WHERE id LIKE ?", (prefix + "%",)
    )
    rows = cur.fetchall()
    if not rows:
        console.print(f"[red]No {table[:-1] if table.endswith('s') else table} "
                      f"found matching '{prefix}'[/red]")
        sys.exit(1)
    if len(rows) > 1:
        console.print(f"[red]Ambiguous prefix '{prefix}' — matches {len(rows)} records. "
                      f"Use more characters.[/red]")
        sys.exit(1)
    return rows[0]["id"]


def _resolve_receipt_or_claim(prefix: str) -> tuple[str, str]:
    """
    Return (table, full_id) for a prefix that could be a receipt or claim.
    Used by `ft note` which accepts either kind of ID.
    """
    db = _db()
    for table in ("receipts", "claims"):
        cur = db._conn.execute(
            f"SELECT id FROM {table} WHERE id LIKE ?", (prefix + "%",)
        )
        rows = cur.fetchall()
        if len(rows) == 1:
            return table, rows[0]["id"]
    console.print(f"[red]No receipt or claim found matching '{prefix}'[/red]")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

STATUS_STYLE = {
    "draft":       "yellow",
    "submitted":   "cyan",
    "reimbursed":  "green",
    "denied":      "red",
    "resubmitted": "blue",
    "void":        "dim",
}


def _status_markup(status: str) -> str:
    color = STATUS_STYLE.get(status, "white")
    return f"[{color}]{status}[/{color}]"


def _fmt_dec(v) -> str:
    """Format a Decimal (or None) as a dollar string."""
    if v is None:
        return "—"
    try:
        return f"${Decimal(str(v)):,.2f}"
    except (InvalidOperation, TypeError):
        return str(v)


def _show_receipt_table(rows, title="Receipts"):
    """Render a list of receipt DB rows as a Rich table."""
    t = Table(title=title, box=box.SIMPLE_HEAD, show_lines=False)
    t.add_column("ID",         style="dim", width=9)
    t.add_column("Date",       width=11)
    t.add_column("Provider",   min_width=20)
    t.add_column("Patient",    width=14)
    t.add_column("Charges",    justify="right", width=10)
    t.add_column("Balance",    justify="right", width=10)
    t.add_column("Parser",     width=10)
    t.add_column("Confidence", width=10)
    for r in rows:
        t.add_row(
            r["id"][:8],
            r["service_date"] or "—",
            (r["provider_name"] or "")[:30],
            (r["patient_name"] or "")[:14],
            _fmt_dec(r["total_charges"]),
            _fmt_dec(r["balance_due"]),
            r["parser_id"] or "—",
            r["parse_confidence"] or "—",
        )
    console.print(t)


def _show_claim_table(rows, title="Claims"):
    """Render a list of claim DB rows as a Rich table."""
    t = Table(title=title, box=box.SIMPLE_HEAD, show_lines=False)
    t.add_column("ID",       style="dim", width=9)
    t.add_column("Date",     width=11)
    t.add_column("Type",     width=9)
    t.add_column("Claimant", width=18)
    t.add_column("Amount",   justify="right", width=10)
    t.add_column("Status",   width=12)
    t.add_column("Reimbursed", justify="right", width=11)
    for r in rows:
        t.add_row(
            r["id"][:8],
            r["service_start"] or "—",
            r["service_type"] or "—",
            (r["claimant"] or "")[:18],
            _fmt_dec(r["claim_amount"]),
            _status_markup(r["status"]),
            _fmt_dec(r["reimbursed_amount"]),
        )
    console.print(t)


# ---------------------------------------------------------------------------
# Interactive field editor for parse results
# ---------------------------------------------------------------------------

def _confirm_receipt_data(data) -> dict:
    """
    Show parsed fields in a table and ask user to confirm or edit them.
    Returns a dict of any overridden values (empty = user confirmed as-is).
    """
    t = Table(title="Parsed Receipt Fields", box=box.ROUNDED)
    t.add_column("Field",  style="bold", width=22)
    t.add_column("Value")
    rows = [
        ("Provider",       data.provider_name),
        ("Address",        data.provider_address),
        ("Phone",          data.provider_phone),
        ("Patient",        data.patient_name),
        ("Account Holder", data.account_holder),
        ("Account #",      data.account_number),
        ("Service Date",   str(data.service_date)),
        ("Total Charges",  _fmt_dec(data.total_charges)),
        ("Total Payments", _fmt_dec(data.total_payments)),
        ("Balance Due",    _fmt_dec(data.balance_due)),
        ("Statement Date", str(data.statement_date)),
        ("Parser",         data.parser_id),
        ("Confidence",     data.parse_confidence),
    ]
    for field_name, value in rows:
        t.add_row(field_name, value or "[dim]—[/dim]")
    console.print(t)

    if data.parse_confidence == "low":
        console.print("[yellow]⚠  Generic parser used — confidence is LOW. "
                      "Please review carefully.[/yellow]")

    choice = click.prompt(
        "Does this look right?",
        type=click.Choice(["y", "n", "edit"], case_sensitive=False),
        default="y",
        show_choices=True,
    )
    overrides: dict = {}
    if choice == "n":
        console.print("[yellow]Receipt discarded. Nothing was saved.[/yellow]")
        sys.exit(0)
    if choice == "edit":
        console.print("[dim]Press Enter to keep the current value.[/dim]")
        editable = [
            ("provider_name", "Provider name"),
            ("provider_address", "Address"),
            ("provider_phone", "Phone"),
            ("patient_name", "Patient name"),
            ("account_holder", "Account holder"),
            ("account_number", "Account number"),
            ("service_date", "Service date (YYYY-MM-DD)"),
            ("total_charges", "Total charges"),
            ("balance_due", "Balance due"),
        ]
        for key, label in editable:
            current = str(getattr(data, key, "") or "")
            val = click.prompt(f"  {label}", default=current, show_default=True)
            if val != current:
                overrides[key] = val
        overrides["parse_confidence"] = "confirmed"
    return overrides


# ---------------------------------------------------------------------------
# CLI group
# ---------------------------------------------------------------------------

@click.group()
def cli():
    """FlexTrack — FSA/HSA receipt and reimbursement tracker."""
    pass


# ---------------------------------------------------------------------------
# ft add
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--submit", is_flag=True, help="Also create a claim in 'submitted' state.")
@click.option("--service-type", "-t",
              type=click.Choice(["dental","medical","vision","pharmacy","other"]),
              default=None, help="FSA service type (required with --submit).")
@click.option("--claimant", "-c", default=None,
              help=f"Claimant name. Default: {config.default_claimant!r}")
def add(file: Path, submit: bool, service_type: Optional[str],
        claimant: Optional[str]):
    """
    Ingest a receipt PDF: parse → store blob → save to database.

    Shows parsed fields and asks for confirmation before saving.
    Use --submit to immediately create a claim (saves a step when submitting same-day).

    Examples:
        ft add molitor.pdf
        ft add molitor.pdf --submit --service-type dental
    """
    db, store = _db(), _store()

    # Check for duplicate before parsing (fast path)
    raw_bytes = file.read_bytes()
    from .store import BlobStore
    blob_hash = BlobStore._hash_bytes(raw_bytes)
    existing = db.get_receipt_by_hash(blob_hash)
    if existing:
        console.print(f"[yellow]⚠  This file was already ingested "
                      f"(receipt {existing['id'][:8]}).[/yellow]")
        if not click.confirm("Proceed anyway?", default=False):
            sys.exit(0)

    # Parse
    console.print(f"[dim]Parsing {file.name} …[/dim]")
    data = parse_receipt(file)

    if data is None:
        console.print("[red]No parser could extract fields from this PDF.[/red]")
        console.print("Available parsers: " + ", ".join(registered_parsers()))
        console.print("Try running with FLEXTRACK_DEBUG=1 for details.")
        sys.exit(1)

    # Confirm / edit
    overrides = _confirm_receipt_data(data)

    # Apply any edits
    for key, val in overrides.items():
        if hasattr(data, key):
            cur = getattr(data, key)
            if isinstance(cur, Decimal):
                val = Decimal(val)
            elif isinstance(cur, date):
                val = date.fromisoformat(val)
            setattr(data, key, val)

    # Store blob
    stored_hash = store.put(file)
    file_size   = file.stat().st_size

    # Save receipt
    receipt_id = db.add_receipt(data, stored_hash, file.name, file_size)
    console.print(f"[green]✓ Receipt saved.[/green] ID: {receipt_id[:8]}")

    # Optionally create a claim immediately
    if submit:
        _do_create_claim(db, receipt_id, data, service_type, claimant,
                         initial_status="submitted")
    else:
        console.print(
            f"[dim]Run [bold]ft claim {receipt_id[:8]}[/bold] "
            f"to create a claim when ready.[/dim]"
        )


# ---------------------------------------------------------------------------
# ft claim
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("receipt_id")
def claim(receipt_id: str):
    """
    Create a claim from an existing receipt (interactive prompts).

    Maps directly to American Fidelity form fields:
    service_type, claimant, service_start, pay_to, provider_name.

    Example:
        ft claim a1b2c3d4
    """
    db = _db()
    full_id  = _resolve_id("receipts", receipt_id)
    row = db.get_receipt(full_id)
    if row is None:
        console.print(f"[red]Receipt not found: {receipt_id}[/red]")
        sys.exit(1)

    # Show the receipt being claimed
    console.print(f"\n[bold]Creating claim for receipt {full_id[:8]}[/bold]")
    console.print(f"  Provider:  {row['provider_name']}")
    console.print(f"  Patient:   {row['patient_name']}")
    console.print(f"  Charges:   {_fmt_dec(row['total_charges'])}\n")

    from .models import ReceiptData
    data_stub = type("_", (), {
        "provider_name": row["provider_name"],
        "account_number": row["account_number"],
        "service_date": date.fromisoformat(row["service_date"]) if row["service_date"] else date.today(),
        "total_charges": Decimal(row["total_charges"] or "0"),
    })()
    _do_create_claim(db, full_id, data_stub, service_type=None, claimant=None)


def _do_create_claim(db: FlexTrackDB, receipt_id: str, data,
                     service_type: Optional[str], claimant: Optional[str],
                     initial_status: str = "draft"):
    """Shared logic for creating a claim (used by both `add` and `claim`)."""
    if service_type is None:
        service_type = click.prompt(
            "Service type",
            type=click.Choice(["dental","medical","vision","pharmacy","other"]),
            default="dental",
        )
    claimant = claimant or click.prompt(
        "Claimant",
        default=config.default_claimant or (config.claimants[0] if config.claimants else ""),
        show_default=True,
    )
    pay_to = click.prompt(
        "Reimburse to",
        type=click.Choice(["me", "provider"]),
        default="me",
    )
    amount_default = str(getattr(data, "total_charges", "0.00"))
    amount_str = click.prompt("Claim amount", default=amount_default)
    try:
        claim_amount = Decimal(amount_str.replace("$", "").replace(",", ""))
    except InvalidOperation:
        console.print("[red]Invalid amount.[/red]")
        sys.exit(1)

    service_start = getattr(data, "service_date", date.today())
    if isinstance(service_start, str):
        service_start = date.fromisoformat(service_start)

    claim_id = db.create_claim(
        receipt_ids=[receipt_id],
        claim_amount=claim_amount,
        service_type=service_type,
        claimant=claimant,
        service_start=service_start,
        pay_to=pay_to,
        provider_name=getattr(data, "provider_name", ""),
        account_number=getattr(data, "account_number", ""),
        initial_status=initial_status,
    )
    console.print(
        f"[green]✓ Claim created[/green] ({initial_status}). "
        f"ID: {claim_id[:8]}"
    )
    return claim_id


# ---------------------------------------------------------------------------
# Status transition commands
# ---------------------------------------------------------------------------

def _transition_command(name: str, new_status: str, note_prompt: str):
    """
    Factory that produces a Click command for a status transition.
    Avoids copy-pasting the same structure for submit/reimburse/deny/etc.
    """
    @cli.command(name=name)
    @click.argument("claim_id")
    @click.option("--note", "-n", default="", help="Optional note.")
    @click.option("--amount", "-a", default=None,
                  help="Reimbursed amount (for 'reimburse' only).")
    @click.option("--date", "txn_date", default=None,
                  help="Date of action (YYYY-MM-DD, default: today).")
    def _cmd(claim_id, note, amount, txn_date):
        db = _db()
        full_id = _resolve_id("claims", claim_id)
        row = db.get_claim(full_id)
        if not note and note_prompt:
            note = click.prompt(note_prompt, default="", show_default=False)
        extra = {}
        if new_status == "submitted":
            extra["submitted_date"] = txn_date or date.today().isoformat()
        elif new_status == "reimbursed":
            if not amount:
                cur_amount = row["claim_amount"] if row else "0"
                amount = click.prompt("Reimbursed amount", default=cur_amount)
            extra["reimbursed_amount"] = amount.replace("$", "").replace(",", "")
            extra["reimbursed_date"] = txn_date or date.today().isoformat()
        elif new_status == "denied":
            reason = click.prompt("Denial reason", default="")
            extra["denial_reason"] = reason
        try:
            db.transition(full_id, new_status, note=note, **extra)
            console.print(f"[green]✓ Claim {full_id[:8]} → {new_status}[/green]")
        except ValueError as e:
            console.print(f"[red]Error: {e}[/red]")
            sys.exit(1)

    _cmd.__doc__ = f"Mark a claim as {new_status}."
    return _cmd


_submit_cmd     = _transition_command("submit",     "submitted",   "Note (e.g., portal ref #)")
_reimburse_cmd  = _transition_command("reimburse",  "reimbursed",  "Note (e.g., check #)")
_deny_cmd       = _transition_command("deny",       "denied",      "")
_resubmit_cmd   = _transition_command("resubmit",   "resubmitted", "Note")
_void_cmd       = _transition_command("void",       "void",        "Reason for voiding")


# ---------------------------------------------------------------------------
# ft receipts
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--year", "-y", default=None, type=int,
              help="Filter to a plan year (e.g., 2026).")
@click.option("--unclaimed", is_flag=True, help="Show only receipts with no claim.")
def receipts(year: Optional[int], unclaimed: bool):
    """List all receipts (optionally filtered by year or unclaimed status)."""
    db = _db()
    if unclaimed:
        rows = db.unclaimed_receipts(year=year)
        title = "Unclaimed Receipts"
    else:
        rows = db.list_receipts(year=year)
        title = "All Receipts"
    if not rows:
        console.print("[dim]No receipts found.[/dim]")
        return
    _show_receipt_table(rows, title=title)


# ---------------------------------------------------------------------------
# ft status
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("claim_id", required=False)
@click.option("--year", "-y", default=None, type=int)
@click.option("--all", "show_all", is_flag=True, help="Include terminal statuses.")
def status(claim_id: Optional[str], year: Optional[int], show_all: bool):
    """
    Show claim status.

    With no arguments: show all active (non-terminal) claims.
    With a claim ID: show that claim's detail plus its linked receipt(s).
    """
    db = _db()
    if claim_id:
        full_id = _resolve_id("claims", claim_id)
        row = db.get_claim(full_id)
        if not row:
            console.print(f"[red]Claim not found: {claim_id}[/red]")
            sys.exit(1)
        # Detail view
        console.print(f"\n[bold]Claim {full_id[:8]}[/bold]")
        for k in ("status","service_type","claimant","service_start","claim_amount",
                  "pay_to","provider_name","account_number","submitted_date",
                  "reimbursed_amount","reimbursed_date","denial_reason","notes"):
            v = row[k]
            if v:
                console.print(f"  {k:22s}: {v}")
        rids = db.claim_receipt_ids(full_id)
        console.print(f"  {'Receipts':22s}: {', '.join(r[:8] for r in rids)}")
    else:
        # List active claims
        filter_status = None if show_all else None
        rows = db.list_claims(year=year)
        if not show_all:
            rows = [r for r in rows if r["status"] in ACTIVE_STATUSES]
        if not rows:
            console.print("[dim]No active claims. Use --all to include terminal.[/dim]")
            return
        _show_claim_table(rows, title="Active Claims" if not show_all else "All Claims")


# ---------------------------------------------------------------------------
# ft summary
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--year", "-y", default=None, type=int,
              help="Plan year (default: current year).")
def summary(year: Optional[int]):
    """
    Year-end summary: expenses, claims by status, unclaimed receipts.

    Shows FSA balance utilization if annual_election is configured.
    """
    db = _db()
    year = year or config.plan_year_start.year

    stats = db.summary_stats(year)
    unclaimed = db.unclaimed_receipts(year=year)

    console.print(f"\n[bold]FSA Summary — {year}[/bold]  "
                  f"[dim](administrator: {config.administrator})[/dim]\n")

    # Financial overview
    t = Table(box=box.SIMPLE, show_header=False, padding=(0, 2))
    t.add_column("Label", style="bold", width=30)
    t.add_column("Value", justify="right")

    t.add_row("Total receipts ingested",   str(stats["total_receipts"]))
    t.add_row("Total medical charges",     _fmt_dec(stats["total_charges"]))
    t.add_row("Total claimed",             _fmt_dec(stats["total_claimed"]))
    t.add_row("Total reimbursed",          _fmt_dec(stats["total_reimbursed"]))

    remaining = stats["total_charges"] - stats["total_reimbursed"]
    t.add_row("Unreimbursed charges",      _fmt_dec(remaining))

    if config.annual_election:
        utilized = stats["total_reimbursed"] / config.annual_election * 100
        t.add_row("FSA election",              _fmt_dec(config.annual_election))
        t.add_row("FSA utilization",           f"{utilized:.1f}%")

    console.print(t)

    # Claims by status
    console.print("\n[bold]Claims by Status:[/bold]")
    for status_name, cnt in sorted(stats["counts_by_status"].items()):
        console.print(f"  {_status_markup(status_name):30s} {cnt}")

    # Unclaimed receipts
    if unclaimed:
        console.print(f"\n[yellow bold]⚠  {len(unclaimed)} unclaimed receipt(s):[/yellow bold]")
        _show_receipt_table(unclaimed, title="Unclaimed Receipts")
    else:
        console.print("\n[green]✓ No unclaimed receipts.[/green]")


# ---------------------------------------------------------------------------
# ft export
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("claim_id")
@click.option("--dest", "-d", default=".", type=click.Path(file_okay=False),
              help="Destination directory (default: current directory).")
def export(claim_id: str, dest: str):
    """
    Export receipt PDF(s) for a claim from the blob store.

    Useful for re-uploading to the FSA portal after a denial.

    Example:
        ft export a1b2c3d4 --dest ~/Desktop/fsa-claim/
    """
    db, store = _db(), _store()
    full_id = _resolve_id("claims", claim_id)
    rids = db.claim_receipt_ids(full_id)
    if not rids:
        console.print("[red]No receipts linked to this claim.[/red]")
        sys.exit(1)
    dest_dir = Path(dest).expanduser()
    dest_dir.mkdir(parents=True, exist_ok=True)
    for rid in rids:
        row = db.get_receipt(rid)
        if row is None:
            continue
        out_path = dest_dir / row["filename"]
        store.export(row["blob_hash"], out_path)
        console.print(f"[green]✓ Exported:[/green] {out_path}")


# ---------------------------------------------------------------------------
# ft note
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("record_id")
@click.argument("text")
def note(record_id: str, text: str):
    """
    Append a note to a receipt or claim.

    Example:
        ft note a1b2c3d4 "Submitted via AF portal, reference #AF-2026-001"
    """
    table, full_id = _resolve_receipt_or_claim(record_id)
    _db().add_note(table, full_id, text)
    console.print(f"[green]✓ Note added to {table[:-1]} {full_id[:8]}.[/green]")


# ---------------------------------------------------------------------------
# ft log
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("claim_id")
def log(claim_id: str):
    """Show the full status history for a claim (oldest-first audit trail)."""
    db = _db()
    full_id = _resolve_id("claims", claim_id)
    entries = db.get_status_log(full_id)
    if not entries:
        console.print("[dim]No status history found.[/dim]")
        return
    t = Table(title=f"Status Log — {full_id[:8]}", box=box.SIMPLE_HEAD)
    t.add_column("#",        width=4)
    t.add_column("When",     width=21)
    t.add_column("Transition", width=25)
    t.add_column("Note")
    for e in entries:
        old = e["old_status"] or "—"
        new = e["new_status"]
        t.add_row(
            str(e["id"]),
            e["changed_at"][:19].replace("T", " "),
            f"{_status_markup(old)} → {_status_markup(new)}",
            e["note"] or "",
        )
    console.print(t)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    cli()


if __name__ == "__main__":
    main()
