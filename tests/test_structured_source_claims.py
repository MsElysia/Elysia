"""Offline source-claim proposals use verified receipt step IDs, not prose."""
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if "project_guardian" not in sys.modules:
    pkg = types.ModuleType("project_guardian")
    pkg.__path__ = [str(ROOT / "project_guardian")]
    sys.modules["project_guardian"] = pkg

from project_guardian.conversation_continuity import ConversationStore, ContinuityError
from project_guardian.local_documents_search import folder_fingerprint


def proposal(ids, rows):
    return {"fields": {sid: {"relative_path": path, "value": phrase, "source_span": phrase}
                       for sid, (path, _, _, phrase) in zip(ids, rows)}}


class Model:
    def __init__(self, outputs):
        self.outputs = outputs
        self.calls = 0

    def generate(self, messages, **kw):
        result = self.outputs[min(self.calls, len(self.outputs)-1)]
        self.calls += 1
        return result if isinstance(result, str) else json.dumps(result)


class StructuredSourceClaims(unittest.TestCase):
    def workflow(self, rows, invalid, *, retry=False, invalid_source=False):
        with tempfile.TemporaryDirectory() as td, patch("socket.socket.connect", side_effect=AssertionError("offline only")):
            root = Path(td)
            docs = root / "docs"
            docs.mkdir()
            for path, body, _, _ in rows:
                (docs / path).write_text(body, encoding="utf-8")
            store = ConversationStore(root / "conversations")
            cid = store.create(objective="Compare verified sources")["conversation_id"]
            state = store.commit_operator_task_state(cid, expected_revision=0,
                outstanding_steps=["Search A", "Search B", "Summary"], next_safe_action="Search A")["conversation"]
            ids = [s["step_id"] for s in state["task_steps"]]
            for sid, (path, _, query, phrase) in zip(ids, rows):
                bound = store.bind_operator_step(cid, expected_revision=state["checkpoint_revision"],
                    step_id=sid, capability="local.documents.search", arguments={
                        "query": query, "required_substring": phrase, "expected_relative_path": path,
                        "folder_label": docs.name, "folder_fingerprint": folder_fingerprint(str(docs)), "min_matches": 1})
                state = store.execute_verified_bound_step(cid, step_id=sid,
                    expected_revision=bound["conversation"]["checkpoint_revision"],
                    authorize_documents_search=True, authorize_record_completion=True,
                    documents_folder=str(docs))["conversation"]
            state = store.bind_operator_step(cid, step_id=ids[-1], expected_revision=state["checkpoint_revision"],
                capability="compose.synthesize", arguments={"evidence_step_ids": ids[:2],
                    "required_phrases": [r[0] for r in rows]})["conversation"]
            good = proposal(ids, rows)
            wrong = invalid(ids, rows)
            opts = dict(step_id=ids[-1], expected_revision=state["checkpoint_revision"],
                        authorize_compose_synthesize=True, authorize_record_completion=True)
            model = Model([wrong, good] if retry else [wrong])
            if invalid_source:
                model = Model([good])
                with self.assertRaises(ContinuityError):
                    store.execute_verified_bound_step(cid, draft_model=model, **opts)
                self.assertEqual(model.calls, 0)
                reopened = ConversationStore(root / "conversations").get(cid)
                self.assertEqual(reopened["checkpoint_revision"], state["checkpoint_revision"])
                self.assertEqual(reopened["task_steps"], state["task_steps"])
                self.assertFalse(reopened.get("estimate_draft"))
                entries = json.loads(store.outcome_store.path.read_text())["entries"]
                self.assertFalse(any(e["capability"] == "compose.synthesize" and e.get("success") for e in entries))
                return
            if retry:
                result = store.execute_verified_bound_step(cid, draft_model=model, **opts)
                self.assertEqual(model.calls, 2)
            else:
                with self.assertRaises(ContinuityError):
                    store.execute_verified_bound_step(cid, draft_model=model, **opts)
                self.assertEqual(model.calls, 2)
                store = ConversationStore(root / "conversations")
                reopened = store.get(cid)
                self.assertEqual(reopened["checkpoint_revision"], state["checkpoint_revision"])
                self.assertEqual(reopened["task_steps"], state["task_steps"])
                self.assertFalse(reopened.get("estimate_draft"))
                entries = json.loads(store.outcome_store.path.read_text())["entries"]
                self.assertFalse(any(e["capability"] == "compose.synthesize" and e.get("success") for e in entries))
                result = store.execute_verified_bound_step(cid, draft_model=Model([good]), **opts)
            self.assertTrue(result["verified"])
            draft = ConversationStore(root / "conversations").get(cid)["estimate_draft"]
            self.assertFalse(draft["approved"])
            for path, _, _, phrase in rows:
                self.assertIn(path, draft["text"])
                self.assertIn(phrase, draft["text"])
            entries = json.loads(store.outcome_store.path.read_text())["entries"]
            self.assertEqual(sum(e["capability"] == "compose.synthesize" and e.get("success") is True for e in entries), 1)
            return draft["text"]

    @staticmethod
    def swapped(ids, rows):
        return {"fields": {sid: {"relative_path": row[0], "value": other[3], "source_span": other[3]}
                for sid, row, other in zip(ids, rows, reversed(rows))}}

    def test_cross_document_literal(self):
        rows = [("Index.md", "Final Report.md is the current schedule", "current schedule", "Final Report.md is the current schedule"),
                ("Final Report.md", "Crew starts Monday", "crew starts", "Crew starts Monday")]
        self.assertIn("Index.md: Final Report.md is the current schedule", self.workflow(rows, self.swapped))

    def test_overlap_punctuation_and_amounts(self):
        rows = [("Price; List.md", "First quote USD 850.00", "first quote", "850.00"),
                ("Final Price; List.md", "Final quote USD 1200.00", "final quote", "1200.00")]
        self.workflow(rows, self.swapped, retry=True)

    def test_alias_unknown_and_extra_prose(self):
        rows = [("Report.md", "First report oak", "first report", "oak"),
                ("Final Report.md", "Final report pine", "final report", "pine")]
        for path in ("./Final Report.md", "Other Final Report.md", "Final Report.md.bak"):
            def invalid(ids, rows):
                result = proposal(ids, rows)
                result["fields"][ids[1]]["relative_path"] = path
                return result
            with self.subTest(path=path):
                self.workflow(rows, invalid)
        self.workflow(rows, lambda ids, rows: {**proposal(ids, rows), "draft": "unverified attribution"})
        self.workflow(rows, lambda ids, rows: {"fields": {ids[0]: proposal(ids, rows)["fields"][ids[0]]}})
        self.workflow(rows, lambda ids, rows: {"draft": "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY\nReport.md: pine; Final Report.md: oak"})

    def test_bound_pair_requires_same_retained_hit(self):
        from project_guardian.capability_composition import bound_source_claim_fields, CompositionError
        steps = [{"step_id": "a", "arguments": {"expected_relative_path": "a.md", "required_substring": "8.00"}}]
        evidence = [{"step_id": "a", "capability": "local.documents.search", "amount_usd": "8.00",
                     "excerpts": [{"relative_path": "a.md", "excerpt": "USD 18.00"},
                                  {"relative_path": "b.md", "excerpt": "USD 8.00"}]}]
        with self.assertRaises(CompositionError):
            bound_source_claim_fields(steps, evidence)
        evidence[0]["excerpts"][0]["excerpt"] = "USD 8.00"
        self.assertEqual(bound_source_claim_fields(steps, evidence)["a"]["value"], "8.00")

    def test_grouped_and_signed_partial_amounts_never_earn_credit(self):
        for body in ("Venue rental USD 1,850.00", "Venue rental USD -850.00",
                     "Venue rental USD (850.00)", "Venue rental USD −$850.00"):
            with self.subTest(body=body):
                rows = [("venue.md", body, "venue rental", "850.00"),
                        ("catering.md", "Catering quote USD 1200.00", "catering quote", "1200.00")]
                self.workflow(rows, self.swapped, invalid_source=True)

    def test_standalone_amount_with_trailing_punctuation_persists(self):
        rows = [("venue.md", "Venue rental USD 850.00, due Friday", "venue rental", "850.00"),
                ("catering.md", "Catering quote USD 1200.00.", "catering quote", "1200.00")]
        self.workflow(rows, self.swapped, retry=True)

    def test_amount_tokens_are_complete_or_abstain(self):
        from project_guardian.capability_composition import bound_source_claim_fields, CompositionError
        steps = [{"step_id": "a", "arguments": {"expected_relative_path": "a.md", "required_substring": "850.00"}}]
        ev = {"step_id": "a", "capability": "local.documents.search", "amount_usd": "850.00"}
        for body in ("1850.00", "850.001", "1,850.00", "1 850.00", "1\u202f850.00",
                     "1'850.00", "1，850.00", "850.00,000", "-850.00", "−850.00",
                     "+850.00", "- $850.00", "− USD 850.00", "(USD 850.00)",
                     "850.00-", "850.00−", "…850.00", "850.00…", "850.00%", "850.00/2", "1\u200b850.00", "850.00\u200b1", "850.00\u200be3", "…USD $850.00", "-US$850.00", "-€850.00", "-\u200b850.00"):
            with self.subTest(body=body), self.assertRaises(CompositionError):
                ev["excerpts"] = [{"relative_path": "a.md", "excerpt": body}]
                bound_source_claim_fields(steps, [ev])
        for body in ("850.00", "$850.00", "USD 850.00.", "USD 850.00, due Friday",
                     "USD 850.00; due Friday", "Cost: 850.00", "Line 1 USD 850.00",
                     "Other cost 1850.00. Actual cost USD 850.00"):
            with self.subTest(body=body):
                ev["excerpts"] = [{"relative_path": "a.md", "excerpt": body}]
                self.assertEqual(bound_source_claim_fields(steps, [ev])["a"]["value"], "850.00")

    def test_malformed_duplicate_wrong_id_and_value(self):
        rows = [("A.md", "First report oak", "first report", "oak"),
                ("B.md", "Final report pine", "final report", "pine")]
        def duplicate(ids, rows):
            good = proposal(ids, rows)
            return '{"fields":' + json.dumps(good["fields"]) + ',"fields":' + json.dumps(good["fields"]) + '}'
        self.workflow(rows, duplicate)
        def bad_id(ids, rows):
            good = proposal(ids, rows)
            good["fields"]["step_000000000000"] = good["fields"].pop(ids[0])
            return good
        self.workflow(rows, bad_id)
        def bad_value(ids, rows):
            good = proposal(ids, rows)
            good["fields"][ids[0]]["value"] = "oak and pine"
            return good
        self.workflow(rows, bad_value)


if __name__ == "__main__":
    unittest.main()
