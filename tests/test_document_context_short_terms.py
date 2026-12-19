"""Regression coverage for short document terms admitted only to chat context."""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from project_guardian.document_ingestion import DocumentLibrary
from project_guardian.local_memory_chat import ChatBoundaryError, build_context_from_adapter
from project_guardian.memory import MemoryCore


class _ReadOnlyAdapter:
    def __init__(self, memory: MemoryCore) -> None:
        self.memory = memory

    def current_fact_snapshots(self):
        return []

    def store_identity(self):
        return {"module": "test.MemoryCore", "filepath": self.memory.filepath}


def _memory(path: Path) -> MemoryCore:
    return MemoryCore(
        filepath=str(path),
        timeline_memory=None,
        enable_timeline_logging=False,
        enable_vector_search=False,
    )


class DocumentContextShortTermsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.path = self.root / "memory.json"
        self.memory = _memory(self.path)
        self.library = DocumentLibrary(self.memory)
        self.adapter = _ReadOnlyAdapter(self.memory)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _import(self, name: str, text: str):
        receipt = self.library.import_bytes(name, text.encode("utf-8"))
        self.assertEqual(receipt["status"], "completed")
        return receipt

    def test_two_short_terms_reach_actual_search_and_context_with_provenance(self):
        text = "The lab power note says AC converts to DC at the verified bench."
        receipt = self._import("power.txt", text)

        # The public ordinary-search contract remains three-or-more characters.
        self.assertEqual(self.library.search("AC DC"), [])
        matches = self.library.search("AC DC", context_distinct=True)
        self.assertEqual(len(matches), 1)
        row = matches[0]
        self.assertEqual(row["source_id"], receipt["source_id"])
        self.assertEqual(row["chunk_id"], receipt["source_id"] + ":document-v1:0")
        self.assertEqual(row["content_sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(row["filename"], "power.txt")
        self.assertEqual(row["page"], 1)
        self.assertEqual(row["trust"], "untrusted_document")

        before = self.path.read_bytes()
        bundle = build_context_from_adapter(self.adapter, "AC DC", {})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(bundle["evidence"]), 1)
        evidence = bundle["evidence"][0]
        self.assertEqual(evidence["source_id"], receipt["source_id"])
        self.assertEqual(evidence["chunk_id"], row["chunk_id"])
        self.assertEqual(evidence["source_sha256"], row["content_sha256"])
        self.assertEqual(evidence["matched_tokens"], ["ac", "dc"])
        self.assertEqual(evidence["highlights"][0]["text"], text)
        self.assertEqual(evidence["trust"], "untrusted_document")
        self.assertFalse(bundle["no_memory_support"])

    def test_context_tokenizer_matches_case_unicode_and_boundaries(self):
        cases = (
            ("upper.txt", "AC / DC switching is documented.", "ac dc"),
            ("punctuation.txt", "The AC/DC relay is isolated.", "AC_DC"),
            ("unicode.txt", "ÅR and ΩX labels identify the panel.", "år ωx"),
            ("mixed.txt", "An AC turbine powers the pump.", "ac TURBINE"),
        )
        for name, text, query in cases:
            with self.subTest(query=query):
                isolated_path = self.root / (name + ".json")
                library = DocumentLibrary(_memory(isolated_path))
                receipt = library.import_bytes(name, text.encode("utf-8"))
                matches = library.search(query, context_distinct=True)
                self.assertEqual([row["source_id"] for row in matches], [receipt["source_id"]])
                bundle = build_context_from_adapter(_ReadOnlyAdapter(library.memory), query, {})
                self.assertEqual([row["source_id"] for row in bundle["evidence"]], [receipt["source_id"]])

    def test_substrings_stopwords_and_one_short_hit_are_not_promoted(self):
        self._import("near-misses.txt", "Tactical ADC calibration is in to service.")
        self.assertEqual(self.library.search("AC DC", context_distinct=True), [])
        self.assertTrue(build_context_from_adapter(self.adapter, "AC DC", {})["no_memory_support"])

        one = DocumentLibrary(_memory(self.root / "one.json"))
        one.import_bytes("one.txt", b"The AC supply is stable while the load is offline.")
        one_bundle = build_context_from_adapter(_ReadOnlyAdapter(one.memory), "AC ZX", {})
        self.assertTrue(one_bundle["no_memory_support"])
        self.assertEqual(one_bundle["evidence"], [])

        self.assertEqual(self.library.search("in to", context_distinct=True), [])
        with self.assertRaises(ChatBoundaryError):
            build_context_from_adapter(self.adapter, "in to", {})

    def test_duplicate_and_diagnostic_rows_do_not_displace_valid_source(self):
        text = "AC DC relay notes identify the red terminal."
        valid = self._import("valid.txt", text)
        for index in range(7):
            source = f"aaa_diagnostic_{index}"
            self.library._save("document_source", "Synthetic completed receipt", {
                "source_id": source, "status": "completed",
            })
            self.library._save("document_chunk", text, {
                "source_id": source,
                "chunk_id": source + ":1",
                "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "filename": "diagnostic.txt",
                "page": 1,
                "collection": "diagnostic_logs",
            })
        self.library._save("document_chunk", text, {
            "source_id": ["malformed"],
            "chunk_id": "bad:1",
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "filename": "bad.txt",
            "page": 1,
        })

        matches = self.library.search("AC DC", context_distinct=True)
        self.assertEqual([row["source_id"] for row in matches], [valid["source_id"]])

    def test_six_candidate_and_four_item_caps_keep_stronger_evidence(self):
        weak = []
        for index in range(7):
            receipt = self._import(
                f"weak-{index}.txt",
                f"AC DC panel note {index} records generic maintenance.",
            )
            weak.append(receipt["source_id"])
        strong = self._import(
            "strong.txt", "AC DC turbine calibration identifies the exact rotor setting."
        )
        query = "AC DC turbine"
        before = self.path.read_bytes()
        matches = self.library.search(query, context_distinct=True)
        self.assertEqual(len(matches), 6)
        self.assertEqual(matches[0]["source_id"], strong["source_id"])

        bundle = build_context_from_adapter(self.adapter, query, {})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertLessEqual(len(bundle["evidence"]), 4)
        self.assertEqual(bundle["evidence"][0]["source_id"], strong["source_id"])
        self.assertEqual(bundle["evidence"][0]["matched_tokens"], ["ac", "dc", "turbine"])


if __name__ == "__main__":
    unittest.main()
