"""Real verified document -> synthesis -> persisted outcome, with synthetic model replies."""
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(ROOT / "project_guardian")]
    sys.modules["project_guardian"] = package

from project_guardian.conversation_continuity import ConversationStore, ContinuityError
from project_guardian.local_documents_search import folder_fingerprint
from project_guardian.capability_composition import DEFAULT_DRAFT_BANNER


class Model:
    def __init__(self, drafts):
        self.drafts = drafts
        self.calls = 0

    def generate(self, messages, **kwargs):
        self.calls += 1
        return json.dumps({"draft": self.drafts[min(self.calls - 1, len(self.drafts) - 1)]})


class SourceClaimBinding(unittest.TestCase):
    def exercise(self, rows, correct, wrong, *, correct_retry=False):
        with tempfile.TemporaryDirectory() as td, patch("socket.socket.connect", side_effect=AssertionError("offline only")):
            root = Path(td)
            docs = root / "docs"
            docs.mkdir()
            for filename, content, _, _ in rows:
                (docs / filename).write_text(content, encoding="utf-8")
            store = ConversationStore(root / "conversations")
            cid = store.create(objective="Summarize verified sources")["conversation_id"]
            state = store.commit_operator_task_state(
                cid, expected_revision=0, outstanding_steps=["Search A", "Search B", "Summary"],
                next_safe_action="Search A")["conversation"]
            ids = [s["step_id"] for s in state["task_steps"]]
            for sid, (filename, _, query, phrase) in zip(ids, rows):
                bound = store.bind_operator_step(
                    cid, expected_revision=state["checkpoint_revision"], step_id=sid,
                    capability="local.documents.search", arguments={
                        "query": query, "required_substring": phrase, "expected_relative_path": filename,
                        "folder_label": docs.name, "folder_fingerprint": folder_fingerprint(str(docs)),
                        "min_matches": 1})
                state = store.execute_verified_bound_step(
                    cid, step_id=sid, expected_revision=bound["conversation"]["checkpoint_revision"],
                    authorize_documents_search=True, authorize_record_completion=True,
                    documents_folder=str(docs))["conversation"]
            state = store.bind_operator_step(
                cid, step_id=ids[-1], expected_revision=state["checkpoint_revision"],
                capability="compose.synthesize", arguments={"evidence_step_ids": ids[:2],
                    "required_phrases": [row[0] for row in rows]})["conversation"]
            model = Model([wrong, correct] if correct_retry else [wrong])
            opts = dict(step_id=ids[-1], expected_revision=state["checkpoint_revision"],
                        authorize_compose_synthesize=True, authorize_record_completion=True)
            if correct_retry:
                result = store.execute_verified_bound_step(cid, draft_model=model, **opts)
                self.assertEqual(result["conversation"]["estimate_draft"]["text"], correct)
                self.assertEqual(model.calls, 2)
            else:
                with self.assertRaises(ContinuityError):
                    store.execute_verified_bound_step(cid, draft_model=model, **opts)
                self.assertEqual(model.calls, 2)
                store = ConversationStore(root / "conversations")
                retained = store.get(cid)
                self.assertEqual(retained["checkpoint_revision"], state["checkpoint_revision"])
                self.assertFalse(retained.get("estimate_draft"))
                self.assertEqual(retained["task_steps"][-1]["status"], "pending")
                self.assertEqual(retained["task_steps"][:2], state["task_steps"][:2])
                entries = json.loads(store.outcome_store.path.read_text())["entries"]
                self.assertFalse(any(e["capability"] == "compose.synthesize" and e.get("success") is True for e in entries))
                good = Model([correct])
                result = store.execute_verified_bound_step(cid, draft_model=good, **opts)
                self.assertEqual(good.calls, 1)
            self.assertTrue(result["verified"])
            self.assertFalse(result["conversation"]["estimate_draft"]["approved"])
            reopened = ConversationStore(root / "conversations")
            self.assertEqual(reopened.get(cid)["estimate_draft"]["text"], correct)
            entries = [e for e in json.loads(reopened.outcome_store.path.read_text())["entries"] if e["capability"] == "compose.synthesize"]
            self.assertEqual(len([e for e in entries if e.get("success") is True]), 1)

    def test_event_amounts(self):
        rows = [("venue.md", "Venue rental USD 850.00", "venue rental", "850.00"),
                ("catering.md", "Catering quote USD 1200.00", "catering quote", "1200.00")]
        self.exercise(rows, DEFAULT_DRAFT_BANNER + "\nvenue.md: USD 850.00; catering.md: USD 1200.00.",
                      DEFAULT_DRAFT_BANNER + "\nvenue.md: USD 1200.00; catering.md: USD 850.00.")

    def test_research_findings(self):
        rows = [("alpha.md", "Blue jays prefer oak nesting sites.", "oak nesting", "oak nesting sites"),
                ("beta.md", "Blue jays prefer pine nesting sites.", "pine nesting", "pine nesting sites")]
        self.exercise(rows, DEFAULT_DRAFT_BANNER + "\nalpha.md reports oak nesting sites; beta.md reports pine nesting sites.",
                      DEFAULT_DRAFT_BANNER + "\nalpha.md reports pine nesting sites; beta.md reports oak nesting sites.")

    def test_pair_contract_rejects_unsupported_clauses_and_split_hits(self):
        from project_guardian.capability_composition import (
            CompositionError, bound_source_claims, verify_bound_source_claims)
        pairs = [{"source": "a.md", "claim": "oak", "amount_usd": None, "labels": []},
                 {"source": "b.md", "claim": "pine", "amount_usd": None, "labels": []}]
        verify_bound_source_claims("a.md reports oak; b.md: pine.", pairs)
        for text in ("a.md: pine; b.md: oak", "a.md: oak; b.md: pine; a.md: pine",
                     "a.md does not report oak; b.md: pine", "a.md: oak and b.md: pine",
                     "a.md: oak; pine", "a.md: oakland; b.md: pine",
                     "oak; pine; a.md; b.md"):
            with self.subTest(text=text), self.assertRaises(CompositionError):
                verify_bound_source_claims(text, pairs)
        step = {"step_id": "a", "arguments": {"expected_relative_path": "a.md",
                "required_substring": "8.00"}}
        evidence = {"step_id": "a", "capability": "local.documents.search", "amount_usd": "8.00",
                    "excerpts": [{"relative_path": "a.md", "excerpt": "USD 18.00"},
                                 {"relative_path": "b.md", "excerpt": "USD 8.00"}]}
        with self.assertRaises(CompositionError):
            bound_source_claims([step], [evidence])
        evidence["excerpts"][0]["excerpt"] = "USD 8.00"
        self.assertEqual(bound_source_claims([step], [evidence])[0]["source"], "a.md")

    def test_alternate_relative_paths_cannot_hide_conflicting_claims(self):
        rows = [("venue.md", "Venue rental USD 850.00", "venue rental", "850.00"),
                ("catering.md", "Catering quote USD 1200.00", "catering quote", "1200.00")]
        correct = DEFAULT_DRAFT_BANNER + "\nvenue.md: USD 850.00; catering.md: USD 1200.00."
        self.exercise(rows, correct, correct + " ./venue.md: USD 1200.00; ./catering.md: USD 850.00.")

    def test_unknown_source_cannot_earn_persisted_credit(self):
        rows = [("a.md", "Sample A oak", "sample a oak", "oak"),
                ("b.md", "Sample B pine", "sample b pine", "pine")]
        correct = DEFAULT_DRAFT_BANNER + "\na.md: oak; b.md: pine."
        self.exercise(rows, correct, correct + " unknown.md reports oak.")

    def test_unmatched_explicit_attributions_fail_closed(self):
        from project_guardian.capability_composition import CompositionError, verify_bound_source_claims
        pairs = [{"source": "notes/alpha.md", "claim": "oak", "amount_usd": None, "labels": []},
                 {"source": "beta.txt", "claim": "pine", "amount_usd": None, "labels": []}]
        # Ordinary non-attribution clauses and canonical nested sources remain usable.
        correct = "Differences: notes/alpha.md reports oak; beta.txt: pine. Missing: cause."
        verify_bound_source_claims(correct, pairs)
        for extra in (
            "./notes/alpha.md: oak",  # even a correct alias must use canonical spelling
            "./notes/alpha.md: pine",
            "notes/../notes/alpha.md: pine",
            r"notes\alpha.md: pine",
            "alpha.md: pine",
            "/tmp/notes/alpha.md: pine",
            "fake/notes/alpha.md: pine",
            "unknown.md: oak",
            "unknown file.txt reports oak",
            "unknown.pdf: pine",
            "beta.txt.bak: oak",
            "[beta](./beta.txt): oak",
            "According to unknown, oak",
            "unknown reports pine",
            "Source: unknown",
            "notes/alpha%2emd: pine",
            "beta．txt: oak",
            "beta.t\u200bxt: oak",
            "USD 850.00 from unknown",
            "oak reported by unknown",
            "oak attributed to unknown",
        ):
            with self.subTest(extra=extra), self.assertRaises(CompositionError):
                verify_bound_source_claims(correct + "; " + extra, pairs)

    def test_canonical_punctuation_paths_survive_restart(self):
        rows = [("Venue. Rental.md", "Venue rental USD 850.00", "venue rental", "850.00"),
                ("Catering quote.md", "Catering quote USD 1200.00", "catering quote", "1200.00")]
        correct = DEFAULT_DRAFT_BANNER + "\nVenue. Rental.md: USD 850.00; Catering quote.md: USD 1200.00."
        swapped = DEFAULT_DRAFT_BANNER + "\nVenue. Rental.md: USD 1200.00; Catering quote.md: USD 850.00."
        self.exercise(rows, correct, swapped)

    def test_punctuation_claims_and_source_names_survive_restart(self):
        rows = [("Study; Alpha.md", "Finding: Dr. Lee; oak selected.", "oak selected", "Dr. Lee; oak selected"),
                ("Study. Beta.md", "Finding: Dr. Hall; pine selected.", "pine selected", "Dr. Hall; pine selected")]
        correct = DEFAULT_DRAFT_BANNER + "\nStudy; Alpha.md reports Dr. Lee; oak selected. Study. Beta.md: Dr. Hall; pine selected."
        swapped = DEFAULT_DRAFT_BANNER + "\nStudy; Alpha.md reports Dr. Hall; pine selected. Study. Beta.md: Dr. Lee; oak selected."
        self.exercise(rows, correct, swapped, correct_retry=True)

    def test_punctuation_clause_boundaries_do_not_hide_conflicts(self):
        from project_guardian.capability_composition import CompositionError, verify_bound_source_claims
        pairs = [{"source": "Venue. Rental.md", "claim": "850.00", "amount_usd": "850.00", "labels": ["Venue"]},
                 {"source": "Catering quote.md", "claim": "1200.00", "amount_usd": "1200.00", "labels": ["Catering"]}]
        correct = "Venue USD 850.00 from Venue. Rental.md. Catering quote.md: USD 1200.00; Missing: tax."
        verify_bound_source_claims(correct, pairs)
        for extra in ("./Venue. Rental.md: USD 1200.00", "Venue. Rental.md: USD 1200.00",
                      "Unknown. Venue.md: USD 850.00", "Venue. Rental.md.bak: USD 850.00",
                      "Catering quote.md: USD 850.00", "Venue. Rental.md: USD 850.00; unknown.md: USD 1200.00"):
            with self.subTest(extra=extra), self.assertRaises(CompositionError):
                verify_bound_source_claims(correct + " " + extra + ".", pairs)
        punctuation = [{"source": "Notes; A.md", "claim": "Dr. Lee; oak chosen", "amount_usd": None, "labels": []},
                       {"source": "Notes. B.md", "claim": "Dr. Hall; pine chosen", "amount_usd": None, "labels": []}]
        verify_bound_source_claims("Notes; A.md: Dr. Lee; oak chosen; Notes. B.md reports Dr. Hall; pine chosen.", punctuation)
        with self.assertRaises(CompositionError):
            verify_bound_source_claims("Notes; A.md: Dr. Lee; oak chosen; Notes. B.md reports Dr. Hall; pine chosen. "
                                       "Notes; A.md: Dr. Hall; pine chosen.", punctuation)

    def test_overlapping_canonical_filenames_survive_restart(self):
        rows = [("Report.md", "First report: oak", "first report", "oak"),
                ("Final Report.md", "Final report: pine", "final report", "pine")]
        correct = DEFAULT_DRAFT_BANNER + "\nReport.md: oak; Final Report.md: pine."
        swapped = DEFAULT_DRAFT_BANNER + "\nReport.md: pine; Final Report.md: oak."
        self.exercise(rows, correct, swapped)

    def test_overlapping_source_clauses_require_exact_binding(self):
        from project_guardian.capability_composition import CompositionError, verify_bound_source_claims
        pairs = [{"source": "Report.md", "claim": "oak", "amount_usd": None, "labels": []},
                 {"source": "Final Report.md", "claim": "pine", "amount_usd": None, "labels": []},
                 {"source": "Final Report.md notes.md", "claim": "cedar", "amount_usd": None, "labels": []}]
        correct = "Final Report.md notes.md: cedar; Final Report.md reports pine; Report.md: oak."
        verify_bound_source_claims(correct, pairs)
        verify_bound_source_claims(correct, list(reversed(pairs)))
        for extra in ("Final Report.md: oak", "Report.md: pine",
                      "Other Final Report.md: pine", "./Final Report.md: pine",
                      "Final Report.md notes.md: pine",
                      "Report.md: oak and Final Report.md: pine",
                      "Final Report.md notes.md: cedar and Report.md: oak",
                      "Final Report.md: pine from Report.md",
                      "Final Report.md notes.md.bak: cedar",
                      "Other.md: pine"):
            with self.subTest(extra=extra), self.assertRaises(CompositionError):
                verify_bound_source_claims(correct + " " + extra + ".", pairs)

    def test_overlapping_amount_source_labels(self):
        from project_guardian.capability_composition import CompositionError, verify_bound_source_claims
        pairs = [{"source": "Report.md", "claim": "8.00", "amount_usd": "8.00", "labels": ["First"]},
                 {"source": "Final Report.md", "claim": "18.00", "amount_usd": "18.00", "labels": ["Final"]}]
        verify_bound_source_claims("First USD 8.00 from Report.md; Final USD 18.00 from Final Report.md.", pairs)
        with self.assertRaises(CompositionError):
            verify_bound_source_claims("First USD 18.00 from Report.md; Final USD 8.00 from Final Report.md.", pairs)

    def test_inventory_correct_retry(self):
        rows = [("case.md", "Case unit cost USD 14.00", "case cost", "14.00"),
                ("crate.md", "Crate unit cost USD 28.00", "crate cost", "28.00")]
        self.exercise(rows, DEFAULT_DRAFT_BANNER + "\ncase.md: 14.00; crate.md: 28.00.",
                      DEFAULT_DRAFT_BANNER + "\ncase.md: 28.00; crate.md: 14.00.", correct_retry=True)


if __name__ == "__main__":
    unittest.main()
