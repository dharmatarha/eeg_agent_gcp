"""Offline unit tests for `scripts/package_rag_archive.py`."""

import os
import tarfile
import pytest

from scripts.package_rag_archive import package_chroma_archive


def test_package_chroma_archive_roundtrip_and_skips_hidden(tmp_path):
    chroma = tmp_path / "chroma_data"
    docstore = chroma / "docstore"
    docstore.mkdir(parents=True)
    (chroma / "chroma.sqlite3").write_bytes(b"SQLite-bytes")
    (docstore / "entry_1").write_bytes(b"parent-doc")
    (chroma / ".tmp_lock").write_bytes(b"ignore-me")

    out = tmp_path / "dist" / "chroma_data.tar.gz"
    count, total = package_chroma_archive(str(chroma), str(out))
    assert count == 2
    assert total == len(b"SQLite-bytes") + len(b"parent-doc")
    assert out.exists()

    with tarfile.open(out, "r:gz") as tf:
        names = sorted(tf.getnames())
    assert names == ["chroma.sqlite3", "docstore/entry_1"]


def test_package_chroma_archive_rejects_missing_sqlite_and_symlinks(tmp_path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(FileNotFoundError, match="chroma.sqlite3"):
        package_chroma_archive(str(empty_dir), str(tmp_path / "out.tar.gz"))

    sym_dir = tmp_path / "with_sym"
    sym_dir.mkdir()
    (sym_dir / "chroma.sqlite3").write_bytes(b"ok")
    os.symlink("/etc/passwd", sym_dir / "leak")
    with pytest.raises(ValueError, match="Symlink"):
        package_chroma_archive(str(sym_dir), str(tmp_path / "sym.tar.gz"))
