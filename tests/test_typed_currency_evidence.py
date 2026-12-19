"""Diagnostic regression contract: source currency must precede USD credit.

These tests intentionally expose defects on canonical 32da724. They are not
evidence of a repaired production candidate.
"""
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


class TypedCurrencyEvidence(unittest.TestCase):
    def run_case(self, price, *, typed, valid):
        with tempfile.TemporaryDirectory() as td, patch(
            "socket.socket.connect", side_effect=AssertionError("offline only")
        ):
            root = Path(td)
            docs = root / "docs"
            docs.mkdir()
            (docs / "stock.md").write_text(
                f"Item: WIDGET\nPrice: {price}\nShipping: USD 1200.00\n",
                encoding="utf-8",
            )
            store = ConversationStore(root / "conversations")
            cid = store.create(objective="Sum verified USD charges")["conversation_id"]
            state = store.commit_operator_task_state(
                cid, expected_revision=0,
                outstanding_steps=["Search", "Extract or search", "Sum"],
                next_safe_action="Search",
            )["conversation"]
            ids = [s["step_id"] for s in state["task_steps"]]

            def bind(i, cap, args):
                nonlocal state
                state = store.bind_operator_step(
                    cid, step_id=ids[i], expected_revision=state["checkpoint_revision"],
                    capability=cap, arguments=args,
                )["conversation"]

            def execute(i, **grants):
                nonlocal state
                result = store.execute_verified_bound_step(
                    cid, step_id=ids[i], expected_revision=state["checkpoint_revision"],
                    authorize_record_completion=True, **grants,
                )
                state = result["conversation"]
                return result

            def search(i, query, phrase):
                bind(i, "local.documents.search", {
                    "query": query, "required_substring": phrase,
                    "expected_relative_path": "stock.md", "folder_label": docs.name,
                    "folder_fingerprint": folder_fingerprint(str(docs)),
                })
                return execute(i, authorize_documents_search=True, documents_folder=str(docs))

            search(0, "WIDGET", "Price" if typed else "850.00")
            if typed:
                bind(1, "compose.extract_fields", {
                    "evidence_step_ids": [ids[0]],
                    "schema": {"fields": [
                        {"id": "price", "type": "currency_amount", "currency": "USD",
                         "labels": ["Price"], "required": True},
                        {"id": "shipping", "type": "currency_amount", "currency": "USD",
                         "labels": ["Shipping"], "required": True},
                    ]},
                })
                try:
                    execute(1, authorize_compose_extract=True)
                except ContinuityError:
                    if valid:
                        raise
                    # An early refusal is acceptable; history may record a failure.
                    reopened = ConversationStore(root / "conversations").get(cid)
                    self.assertFalse(reopened.get("estimate_bundle"))
                    entries = json.loads(store.outcome_store.path.read_text())["entries"]
                    self.assertFalse(any(e["capability"] in {"compose.extract_fields", "compose.aggregate_usd"}
                                         and e.get("success") is True for e in entries))
                    return
                components = [
                    {"step_id": ids[1], "field_id": "price", "label": "price"},
                    {"step_id": ids[1], "field_id": "shipping", "label": "shipping"},
                ]
            else:
                search(1, "Shipping", "1200.00")
                components = [
                    {"step_id": ids[0], "label": "price"},
                    {"step_id": ids[1], "label": "shipping"},
                ]
            try:
                bind(2, "compose.aggregate_usd", {"components": components})
                execute(2, authorize_compose_aggregate=True)
                accepted = True
            except ContinuityError:
                accepted = False

            reopened_store = ConversationStore(root / "conversations")
            reopened = reopened_store.get(cid)
            entries = json.loads(reopened_store.outcome_store.path.read_text())["entries"]
            credits = sum(e["capability"] == "compose.aggregate_usd" and e.get("success") is True
                          for e in entries)
            if valid:
                self.assertTrue(accepted)
                self.assertEqual(reopened["estimate_bundle"]["subtotal_usd"], "2050.00")
                self.assertEqual(credits, 1)
            else:
                self.assertFalse(accepted, f"unsupported currency credited: {price!r}")
                self.assertFalse(reopened.get("estimate_bundle"))
                self.assertEqual(credits, 0)
                if typed:
                    price_field = reopened["task_steps"][1]["result_reference"]["fields"]["price"]
                    self.assertNotEqual(price_field["status"], "verified")
                else:
                    price_ref = reopened["task_steps"][0]["result_reference"]
                    self.assertIsNone(price_ref.get("amount_usd"))

    def test_explicit_usd_controls(self):
        for typed in (False, True):
            with self.subTest(typed=typed):
                self.run_case("USD 850.00", typed=typed, valid=True)

    def test_source_currency_cannot_be_assumed(self):
        for typed in (False, True):
            for price in ("EUR 850.00", "850.00 CAD", "850.00", "$850.00", "USD -850.00"):
                with self.subTest(typed=typed, price=price):
                    self.run_case(price, typed=typed, valid=False)


if __name__ == "__main__":
    unittest.main()
