"""
parsers/__init__.py — Parser registry, dispatcher, and PDF extraction utilities.

Architecture
------------
Each parser is a function with this signature:

    def parse_xyz(raw_text: str, blocks: list[TextBlock]) -> ReceiptData | None

It returns ReceiptData if it recognizes the document, None otherwise.
It may raise any exception to signal a parse error; the dispatcher catches and skips.

Registering a parser:

    from flextrack.parsers import register
    from flextrack.models import ReceiptData

    @register("my_provider")
    def parse_my_provider(raw_text, blocks):
        if "My Provider Name" not in raw_text:
            return None
        ...
        return ReceiptData(...)

The dispatcher tries parsers in registration order. The first non-None result wins.
Parsers in the registry are named (parser_id), and the winning parser_id is stamped
onto the returned ReceiptData.

Adding a new parser = one file, zero changes elsewhere.

TextBlock
---------
A lightweight named tuple so parsers can work with spatial block data if needed
(bbox = bounding box in PDF coordinates). Most parsers will only need `text`.

Extraction
----------
`extract_text(path)` → full page text via PyMuPDF (fitz).
`extract_blocks(path)` → list of TextBlock in reading order.

If PyMuPDF is not installed, a clear ImportError is raised with instructions.
"""

from __future__ import annotations

import importlib
import pkgutil
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from ..models import ReceiptData


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

class TextBlock(NamedTuple):
    """One text block extracted from a PDF page."""
    index: int          # Block number (0-based, reading order)
    text: str           # Block text (stripped)
    x0: float           # Left edge (PDF units)
    y0: float           # Top edge
    x1: float           # Right edge
    y1: float           # Bottom edge
    page: int           # 0-based page number


ParserFunc = Callable[[str, list[TextBlock]], Optional[ReceiptData]]


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_REGISTRY: list[tuple[str, ParserFunc]] = []


def register(parser_id: str):
    """
    Decorator that registers a parser function with the given ID.

    Usage:
        @register("acme_dental")
        def parse_acme(raw_text, blocks):
            ...
    """
    def decorator(fn: ParserFunc) -> ParserFunc:
        _REGISTRY.append((parser_id, fn))
        return fn
    return decorator


def registered_parsers() -> list[str]:
    """Return the IDs of all registered parsers (in priority order)."""
    return [pid for pid, _ in _REGISTRY]


# ---------------------------------------------------------------------------
# PDF extraction helpers
# ---------------------------------------------------------------------------

def _require_fitz():
    """Import fitz (PyMuPDF) with a helpful error if not installed."""
    try:
        import fitz  # noqa: F401 (just checking)
        return fitz
    except ImportError:
        raise ImportError(
            "PyMuPDF is required for PDF parsing.\n"
            "Install it with:  pip install pymupdf"
        )


def extract_text(file_path: Path) -> str:
    """
    Extract all text from a PDF as a single string (pages separated by formfeed).

    This is the fast path used for parser recognition heuristics and regex extraction.
    """
    fitz = _require_fitz()
    file_path = Path(file_path)
    with fitz.open(str(file_path)) as doc:
        return "\f".join(page.get_text() for page in doc)


def extract_blocks(file_path: Path) -> list[TextBlock]:
    """
    Extract text blocks from a PDF in reading order.

    Each block is a TextBlock with its text and bounding box.
    Useful for parsers that need spatial context (e.g., extracting the value to
    the right of a label, or distinguishing overlapping payment slips).

    Block numbers are global across the document (not per-page).
    """
    fitz = _require_fitz()
    file_path = Path(file_path)
    blocks: list[TextBlock] = []
    idx = 0
    with fitz.open(str(file_path)) as doc:
        for page_num, page in enumerate(doc):
            for b in page.get_text("blocks"):
                # b = (x0, y0, x1, y1, text, block_no, block_type)
                x0, y0, x1, y1, text, *_ = b
                text = text.strip()
                if text:
                    blocks.append(TextBlock(idx, text, x0, y0, x1, y1, page_num))
                    idx += 1
    return blocks


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def parse_receipt(file_path: Path) -> Optional[ReceiptData]:
    """
    Try each registered parser against the given PDF.

    Returns the first ReceiptData produced, with `parser_id` stamped on it.
    Returns None if no parser matches (caller should prompt for manual entry).

    Parser errors are caught and skipped silently — each parser is responsible
    for returning None when it doesn't recognize the format. Genuine errors
    within a parser that does recognize the format will also be skipped, which
    degrades gracefully but may hide bugs during development. Run with
    FLEXTRACK_DEBUG=1 to print parser exceptions.

    Usage:
        data = parse_receipt(Path("molitor.pdf"))
        if data is None:
            print("No parser matched — manual entry required")
        elif data.parse_confidence == "low":
            print("Generic parser used — please review fields")
    """
    import os
    debug = os.environ.get("FLEXTRACK_DEBUG", "").strip() not in ("", "0")

    file_path = Path(file_path)
    raw_text = extract_text(file_path)
    blocks = extract_blocks(file_path)

    for parser_id, parser_fn in _REGISTRY:
        try:
            result = parser_fn(raw_text, blocks)
            if result is not None:
                result.parser_id = parser_id
                return result
        except Exception as exc:
            if debug:
                print(f"[DEBUG] Parser '{parser_id}' raised: {exc}")
            continue

    return None  # No parser matched


# ---------------------------------------------------------------------------
# Auto-import all modules in this package so @register decorators run
# ---------------------------------------------------------------------------

def _import_all_parsers():
    """
    Import every module in the parsers package so their @register decorators fire.

    Called at module load time. New parsers are picked up automatically by
    dropping a .py file in this directory — no manual registration needed.

    Load order: 'generic' is always loaded last because it is the catch-all
    fallback. All provider-specific parsers load first (sorted alphabetically),
    so more specific parsers get priority over the generic one.
    """
    package_dir = Path(__file__).parent
    modules = sorted(
        name for _, name, _ in pkgutil.iter_modules([str(package_dir)])
        if not name.startswith("_") and name != "generic"
    )
    modules.append("generic")  # Always last — it matches anything with amounts

    for module_name in modules:
        full_name = f"{__package__}.{module_name}"
        try:
            importlib.import_module(full_name)
        except ImportError as e:
            # Don't hard-fail if a parser has an optional dependency missing.
            import warnings
            warnings.warn(f"Could not import parser module '{full_name}': {e}")


_import_all_parsers()
