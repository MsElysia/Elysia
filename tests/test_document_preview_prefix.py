import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from project_guardian import document_ingestion as ingestion


class _Memory:
    def __init__(self, root):
        self.filepath = str(Path(root) / "memory.json")
        self.memory_log = []
        self.max_memories = None

    def load_if_needed(self):
        return None


class _PersistentMemory(_Memory):
    def remember(self, thought, category, priority, metadata):
        self.memory_log.append({
            "thought": thought,
            "category": category,
            "priority": priority,
            "metadata": metadata,
        })
        Path(self.filepath).write_text(json.dumps(self.memory_log), encoding="utf-8")


class DocumentPreviewPrefixTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.memory = _Memory(self.root)
        self.library = ingestion.DocumentLibrary(self.memory)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_real_txt_worker_returns_faithful_bounded_prefix(self):
        prefix = "BEGIN-α\n" + "A" * 992
        raw = (prefix + " " * 1200 + "B" * 3500).encode("utf-8")
        normalized = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").strip()

        preview = self.library.preview_bytes("large.txt", raw)

        self.assertEqual(preview["preview_text"], normalized[:4000])
        self.assertEqual(len(preview["preview_text"]), 4000)
        self.assertEqual(preview["char_count"], len(normalized))
        self.assertEqual(self.memory.memory_log, [])
        self.assertEqual(list(self.library.root.iterdir()), [])

        source = "doc_" + hashlib.sha256(raw).hexdigest()
        source_path = self.root / "source.txt"
        source_path.write_bytes(raw)
        extracted = ingestion.extract_chunks(source_path, ".txt", source)
        self.assertNotIn("preview_text", extracted)
        starts = [metadata["start"] for _text, metadata in extracted["chunks"]]
        self.assertEqual(starts[:3], [0, 2000, 3000])
        for number, (text, metadata) in enumerate(extracted["chunks"]):
            self.assertEqual(metadata["chunk_number"], number)
            self.assertEqual(metadata["chunk_id"], f"{source}:{ingestion.VERSION}:{number}")
            self.assertEqual(metadata["end"] - metadata["start"], len(text))
            self.assertEqual(metadata["content_sha256"], hashlib.sha256(text.encode()).hexdigest())

    def test_short_unicode_and_line_endings_match_normalized_text(self):
        raw = "\ufeff  Héllo\r\nsecond\rthird  ".encode("utf-8")
        preview = self.library.preview_bytes("short.md", raw)
        self.assertEqual(preview["preview_text"], "Héllo\nsecond\nthird")
        self.assertLess(len(preview["preview_text"]), ingestion.PREVIEW_MAX_CHARS)

    def test_streamed_page_units_use_documented_separator_and_bound(self):
        parts = []
        size = 0
        size = ingestion._append_preview_unit(parts, size, "PAGE-ONE", False)
        size = ingestion._append_preview_unit(parts, size, "PAGE-TWO" + "Z" * 5000, True)
        preview = "".join(parts)
        self.assertTrue(preview.startswith("PAGE-ONE\n\nPAGE-TWO"))
        self.assertEqual(size, ingestion.PREVIEW_MAX_CHARS)
        self.assertEqual(len(preview), ingestion.PREVIEW_MAX_CHARS)

    def test_real_two_page_pdf_preview_preserves_page_separator(self):
        from reportlab.pdfgen import canvas

        pdf = io.BytesIO()
        document = canvas.Canvas(pdf)
        document.drawString(50, 750, "PAGE-ONE")
        document.showPage()
        document.drawString(50, 750, "PAGE-TWO")
        document.save()

        preview = self.library.preview_bytes("pages.pdf", pdf.getvalue())

        self.assertEqual(preview["page_count"], 2)
        self.assertEqual(preview["preview_text"], "PAGE-ONE\n\nPAGE-TWO")
        self.assertEqual(self.memory.memory_log, [])
        self.assertEqual(list(self.library.root.iterdir()), [])

    def test_real_md_csv_and_docx_preview_import_compatibility(self):
        from docx import Document

        word = io.BytesIO()
        document = Document()
        document.add_paragraph("DOCX-α")
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "LEFT"
        table.cell(0, 1).text = "RIGHT"
        document.save(word)
        cases = [
            ("notes.md", "  MD-α\r\nnext  ".encode("utf-8"), "MD-α\nnext"),
            ("rows.csv", b"name,value\r\nalpha,1\r\nbeta,2", "name,value\nalpha,1\nbeta,2"),
            ("guide.docx", word.getvalue(), "DOCX-α\nLEFT | RIGHT"),
        ]

        for index, (filename, raw, expected) in enumerate(cases):
            with self.subTest(filename=filename):
                memory = _PersistentMemory(self.root / f"format-{index}")
                library = ingestion.DocumentLibrary(memory)
                preview = library.preview_bytes(filename, raw)
                self.assertEqual(preview["preview_text"], expected)
                self.assertEqual(memory.memory_log, [])

                receipt = library.import_bytes(filename, raw)
                self.assertEqual(receipt["status"], "completed")
                self.assertEqual((library.root / receipt["managed_copy"]).read_bytes(), raw)
                self.assertNotIn("preview_text", receipt)

    def test_preview_sidecar_preserves_default_worker_envelope_at_exact_cap(self):
        raw = b"A" * 12000
        source = self.root / "boundary.txt"
        source.write_bytes(raw)
        default_output = self.root / "default.json"
        preview_output = self.root / "preview-worker.json"
        sidecar = self.root / "preview.json"

        default_payload = self.library._run_extract_worker(
            source, ".txt", default_output, len(raw)
        )
        self.assertNotIn("preview_text", default_payload)
        preview_payload = self.library._run_extract_worker(
            source, ".txt", preview_output, len(raw), preview_output=sidecar
        )

        self.assertEqual(default_output.read_bytes(), preview_output.read_bytes())
        self.assertEqual(preview_payload["preview_text"], "A" * 4000)
        self.assertLessEqual(sidecar.stat().st_size, ingestion.MAX_PREVIEW_OUTPUT_BYTES)

        exact_legacy_cap = default_output.stat().st_size
        original_cap = ingestion.MAX_WORKER_OUTPUT_BYTES
        ingestion.MAX_WORKER_OUTPUT_BYTES = exact_legacy_cap
        try:
            preview = self.library.preview_bytes("boundary.txt", raw)
            self.assertEqual(preview["preview_text"], "A" * 4000)

            memory = _PersistentMemory(self.root / "import")
            receipt = ingestion.DocumentLibrary(memory).import_bytes("boundary.txt", raw)
            self.assertEqual(receipt["status"], "completed")
            self.assertEqual(receipt["char_count"], len(raw))
        finally:
            ingestion.MAX_WORKER_OUTPUT_BYTES = original_cap

    def test_missing_malformed_or_oversized_preview_sidecar_fails_closed(self):
        sidecar = self.root / "preview.json"
        source = self.root / "source.txt"
        source.write_bytes(b"hello")
        sidecar.write_text("{", encoding="utf-8")
        with self.assertRaises(ingestion.ImportFailure):
            self.library._run_extract_worker(
                source,
                ".txt",
                self.root / "malformed-worker.json",
                5,
                preview_output=sidecar,
            )
        self.assertEqual(sidecar.read_text(encoding="utf-8"), "{")

        cases = [
            None,
            "{",
            json.dumps({"preview_text": 123}),
            json.dumps({"preview_text": ""}),
            json.dumps({"preview_text": "x" * (ingestion.PREVIEW_MAX_CHARS + 1)}),
            "x" * (ingestion.MAX_PREVIEW_OUTPUT_BYTES + 1),
        ]
        for value in cases:
            with self.subTest(value_type=type(value).__name__):
                sidecar.unlink(missing_ok=True)
                if value is not None:
                    sidecar.write_text(value, encoding="utf-8")
                with self.assertRaises(ingestion.ImportFailure):
                    ingestion._read_preview_output(sidecar)


if __name__ == "__main__":
    unittest.main()
