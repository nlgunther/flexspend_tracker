"""
tests/test_store.py — BlobStore unit tests.

These tests use only stdlib (no PyMuPDF, no real PDFs).
Run with:  python -m pytest tests/test_store.py -v
"""

import pytest
import zlib
from pathlib import Path

from flextrack.store import BlobStore


@pytest.fixture
def store(tmp_path):
    return BlobStore(tmp_path / "blobs")


def test_put_and_get_roundtrip(store, tmp_path):
    """Stored bytes survive compression and decompression intact."""
    data = b"%PDF-1.4 fake pdf content for testing"
    src = tmp_path / "test.pdf"
    src.write_bytes(data)

    blob_hash = store.put(src)
    assert len(blob_hash) == 64, "SHA-256 should be 64 hex chars"
    assert store.get(blob_hash) == data


def test_put_is_idempotent(store, tmp_path):
    """Putting the same file twice returns the same hash and stores once."""
    data = b"same content"
    src = tmp_path / "dup.pdf"
    src.write_bytes(data)

    h1 = store.put(src)
    h2 = store.put(src)
    assert h1 == h2

    # Only one blob file should exist
    all_files = list((store.base_dir).rglob("*"))
    blob_files = [f for f in all_files if f.is_file()]
    assert len(blob_files) == 1


def test_put_bytes(store):
    """put_bytes() stores raw bytes without needing a file."""
    data = b"raw bytes content"
    blob_hash = store.put_bytes(data)
    assert store.get(blob_hash) == data


def test_exists(store, tmp_path):
    """exists() returns False before put, True after."""
    data = b"check me"
    src = tmp_path / "check.pdf"
    src.write_bytes(data)

    blob_hash = BlobStore._hash_bytes(data)
    assert not store.exists(blob_hash)
    store.put(src)
    assert store.exists(blob_hash)


def test_export(store, tmp_path):
    """export() writes the original bytes to a destination file."""
    data = b"export test content"
    src = tmp_path / "src.pdf"
    src.write_bytes(data)
    blob_hash = store.put(src)

    dest = tmp_path / "exported" / "out.pdf"
    store.export(blob_hash, dest)
    assert dest.exists()
    assert dest.read_bytes() == data


def test_get_missing_raises(store):
    """get() on a non-existent hash raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError):
        store.get("a" * 64)


def test_blob_path_structure(store, tmp_path):
    """Blobs are stored in XX/XX... directory structure (like git)."""
    data = b"structure test"
    src = tmp_path / "struct.pdf"
    src.write_bytes(data)
    blob_hash = store.put(src)

    expected_dir = store.base_dir / blob_hash[:2]
    expected_file = expected_dir / blob_hash
    assert expected_dir.is_dir()
    assert expected_file.is_file()


def test_compressed_smaller_than_original(store, tmp_path):
    """Compressible content should be smaller on disk than the original."""
    # Highly compressible: repeated bytes
    data = b"A" * 10_000
    src = tmp_path / "compress.pdf"
    src.write_bytes(data)
    blob_hash = store.put(src)

    blob_file = store.base_dir / blob_hash[:2] / blob_hash
    compressed_size = blob_file.stat().st_size
    assert compressed_size < len(data)


def test_stats(store, tmp_path):
    """stats() returns correct blob count."""
    assert store.stats()["count"] == 0

    for i in range(3):
        src = tmp_path / f"file{i}.pdf"
        src.write_bytes(f"unique content {i}".encode())
        store.put(src)

    s = store.stats()
    assert s["count"] == 3
    assert s["compressed_bytes"] > 0


def test_delete(store, tmp_path):
    """delete() removes the blob and returns True; second call returns False."""
    data = b"to be deleted"
    src = tmp_path / "del.pdf"
    src.write_bytes(data)
    blob_hash = store.put(src)

    assert store.exists(blob_hash)
    assert store.delete(blob_hash) is True
    assert not store.exists(blob_hash)
    assert store.delete(blob_hash) is False
