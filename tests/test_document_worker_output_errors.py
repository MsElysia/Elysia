"""Regression coverage for malformed document extraction-worker output."""

from __future__ import annotations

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

    def test_actual_txt_worker_output_remains_accepted(self):
        output = self.root / "actual-output.json"
        payload = self.library._run_extract_worker(
            self.original, ".txt", output, self.original.stat().st_size
        )
        self.assertEqual(payload["page_count"], 1)
        self.assertEqual(payload["char_count"], self.original.stat().st_size)
        self.assertEqual(len(payload["chunks"]), 1)
        self.assertEqual(payload["chunks"][0]["t"], "Verified turbine service note.")


if __name__ == "__main__":
    unittest.main()
