import hashlib
import tempfile
import unittest
from pathlib import Path

from project_guardian.local_documents_search import (
    SearchLimits,
    _casefold_match_span,
    search_local_documents,
)


class LocalDocumentMatchAnchorTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "documents"
        self.root.mkdir()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_no_hit_does_not_build_per_character_offset_mapping(self):
        class NoIterationOnMiss(str):
            def __iter__(self):
                raise AssertionError("a no-hit line must not build an offset map")

        line = NoIterationOnMiss("x" * 64_000)
        self.assertIsNone(_casefold_match_span(line, "absent-token"))

    def test_repeated_phrase_excerpts_stay_anchored_to_reported_lines(self):
        first = "FIRST-VALUE=111 repeated phrase " + "x" * 320
        second = "SECOND-VALUE=222 repeated phrase"
        raw = (first + "\nnearby context\n" + second + "\n").encode("utf-8")
        source = self.root / "repeated.md"
        source.write_bytes(raw)
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}

        result = search_local_documents(
            str(self.root), "repeated phrase", authorize_search=True
        )

        text_matches = [m for m in result["matches"] if m["match_kind"] == "text"]
        self.assertEqual([m["line"] for m in text_matches], [1, 3])
        self.assertIn("FIRST-VALUE=111", text_matches[0]["excerpt"])
        self.assertIn("SECOND-VALUE=222", text_matches[1]["excerpt"])
        self.assertNotIn("FIRST-VALUE=111", text_matches[1]["excerpt"])
        self.assertLessEqual(len(text_matches[1]["excerpt"]), 282)
        self.assertEqual(
            {p.name: p.read_bytes() for p in self.root.iterdir()}, before
        )
        expected_hash = hashlib.sha256(raw).hexdigest()
        self.assertTrue(all(m["source_sha256"] == expected_hash for m in text_matches))
        self.assertEqual(result["receipt"]["operations"], ["read"])
        self.assertEqual(result["receipt"]["forbidden_operations"], [])

    def test_unicode_casefold_expansion_maps_back_to_original_offsets(self):
        line = "ß" + "P" * 20 + "Straße" + "S" * 20
        (self.root / "unicode.txt").write_text(line, encoding="utf-8")
        result = search_local_documents(
            str(self.root),
            "STRASSE",
            authorize_search=True,
            limits=SearchLimits(max_excerpt_chars=20),
        )

        match = next(m for m in result["matches"] if m["match_kind"] == "text")
        self.assertEqual(match["line"], 1)
        self.assertEqual(match["excerpt"], "…" + "P" * 7 + "Straße" + "S" * 7 + "…")
        self.assertIn("Straße", match["excerpt"])

    def test_single_hit_keeps_near_line_context(self):
        source = self.root / "single.txt"
        source.write_text(
            "Header\nBrand: Duration exterior paint\nMaterial cost: USD 482.50\nFooter\n",
            encoding="utf-8",
        )
        result = search_local_documents(
            str(self.root), "Duration exterior paint", authorize_search=True
        )

        match = next(m for m in result["matches"] if m["match_kind"] == "text")
        self.assertEqual(match["line"], 2)
        self.assertIn("Duration exterior paint", match["excerpt"])
        self.assertIn("USD 482.50", match["excerpt"])


if __name__ == "__main__":
    unittest.main()
