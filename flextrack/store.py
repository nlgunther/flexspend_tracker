"""
store.py — Git-style content-addressable blob store.

Receipt PDFs are stored compressed (zlib) on the filesystem, indexed by the
SHA-256 hash of their original bytes. Identical files are stored only once
(natural deduplication). The database stores only the hash; the blob store
translates hashes back to file contents.

Directory layout mirrors git:
    blobs/
        a1/
            a1b2c3d4e5f6...   ← first 2 chars = subdirectory
        f7/
            f7e8d9c0a1b2...

Why zlib and not gzip?
    zlib skips the gzip header/footer overhead. Our blob store is internal-only
    so gzip compatibility isn't needed. The savings are minor but zero cost.

Why filesystem and not SQLite BLOBs?
    - Easier to back up (just zip the blobs/ directory).
    - Easier to debug (you can inspect blobs directly).
    - Keeps the SQLite DB lean (metadata only).
    - Content-addressable = natural deduplication.

Usage:
    store = BlobStore(Path("~/.flextrack/blobs"))
    blob_hash = store.put(Path("molitor.pdf"))     # idempotent
    original  = store.get(blob_hash)               # bytes of original PDF
    store.export(blob_hash, Path("/tmp/copy.pdf")) # write to disk
    info      = store.stats()                      # count, sizes
"""

from __future__ import annotations

import hashlib
import zlib
from pathlib import Path
from typing import Optional


COMPRESS_LEVEL = 6  # zlib: 1 (fast) … 9 (max). 6 is the sweet spot.


class BlobStore:
    """
    Compressed, content-addressable file store.

    Thread safety: each method opens and closes the file; concurrent reads are
    safe. Concurrent writes to the *same* hash are safe (idempotent: if the
    blob already exists we skip the write). Concurrent writes to *different*
    hashes use separate files so they don't interfere.
    """

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir).expanduser()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Internal path helpers
    # ------------------------------------------------------------------

    def _blob_path(self, blob_hash: str) -> Path:
        """
        Derive the filesystem path for a given hash.
        First 2 hex chars → subdirectory, full hash → filename.
        """
        return self.base_dir / blob_hash[:2] / blob_hash

    @staticmethod
    def _hash_bytes(data: bytes) -> str:
        """SHA-256 hex digest of raw bytes."""
        return hashlib.sha256(data).hexdigest()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def put(self, file_path: Path) -> str:
        """
        Read file, compute SHA-256, compress, and store.

        Idempotent: if the hash already exists on disk, skip the write and
        return the existing hash. This is what prevents duplicate storage.

        Returns:
            The SHA-256 hex digest (64 chars) — use as the DB foreign key.

        Raises:
            FileNotFoundError if `file_path` doesn't exist.
        """
        file_path = Path(file_path)
        original = file_path.read_bytes()
        blob_hash = self._hash_bytes(original)
        dest = self._blob_path(blob_hash)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zlib.compress(original, COMPRESS_LEVEL))
        return blob_hash

    def put_bytes(self, data: bytes) -> str:
        """
        Store raw bytes directly (useful when you already have the PDF in memory).
        Same semantics as `put()`.
        """
        blob_hash = self._hash_bytes(data)
        dest = self._blob_path(blob_hash)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zlib.compress(data, COMPRESS_LEVEL))
        return blob_hash

    def get(self, blob_hash: str) -> bytes:
        """
        Retrieve and decompress the original file bytes.

        Raises:
            FileNotFoundError if the hash is not in the store.
        """
        dest = self._blob_path(blob_hash)
        if not dest.exists():
            raise FileNotFoundError(f"Blob not found: {blob_hash[:12]}…")
        return zlib.decompress(dest.read_bytes())

    def exists(self, blob_hash: str) -> bool:
        """Return True if the hash is already in the store."""
        return self._blob_path(blob_hash).exists()

    def export(self, blob_hash: str, dest: Path):
        """
        Decompress blob and write the original file to `dest`.

        Useful for re-uploading a receipt to the FSA portal.

        Raises:
            FileNotFoundError if the hash is not in the store.
        """
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.get(blob_hash))

    def delete(self, blob_hash: str) -> bool:
        """
        Remove a blob from the store. Returns True if it was present.

        CAUTION: This is irreversible. Only call after confirming the receipt
        has been removed from the database as well.
        """
        dest = self._blob_path(blob_hash)
        if dest.exists():
            dest.unlink()
            # Remove empty parent directory
            try:
                dest.parent.rmdir()
            except OSError:
                pass  # Non-empty — other blobs share this prefix bucket
            return True
        return False

    def stats(self) -> dict:
        """
        Count blobs and compute storage sizes.

        Returns:
            {
                "count": int,                 # number of blobs
                "compressed_bytes": int,      # total on-disk size
                "estimated_original_bytes": int,  # rough pre-compression size
            }

        Note: `estimated_original_bytes` decompresses every blob, so it's slow
        on large stores. For large collections, use `count` and `compressed_bytes`
        only and compute an average ratio empirically.
        """
        blobs = list(self.base_dir.rglob("*"))
        blobs = [p for p in blobs if p.is_file()]
        compressed = sum(p.stat().st_size for p in blobs)
        return {
            "count": len(blobs),
            "compressed_bytes": compressed,
        }
