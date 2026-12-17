from __future__ import annotations

import hashlib
import io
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


def _chunked_docx_bytes() -> bytes:
    document = Document()
    document.add_paragraph("A" * 1050)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "TABLE-α"
    table.cell(0, 1).text = "TABLE-β"
    document.add_paragraph("Z" * 1150)
    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


def _memory(path: Path):
    memory_module = pytest.importorskip("project_guardian.memory")
    return memory_module.MemoryCore(
        str(path), enable_timeline_logging=False, enable_vector_search=False
    )


def _failed_receipt(source: str, filename: str) -> dict:
    return {
        "source_id": source,
        "filename": filename,
        "status": "failed",
        "attempt": 1,
        "processing_version": ingestion.VERSION,
    }


def _rows_for(path: Path, source: str):
    return ingestion.extract_chunks(path, ".docx", source)["chunks"]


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


def test_incompatible_legacy_partial_retry_fails_before_new_chunks(tmp_path: Path):
    raw = _chunked_docx_bytes()
    source = "doc_" + hashlib.sha256(raw).hexdigest()
    document_path = tmp_path / "source.docx"
    document_path.write_bytes(raw)
    current_rows = _rows_for(document_path, source)

    document = Document(document_path)
    legacy_text = "\n".join(
        [paragraph.text for paragraph in document.paragraphs]
        + [
            " | ".join(cell.text for cell in row.cells)
            for table in document.tables
            for row in table.rows
        ]
    ).strip()
    legacy_rows = ingestion.chunks([legacy_text], source)
    assert legacy_rows[0] != current_rows[0]

    memory_path = tmp_path / "memory.json"
    memory = _memory(memory_path)
    old_text, old_meta = legacy_rows[0]
    memory.remember(
        old_text,
        category="document_chunk",
        priority=0.8,
        metadata=dict(old_meta, filename="old-name.docx"),
    )
    memory.remember(
        "Document import failed",
        category="document_source",
        priority=0.8,
        metadata=_failed_receipt(source, "old-name.docx"),
    )
    before = json.loads(memory_path.read_text(encoding="utf-8"))

    library = ingestion.DocumentLibrary(_memory(memory_path))
    with pytest.raises(ingestion.ImportFailure, match="recovery before retry"):
        library.import_bytes("renamed.docx", raw)

    saved = json.loads(memory_path.read_text(encoding="utf-8"))
    chunks = [entry for entry in saved if entry.get("category") == "document_chunk"]
    assert [(entry["thought"], entry["metadata"]) for entry in chunks] == [
        (old_text, dict(old_meta, filename="old-name.docx"))
    ]
    assert not any(
        entry.get("metadata", {}).get("status") == "completed"
        for entry in saved
        if entry.get("category") == "document_source"
    )
    assert len(saved) == len(before) + 2  # processing and explicit failed receipt only
    assert (library.root / f"{source}.docx").read_bytes() == raw


def test_same_version_partial_retry_and_rename_complete_consistently(tmp_path: Path, monkeypatch):
    raw = _chunked_docx_bytes()
    source = "doc_" + hashlib.sha256(raw).hexdigest()
    memory_path = tmp_path / "memory.json"
    library = ingestion.DocumentLibrary(_memory(memory_path))
    original_save = library._save
    failed = False

    def fail_before_second_chunk(category, text, meta):
        nonlocal failed
        if category == "document_chunk" and meta["chunk_number"] == 1 and not failed:
            failed = True
            raise OSError("synthetic interrupted import")
        return original_save(category, text, meta)

    monkeypatch.setattr(library, "_save", fail_before_second_chunk)
    with pytest.raises(ingestion.ImportFailure):
        library.import_bytes("first.docx", raw)

    restored = ingestion.DocumentLibrary(_memory(memory_path))
    receipt = restored.import_bytes("renamed.docx", raw)
    assert receipt["status"] == "completed"
    assert receipt["filename"] == "renamed.docx"
    assert not receipt["duplicate"]

    source_path = restored.root / f"{source}.docx"
    expected = _rows_for(source_path, source)
    durable = json.loads(memory_path.read_text(encoding="utf-8"))
    actual = [
        (entry["thought"], entry["metadata"])
        for entry in durable
        if entry.get("category") == "document_chunk"
        and entry.get("metadata", {}).get("source_id") == source
    ]
    actual.sort(key=lambda row: row[1]["chunk_number"])
    assert [text for text, _meta in actual] == [text for text, _meta in expected]
    for (text, meta), (wanted_text, wanted) in zip(actual, expected):
        assert text == wanted_text
        for field in ingestion._CHUNK_IDENTITY_FIELDS:
            assert meta[field] == wanted[field]
    assert _joined_chunks({"chunks": actual}) == _joined_chunks({"chunks": expected})
    assert source_path.read_bytes() == raw
    assert ingestion.DocumentLibrary(_memory(memory_path)).import_bytes(
        "third-name.docx", raw
    )["duplicate"]


