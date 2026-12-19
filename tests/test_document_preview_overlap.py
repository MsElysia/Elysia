from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from project_guardian import document_ingestion as ingestion


class _EmptyMemory:
    """Receipt-only fixture; this is not a MemoryCore acceptance substitute."""

    def __init__(self, root: Path) -> None:
        self.filepath = str(root / "memory.json")
        self.memory_log = []
        self.max_memories = None
        self.loads = 0
        self.writes = 0

    def load_if_needed(self) -> None:
        self.loads += 1

    def remember(self, *_args, **_kwargs) -> None:
        self.writes += 1
        raise AssertionError("preview must not write memory")


class DocumentPreviewOverlapTests(unittest.TestCase):
    def _preview(self, raw: bytes, filename: str = "sample.txt"):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            memory = _EmptyMemory(root)
            library = ingestion.DocumentLibrary(memory)

            result = library.preview_bytes(filename, raw)

            self.assertEqual(memory.loads, 1)
            self.assertEqual(memory.writes, 0)
            self.assertEqual(list((root / "documents").iterdir()), [])
            self.assertFalse(any(path.name == filename for path in root.rglob("*")))
            return result

    def test_actual_txt_worker_returns_exact_first_4000_normalized_characters(self) -> None:
        text = "".join(f"{index:04x}" for index in range(1300))

        result = self._preview(text.encode("utf-8"))

        self.assertEqual(result["preview_text"], text[:4000])
        self.assertEqual(result["char_count"], len(text))
        self.assertEqual(result["chunk_count"], 6)
        self.assertEqual(result["source_id"], "doc_" + hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(result["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertFalse(result["already_imported"])

    def test_short_and_exact_limit_text_are_unchanged(self) -> None:
        short = b"  hello\r\nworld \r"
        self.assertEqual(self._preview(short)["preview_text"], "hello\nworld")

        exact = "".join(f"{index:04x}" for index in range(1000))
        self.assertEqual(self._preview(exact.encode())["preview_text"], exact)

    def test_unicode_bom_and_newlines_follow_worker_normalization(self) -> None:
        text = ("\u03b1\u03b2\u03b3\r\n" * 900).encode("utf-8")
        expected = ("\u03b1\u03b2\u03b3\n" * 900).strip()

        result = self._preview(b"\xef\xbb\xbf" + text)

        self.assertEqual(result["preview_text"], expected[:4000])
        self.assertEqual(result["char_count"], len(expected))

    def test_repeated_legitimate_text_is_not_value_deduplicated(self) -> None:
        text = "A" * 4500

        result = self._preview(text.encode())

        self.assertEqual(result["preview_text"], "A" * 4000)

    def test_metadata_gaps_and_page_transitions_are_marked_conservatively(self) -> None:
        rows = [
            ("A" * 1200, {"page": 1, "start": 0, "end": 1200}),
            ("B" * 400, {"page": 1, "start": 2000, "end": 2400}),
            ("C" * 400, {"page": 2, "start": 2402, "end": 2802}),
        ]

        preview = ingestion._assemble_preview_text(rows)

        self.assertEqual(preview, "A" * 1200 + "\n\n" + "B" * 400 + "\n\n" + "C" * 400)

    def test_positional_overlap_does_not_hide_repeated_chunk_content(self) -> None:
        rows = [
            ("Z" * 1200, {"page": 1, "start": 0, "end": 1200}),
            ("Z" * 1200, {"page": 1, "start": 1000, "end": 2200}),
        ]

        preview = ingestion._assemble_preview_text(rows)

        self.assertEqual(preview, "Z" * 2200)

    def test_public_preview_requires_positive_integer_page_identity_for_dedup(self) -> None:
        invalid_page_pairs = [
            ({}, {}),
            ({"page": None}, {"page": None}),
            ({"page": False}, {"page": 0}),
            ({"page": 0}, {"page": 0}),
            ({"page": -1}, {"page": -1}),
            ({"page": "1"}, {"page": "1"}),
        ]
        for first_page, second_page in invalid_page_pairs:
            with self.subTest(first_page=first_page, second_page=second_page):
                with TemporaryDirectory() as directory:
                    root = Path(directory)
                    memory = _EmptyMemory(root)
                    library = ingestion.DocumentLibrary(memory)
                    payload = {
                        "chunks": [
                            {"t": "ABC", "m": dict(first_page, start=0, end=3)},
                            {"t": "XYZ", "m": dict(second_page, start=1, end=4)},
                        ],
                        "page_count": 2,
                        "char_count": 6,
                    }
                    with mock.patch.object(
                        library, "_run_extract_worker", return_value=payload
                    ):
                        result = library.preview_bytes("sample.txt", b"fixture")

                    self.assertEqual(result["preview_text"], "ABC\n\nXYZ")
                    self.assertEqual(memory.writes, 0)
                    self.assertEqual(list((root / "documents").iterdir()), [])

    def test_untrusted_metadata_transitions_keep_text_and_separation(self) -> None:
        malformed_offsets = [
            {},
            {"page": 1, "start": -1, "end": 2},
            {"page": 1, "start": False, "end": 3},
            {"page": 1, "start": "0", "end": 3},
            {"page": 1, "start": 0, "end": 99},
        ]
        valid = {"page": 1, "start": 0, "end": 3}
        for malformed in malformed_offsets:
            with self.subTest(malformed=malformed):
                self.assertEqual(
                    ingestion._assemble_preview_text(
                        [("ABC", malformed), ("XYZ", valid)]
                    ),
                    "ABC\n\nXYZ",
                )
                self.assertEqual(
                    ingestion._assemble_preview_text(
                        [("ABC", valid), ("XYZ", malformed)]
                    ),
                    "ABC\n\nXYZ",
                )

    def test_untrusted_transition_respects_preview_cap(self) -> None:
        rows = [
            ("ABC", {}),
            ("XYZ", {"page": 1, "start": 0, "end": 3}),
        ]

        self.assertEqual(ingestion._assemble_preview_text(rows, limit=5), "ABC\n\n")


if __name__ == "__main__":
    unittest.main()
