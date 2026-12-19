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
from project_guardian.local_memory_chat import (
    ChatBoundaryError,
    EVIDENCE_BYTE_CAP,
    build_context_from_adapter,
    canonical,
)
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

    def _seed_completed_chunk(self, library, source_id: str, text: str) -> None:
        library._save("document_source", "Synthetic completed receipt", {
            "source_id": source_id,
            "status": "completed",
        })
        library._save("document_chunk", text, {
            "source_id": source_id,
            "chunk_id": source_id + ":document-v1:0",
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "filename": source_id + ".txt",
            "page": 1,
            "trust": "untrusted_document",
        })

    def test_two_short_terms_reach_actual_search_and_context_with_provenance(self):
        text = "The lab power note says AC converts to DC at the verified bench."
        receipt = self._import("power.txt", text)

        # The public ordinary-search contract remains three-or-more characters.
        self.assertEqual(self.library.search("AC DC"), [])
        matches = self.library.search("AC DC", context_distinct=True)
        self.assertEqual(len(matches), 1)
        row = matches[0]
        self.assertNotIn("_long_query_hits", row)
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

    def test_short_only_candidates_cannot_saturate_distinctive_long_evidence(self):
        scenarios = (
            ("AC turbine", "AC sample number {index}"),
            ("AC DC turbine", "AC DC sample number {index}"),
        )
        for query, distractor_template in scenarios:
            for strong_first in (False, True):
                for strong_sorts_first in (False, True):
                    with self.subTest(
                        query=query,
                        strong_first=strong_first,
                        strong_sorts_first=strong_sorts_first,
                    ):
                        path = self.root / (
                            f"saturation-{len(query)}-{strong_first}-{strong_sorts_first}.json"
                        )
                        library = DocumentLibrary(_memory(path))
                        strong_id = "a_strong" if strong_sorts_first else "z_strong"
                        distractor_prefix = "z_noise" if strong_sorts_first else "a_noise"
                        strong_text = "Turbine calibration identifies the exact rotor setting."
                        rows = [(strong_id, strong_text)] + [
                            (
                                f"{distractor_prefix}_{index}",
                                distractor_template.format(index=index),
                            )
                            for index in range(6)
                        ]
                        if not strong_first:
                            rows.reverse()
                        for source_id, text in rows:
                            self._seed_completed_chunk(library, source_id, text)

                        before = path.read_bytes()
                        ordinary = library.search(query)
                        self.assertEqual([row["source_id"] for row in ordinary], [strong_id])
                        candidates = library.search(query, context_distinct=True)
                        self.assertGreaterEqual(len(candidates), 1)
                        self.assertLessEqual(len(candidates), 6)
                        self.assertIn(strong_id, {row["source_id"] for row in candidates})

                        bundle = build_context_from_adapter(
                            _ReadOnlyAdapter(library.memory), query, {}
                        )
                        self.assertEqual(path.read_bytes(), before)
                        evidence = bundle["evidence"]
                        self.assertLessEqual(len(evidence), 4)
                        self.assertLessEqual(
                            len(canonical(evidence).encode("utf-8")), EVIDENCE_BYTE_CAP
                        )
                        strong = next(row for row in evidence if row["source_id"] == strong_id)
                        self.assertEqual(strong["chunk_id"], strong_id + ":document-v1:0")
                        self.assertEqual(
                            strong["source_sha256"],
                            hashlib.sha256(strong_text.encode()).hexdigest(),
                        )
                        self.assertEqual(strong["highlights"][0]["text"], strong_text)
                        self.assertEqual(strong["trust"], "untrusted_document")
                        self.assertFalse(bundle["no_memory_support"])


if __name__ == "__main__":
    unittest.main()
