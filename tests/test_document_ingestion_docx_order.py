from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest
from docx import Document

from project_guardian import document_ingestion as ingestion


def _save_interleaved(path: Path) -> str:
    document = Document()
    document.add_paragraph("A")
    first = document.add_table(rows=1, cols=2)
    first.cell(0, 0).text = "B"
    first.cell(0, 1).text = "C"
    document.add_paragraph("D")
    second = document.add_table(rows=1, cols=2)
    second.cell(0, 0).text = "E"
    second.cell(0, 1).text = "F"
    document.add_paragraph("G")
    document.save(path)
    return "A\nB | C\nD\nE | F\nG"


def _joined_chunks(result: dict) -> str:
    chunks = result["chunks"]
    if not chunks:
        return ""
    end = max(meta["end"] for _text, meta in chunks)
    rebuilt = [None] * end
    for text, meta in chunks:
        for offset, char in enumerate(text, meta["start"]):
            existing = rebuilt[offset]
            assert existing in (None, char)
            rebuilt[offset] = char
    assert all(char is not None for char in rebuilt)
    return "".join(rebuilt)


def test_interleaved_paragraphs_and_tables_keep_body_order(tmp_path: Path):
    path = tmp_path / "interleaved.docx"
    expected = _save_interleaved(path)
    source_before = path.read_bytes()
    source_id = "doc_" + hashlib.sha256(source_before).hexdigest()

    pages = ingestion.extract(path, ".docx")
    result = ingestion.extract_chunks(path, ".docx", source_id)

    assert pages == [expected]
    assert _joined_chunks(result) == expected
    assert result["char_count"] == len(expected)
    assert result["page_count"] == 1
    assert path.read_bytes() == source_before
    for text, meta in result["chunks"]:
        assert meta["source_id"] == source_id
        assert meta["content_sha256"] == hashlib.sha256(text.encode()).hexdigest()
        assert meta["end"] - meta["start"] == len(text)


def test_docx_body_order_handles_rows_blanks_unicode_and_single_kinds(tmp_path: Path):
    mixed = tmp_path / "mixed.docx"
    document = Document()
    document.add_paragraph("Before café")
    document.add_paragraph("")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "α"
    table.cell(0, 1).text = "β"
    table.cell(1, 0).text = ""
    table.cell(1, 1).text = "Straße"
    document.add_paragraph("After 東京")
    document.save(mixed)
    assert ingestion.extract(mixed, ".docx") == [
        "Before café\n\nα | β\n | Straße\nAfter 東京"
    ]

    paragraphs = tmp_path / "paragraphs.docx"
    document = Document()
    document.add_paragraph("One")
    document.add_paragraph("Two")
    document.save(paragraphs)
    assert ingestion.extract(paragraphs, ".docx") == ["One\nTwo"]

    tables = tmp_path / "tables.docx"
    document = Document()
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "1"
    table.cell(0, 1).text = "2"
    table.cell(1, 0).text = "3"
    table.cell(1, 1).text = "4"
    document.save(tables)
    assert ingestion.extract(tables, ".docx") == ["1 | 2\n3 | 4"]


def test_ordered_docx_chunks_keep_overlap_offsets_hashes_and_caps(tmp_path: Path, monkeypatch):
    path = tmp_path / "chunks.docx"
    document = Document()
    document.add_paragraph("P" * 1050)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "TABLE-α"
    table.cell(0, 1).text = "TABLE-β"
    document.add_paragraph("Z" * 1150)
    document.save(path)
    expected = "P" * 1050 + "\nTABLE-α | TABLE-β\n" + "Z" * 1150
    source_id = "doc_test"

    result = ingestion.extract_chunks(path, ".docx", source_id)
    assert _joined_chunks(result) == expected
    assert [meta["start"] for _text, meta in result["chunks"]] == [0, 1000, 2000]
    for text, meta in result["chunks"]:
        assert text == expected[meta["start"] : meta["end"]]
        assert meta["content_sha256"] == hashlib.sha256(text.encode()).hexdigest()
        assert meta["processing_version"] == ingestion.VERSION

    monkeypatch.setattr(ingestion, "MAX_EXTRACTED_CHARS", 10)
    with pytest.raises(ingestion.ImportFailure, match="resource limit"):
        ingestion.extract(path, ".docx")
    with pytest.raises(ingestion.ImportFailure, match="resource limit"):
        ingestion.extract_chunks(path, ".docx", source_id)


def test_worker_output_keeps_order_and_non_docx_behavior(tmp_path: Path):
    path = tmp_path / "worker.docx"
    expected = _save_interleaved(path)
    raw = path.read_bytes()
    output = tmp_path / "output.json"
    completed = subprocess.run(
        [sys.executable, "-B", str(Path(ingestion.__file__).resolve()), str(path), ".docx", str(output)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert "error" not in payload
    chunks = [(item["t"], item["m"]) for item in payload["chunks"]]
    assert _joined_chunks({"chunks": chunks}) == expected
    assert payload["char_count"] == len(expected)
    assert path.read_bytes() == raw

    text_path = tmp_path / "plain.txt"
    text_path.write_bytes(b"line one\r\nline two")
    assert ingestion.extract(text_path, ".txt") == ["line one\nline two"]
    text_result = ingestion.extract_chunks(text_path, ".txt", "doc_text")
    assert _joined_chunks(text_result) == "line one\nline two"