def test_completed_legacy_receipt_remains_an_unchanged_duplicate(tmp_path: Path):
    raw = _chunked_docx_bytes()
    source = "doc_" + hashlib.sha256(raw).hexdigest()
    document_path = tmp_path / "source.docx"
    document_path.write_bytes(raw)
    document = Document(document_path)
    legacy_text = "\n".join(
        [paragraph.text for paragraph in document.paragraphs]
        + [
            " | ".join(cell.text for cell in row.cells)
            for table in document.tables
            for row in table.rows
        ]
    ).strip()
    old_text, old_meta = ingestion.chunks([legacy_text], source)[0]

    memory_path = tmp_path / "memory.json"
    memory = _memory(memory_path)
    memory.remember(
        old_text,
        category="document_chunk",
        priority=0.8,
        metadata=dict(old_meta, filename="completed.docx"),
    )
    completed = dict(
        _failed_receipt(source, "completed.docx"),
        status="completed",
        chunk_count=3,
        sha256=hashlib.sha256(raw).hexdigest(),
    )
    memory.remember(
        "Document chunks persisted and verified",
        category="document_source",
        priority=0.8,
        metadata=completed,
    )
    before = memory_path.read_bytes()

    receipt = ingestion.DocumentLibrary(_memory(memory_path)).import_bytes(
        "renamed.docx", raw
    )
    assert receipt == dict(completed, duplicate=True)
    assert memory_path.read_bytes() == before


@pytest.mark.parametrize("conflict", ["metadata", "unexpected"])
def test_conflicting_partial_chunk_identity_fails_closed(tmp_path: Path, conflict: str):
    raw = _chunked_docx_bytes()
    source = "doc_" + hashlib.sha256(raw).hexdigest()
    document_path = tmp_path / "source.docx"
    document_path.write_bytes(raw)
    text, meta = _rows_for(document_path, source)[0]
    bad_meta = dict(meta, filename="first.docx")
    if conflict == "metadata":
        bad_meta["start"] += 1
    else:
        bad_meta["chunk_id"] = f"{source}:{ingestion.VERSION}:unexpected"
        bad_meta["chunk_number"] = 99

    memory_path = tmp_path / "memory.json"
    memory = _memory(memory_path)
    memory.remember(text, category="document_chunk", priority=0.8, metadata=bad_meta)
    memory.remember(
        "Document import failed",
        category="document_source",
        priority=0.8,
        metadata=_failed_receipt(source, "first.docx"),
    )
    library = ingestion.DocumentLibrary(_memory(memory_path))
    with pytest.raises(ingestion.ImportFailure, match="recovery before retry"):
        library.import_bytes("retry.docx", raw)
    chunks = [
        entry
        for entry in json.loads(memory_path.read_text(encoding="utf-8"))
        if entry.get("category") == "document_chunk"
    ]
    assert len(chunks) == 1
    assert chunks[0]["metadata"] == bad_meta


def test_durable_chunk_content_is_checked_before_completion(tmp_path: Path, monkeypatch):
    raw = _chunked_docx_bytes()
    memory_path = tmp_path / "memory.json"
    library = ingestion.DocumentLibrary(_memory(memory_path))
    original_save = library._save
    changed = False

    def corrupt_durable_readback(category, text, meta):
        nonlocal changed
        original_save(category, text, meta)
        if (category == "document_source" and meta.get("status") == "processing"
                and meta.get("progress_pct") == 100 and not changed):
            changed = True
            saved = json.loads(memory_path.read_text(encoding="utf-8"))
            chunk = next(entry for entry in saved if entry.get("category") == "document_chunk")
            chunk["thought"] += "stale"
            memory_path.write_text(json.dumps(saved, indent=2), encoding="utf-8")
            library.memory._primary_digest = hashlib.sha256(memory_path.read_bytes()).digest()

    monkeypatch.setattr(library, "_save", corrupt_durable_readback)
    with pytest.raises(ingestion.ImportFailure, match="Durable chunk verification failed"):
        library.import_bytes("durable.docx", raw)
    assert changed
    assert not any(receipt["status"] == "completed" for receipt in library.receipts())
