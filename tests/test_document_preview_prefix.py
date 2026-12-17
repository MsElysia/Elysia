import hashlib
import io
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

    def test_missing_or_invalid_worker_preview_fails_closed(self):
        valid_chunk = {
            "t": "hello",
            "m": {
                "source_id": "synthetic",
                "chunk_id": "synthetic:0",
            },
        }
        payloads = [
            {"page_count": 1, "char_count": 5, "chunks": [valid_chunk]},
            {"page_count": 1, "char_count": 5, "chunks": [valid_chunk], "preview_text": 123},
            {
                "page_count": 1,
                "char_count": 5,
                "chunks": [valid_chunk],
                "preview_text": "x" * (ingestion.PREVIEW_MAX_CHARS + 1),
            },
        ]
        for payload in payloads:
            with self.subTest(payload_type=type(payload.get("preview_text")).__name__):
                original = self.library._run_extract_worker
                self.library._run_extract_worker = lambda *_args, value=payload: value
                try:
                    with self.assertRaises(ingestion.ImportFailure):
                        self.library.preview_bytes("invalid.txt", b"hello")
                finally:
                    self.library._run_extract_worker = original


if __name__ == "__main__":
    unittest.main()
