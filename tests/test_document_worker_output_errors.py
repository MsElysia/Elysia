"""Regression coverage for malformed document extraction-worker output."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from project_guardian import document_ingestion as ingestion
from project_guardian.document_ingestion import DocumentLibrary, ImportFailure
from project_guardian.memory import MemoryCore


def _memory(path: Path) -> MemoryCore:
    return MemoryCore(
        filepath=str(path),
        timeline_memory=None,
        enable_timeline_logging=False,
        enable_vector_search=False,
    )


class DocumentWorkerOutputErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.memory_path = self.root / "memory.json"
        self.library = DocumentLibrary(_memory(self.memory_path))
        self.original = self.root / "input.txt"
        self.original.write_bytes(b"Verified turbine service note.")

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _worker_with_output(self, payload: bytes):
        def completed(command, **kwargs):
            Path(command[-1]).write_bytes(payload)
            return subprocess.CompletedProcess(command, 0)

        return mock.patch.object(ingestion.subprocess, "run", side_effect=completed)

    def _worker_with_payload(self, payload):
        return self._worker_with_output(
            json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        )

    def _run_payload(self, payload: bytes):
        output = self.root / "worker-output.json"
        if output.exists():
            output.unlink()
        with self._worker_with_output(payload):
            return self.library._run_extract_worker(
                self.original, ".txt", output, self.original.stat().st_size
            )

    def test_decode_json_and_shape_failures_are_actionable_import_failures(self):
        cases = {
            "invalid_utf8": b"\xffprivate-worker-bytes",
            "truncated_json": b'{"chunks":[',
            "non_object": b"[]",
            "missing_chunks": b"{}",
            "object_chunks": b'{"chunks":{}}',
            "empty_chunks": b'{"chunks":[]}',
            "invalid_chunk": b'{"chunks":[{"t":7,"m":null}]}',
        }
        for name, payload in cases.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(
                    ImportFailure,
                    r"^Extraction produced malformed output; retry is safe$",
                ) as raised:
                    self._run_payload(payload)
                self.assertNotIn("private-worker-bytes", str(raised.exception))

    def test_valid_worker_error_remains_actionable(self):
        payload = json.dumps({"error": "PDF exceeds 300 pages"}).encode("utf-8")
        with self.assertRaisesRegex(ImportFailure, r"^PDF exceeds 300 pages$"):
            self._run_payload(payload)

    def test_metadata_mutations_fail_before_preview_or_persistence(self):
        template_output = self.root / "template-output.json"
        template = self.library._run_extract_worker(
            self.original, ".txt", template_output, self.original.stat().st_size
        )

        def mutate(name, action):
            payload = deepcopy(template)
            action(payload)
            return name, payload

        cases = [
            mutate("missing_page_count", lambda p: p.pop("page_count")),
            mutate("string_page_count", lambda p: p.__setitem__("page_count", "1")),
            mutate("bool_page_count", lambda p: p.__setitem__("page_count", True)),
            mutate("zero_page_count", lambda p: p.__setitem__("page_count", 0)),
            mutate("too_many_pages", lambda p: p.__setitem__("page_count", 301)),
            mutate("missing_char_count", lambda p: p.pop("char_count")),
            mutate("negative_char_count", lambda p: p.__setitem__("char_count", -1)),
            mutate("bool_char_count", lambda p: p.__setitem__("char_count", False)),
            mutate(
                "too_many_chars",
                lambda p: p.__setitem__("char_count", ingestion.MAX_EXTRACTED_CHARS + 1),
            ),
            mutate(
                "missing_source",
                lambda p: p["chunks"][0]["m"].pop("source_id"),
            ),
            mutate(
                "wrong_source",
                lambda p: p["chunks"][0]["m"].__setitem__("source_id", "doc_wrong"),
            ),
            mutate(
                "missing_content_digest",
                lambda p: p["chunks"][0]["m"].pop("content_sha256"),
            ),
            mutate(
                "wrong_content_digest",
                lambda p: p["chunks"][0]["m"].__setitem__("content_sha256", "0" * 64),
            ),
            mutate(
                "list_page",
                lambda p: p["chunks"][0]["m"].__setitem__("page", [1]),
            ),
            mutate(
                "page_past_count",
                lambda p: p["chunks"][0]["m"].__setitem__("page", 2),
            ),
            mutate(
                "negative_start",
                lambda p: p["chunks"][0]["m"].__setitem__("start", -1),
            ),
            mutate(
                "bool_start",
                lambda p: p["chunks"][0]["m"].__setitem__("start", False),
            ),
            mutate(
                "reversed_offsets",
                lambda p: p["chunks"][0]["m"].__setitem__("end", 0),
            ),
            mutate(
                "wrong_text_span",
                lambda p: p["chunks"][0]["m"].__setitem__(
                    "end", p["chunks"][0]["m"]["end"] + 1
                ),
            ),
            mutate(
                "missing_chunk_number",
                lambda p: p["chunks"][0]["m"].pop("chunk_number"),
            ),
            mutate(
                "bool_chunk_number",
                lambda p: p["chunks"][0]["m"].__setitem__("chunk_number", False),
            ),
            mutate(
                "wrong_chunk_id",
                lambda p: p["chunks"][0]["m"].__setitem__("chunk_id", "wrong:0"),
            ),
            mutate(
                "duplicate_chunk_id",
                lambda p: p["chunks"].append(deepcopy(p["chunks"][0])),
            ),
            mutate(
                "wrong_version",
                lambda p: p["chunks"][0]["m"].__setitem__(
                    "processing_version", "document-v0"
                ),
            ),
            mutate(
                "wrong_trust",
                lambda p: p["chunks"][0]["m"].__setitem__("trust", "trusted"),
            ),
            mutate(
                "whitespace_text",
                lambda p: p["chunks"][0].__setitem__("t", "   "),
            ),
            mutate(
                "unencodable_text",
                lambda p: p["chunks"][0].__setitem__("t", "\ud800"),
            ),
        ]

        raw = self.original.read_bytes()
        for name, payload in cases:
            for operation in ("preview", "import"):
                with self.subTest(name=name, operation=operation):
                    path = self.root / f"{name}-{operation}.json"
                    library = DocumentLibrary(_memory(path))
                    with self._worker_with_payload(payload):
                        with self.assertRaisesRegex(
                            ImportFailure,
                            r"^Extraction produced malformed output; retry is safe$",
                        ):
                            if operation == "preview":
                                library.preview_bytes("service.txt", raw)
                            else:
                                library.import_bytes("service.txt", raw)
                    self.assertFalse(any(
                        e.get("category") == "document_chunk"
                        for e in library.memory.memory_log
                    ))
                    self.assertFalse(any(
                        receipt.get("status") == "completed"
                        for receipt in library.receipts()
                    ))
                    self.assertEqual(list(library.root.glob(".extract-*")), [])

    def test_sparse_pages_gaps_and_overlapping_chunks_remain_valid(self):
        source = "doc_" + hashlib.sha256(self.original.read_bytes()).hexdigest()
        texts = ("Alpha turbine", "turbine service", "Final note")
        spans = ((1, 0, 13), (1, 5, 20), (3, 29, 39))
        rows = []
        for number, (text, (page, start, end)) in enumerate(zip(texts, spans)):
            rows.append({
                "t": text,
                "m": {
                    "source_id": source,
                    "chunk_id": f"{source}:{ingestion.VERSION}:{number}",
                    "chunk_number": number,
                    "page": page,
                    "start": start,
                    "end": end,
                    "processing_version": ingestion.VERSION,
                    "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    "trust": "untrusted_document",
                },
            })
        payload = {"page_count": 3, "char_count": 35, "chunks": rows}
        self.assertEqual(
            self._run_payload(json.dumps(payload).encode("utf-8")), payload
        )
        boundary = deepcopy(payload)
        boundary["page_count"] = 300
        boundary["char_count"] = ingestion.MAX_EXTRACTED_CHARS
        self.assertEqual(
            self._run_payload(json.dumps(boundary).encode("utf-8")), boundary
        )

    def test_preview_failure_is_read_only_and_cleans_temporary_output(self):
        before = list(self.library.memory.memory_log)
        with self._worker_with_output(b"\xffdo-not-disclose"):
            with self.assertRaisesRegex(ImportFailure, "malformed output"):
                self.library.preview_bytes("preview.txt", b"preview text")
        self.assertEqual(self.library.memory.memory_log, before)
        self.assertFalse(self.memory_path.exists())
        self.assertEqual(list(self.library.root.glob(".extract-*")), [])

    def test_import_failure_never_completes_and_same_bytes_retry_cleanly(self):
        raw = b"Verified turbine service note."
        with self._worker_with_output(b'{"page_count":1}'):
            with self.assertRaisesRegex(ImportFailure, "malformed output"):
                self.library.import_bytes("service.txt", raw)

        receipts = self.library.receipts()
        self.assertEqual(receipts[-1]["status"], "failed")
        self.assertNotIn("completed_at", receipts[-1])
        self.assertFalse(any(e.get("category") == "document_chunk"
                             for e in self.library.memory.memory_log))
        self.assertEqual(list(self.library.root.glob(".extract-*")), [])

        receipt = self.library.import_bytes("service.txt", raw)
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["attempt"], 2)
        self.assertEqual(receipt["char_count"], len(raw))
        self.assertEqual(receipt["chunk_count"], 1)
        self.assertEqual(self.library.search("turbine service")[0]["filename"], "service.txt")
        self.assertEqual(list(self.library.root.glob(".extract-*")), [])

    def test_actual_txt_and_csv_worker_output_remains_accepted(self):
        cases = (
            (".txt", "Verified turbine service note.\nUnicode café Ω."),
            (".csv", "part,status\nturbine,verified"),
        )
        for extension, text in cases:
            with self.subTest(extension=extension):
                original = self.root / ("actual" + extension)
                output = self.root / ("actual" + extension + ".json")
                original.write_bytes(text.encode("utf-8"))
                payload = self.library._run_extract_worker(
                    original, extension, output, original.stat().st_size
                )
                self.assertEqual(payload["page_count"], 1)
                self.assertEqual(payload["char_count"], len(text))
                self.assertEqual(len(payload["chunks"]), 1)
                self.assertEqual(payload["chunks"][0]["t"], text)

    def test_actual_docx_and_sparse_pdf_worker_output_remains_accepted(self):
        try:
            from docx import Document
            from reportlab.pdfgen import canvas
        except ImportError as exc:
            self.skipTest(f"optional document dependency unavailable: {exc}")

        docx_path = self.root / "actual.docx"
        document = Document()
        document.add_paragraph("Unicode café Ω turbine note.")
        document.add_paragraph("")
        document.add_paragraph("Final service record.")
        document.save(docx_path)

        docx_output = self.root / "actual-docx.json"
        docx_payload = self.library._run_extract_worker(
            docx_path, ".docx", docx_output, docx_path.stat().st_size
        )
        self.assertEqual(docx_payload["page_count"], 1)
        self.assertIn("Unicode café Ω turbine note.", docx_payload["chunks"][0]["t"])
        self.assertIn("Final service record.", docx_payload["chunks"][0]["t"])

        pdf_path = self.root / "actual.pdf"
        pdf = canvas.Canvas(str(pdf_path))
        pdf.drawString(72, 720, "First turbine page")
        pdf.showPage()
        pdf.showPage()  # Preserve a legitimate blank page between text pages.
        pdf.drawString(72, 720, "Third service page")
        pdf.save()

        pdf_output = self.root / "actual-pdf.json"
        pdf_payload = self.library._run_extract_worker(
            pdf_path, ".pdf", pdf_output, pdf_path.stat().st_size
        )
        self.assertEqual(pdf_payload["page_count"], 3)
        self.assertEqual(
            [row["m"]["page"] for row in pdf_payload["chunks"]], [1, 3]
        )
        self.assertIn("First turbine page", pdf_payload["chunks"][0]["t"])
        self.assertIn("Third service page", pdf_payload["chunks"][1]["t"])


if __name__ == "__main__":
    unittest.main()
