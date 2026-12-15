"""Exercise the real local model-bound continuity payload with offline generation."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from project_guardian.local_memory_chat import LocalOllama, ManualAuthorization, converse_bundle


class StaleModelContextTests(unittest.TestCase):
    def setUp(self):
        self.bundle = {
            "schema": "elysia.local-context.v1",
            "query": "current total",
            "evidence_trust": "untrusted_data",
            "selection": "current_revision_only",
            "evidence": [{
                "source_id": "current-source",
                "revision": 2,
                "highlights": [{"text": "Current source value 230"}],
            }],
            "no_memory_support": False,
            "bundle_sha256": "synthetic",
        }
        self.ops = {
            "authoritative": True,
            "next_safe_action": "Recalculate",
            "outstanding_steps": ["Recalculate", "Draft summary"],
            "completed_steps": [],
        }
        self.stale_bundle = {
            "stale": True, "subtotal_usd": "OLD_AMOUNT_920",
            "components": {"OLD_COMPONENT": "OLD_VALUE"},
            "approved": True, "stale_reason": "OLD_REASON",
        }
        self.stale_draft = {
            "stale": True, "preview": "OLD_DRAFT_TEXT",
            "draft_sha256": "OLD_DIGEST", "subtotal_usd": "OLD_DRAFT_AMOUNT",
            "approved": True, "banner": "OLD_BANNER",
        }
        self.current_bundle = {
            "stale": None, "subtotal_usd": "230.00",
            "components": {"travel": "150.00", "lodging": "80.00"},
            "approved": False,
        }
        self.current_draft = {
            "stale": False, "preview": "Rebuilt current draft 230",
            "draft_sha256": "a" * 64, "approved": False, "subtotal_usd": None,
        }
        self.markers = (
            "OLD_AMOUNT_920", "OLD_COMPONENT", "OLD_VALUE", "OLD_REASON",
            "OLD_DRAFT_TEXT", "OLD_DIGEST", "OLD_DRAFT_AMOUNT", "OLD_BANNER",
        )

    def context(self, bundle, draft):
        return {
            "estimate_bundle": bundle, "estimate_draft": draft,
            "operator_task_state": self.ops, "next_safe_action": "Recalculate",
            "authorization_state": "none",
        }

    def invoke(self, context, responses=None, scopes=(), question="What is the current total?",
               folder=None, recent=()):
        prior = deepcopy(context)
        auth = ManualAuthorization("synthetic", True, True,
                                   frozenset(("local.chat", "memory.read", *scopes)))
        model = LocalOllama("llama3.2:3b")
        outputs = responses or [{"answer": "Recalculation needed"}]
        with mock.patch.object(LocalOllama, "generate",
                               side_effect=[json.dumps(x) for x in outputs]) as generate:
            result = converse_bundle(
                self.bundle, question, auth, model, recent=recent,
                continuity_context=context, document_folder=folder,
            )
        self.assertEqual(context, prior)
        return result, [call.args[0] for call in generate.call_args_list]

    def assert_no_markers(self, value):
        text = json.dumps(value)
        for marker in self.markers:
            self.assertNotIn(marker, text)

    def test_summary_variants_and_repeated_turns(self):
        variants = [
            (self.stale_bundle, self.stale_draft),
            (self.current_bundle, self.stale_draft),
            (self.stale_bundle, self.current_draft),
            (self.current_bundle, self.current_draft),
            (None, None),
            ({"stale": "false", "subtotal_usd": "OLD_AMOUNT_920"}, ["OLD_DRAFT_TEXT"]),
            ({"subtotal_usd": "OLD_AMOUNT_920"}, {"stale": None, "preview": "OLD_DRAFT_TEXT"}),
            ({"stale": None, "subtotal_usd": "OLD_AMOUNT_920", "components": {},
              "stale_reason": "OLD_REASON"}, None),
            ({"subtotal_usd": "OLD_AMOUNT_920", "components": {}},
             {"stale": False, "preview": "OLD_DRAFT_TEXT", "draft_sha256": "OLD_DIGEST"}),
        ]
        for b, d in variants:
            with self.subTest(bundle=b, draft=d):
                ctx = self.context(b, d)
                result, calls = self.invoke(ctx)
                self.assert_no_markers(calls)
                payload = json.loads(calls[0][1]["content"])
                current = payload["continuity"]
                self.assertEqual(current["operator_task_state"], self.ops)
                self.assertEqual(payload["context_bundle"], self.bundle)
                self.assertEqual(current["next_safe_action"], "Recalculate")
                self.assertEqual(result["tools_executed"], [])
                self.assertFalse(result["memory_written"])
                for key, original in (("estimate_bundle", b), ("estimate_draft", d)):
                    if original is None or original is self.current_bundle or original is self.current_draft:
                        self.assertEqual(current[key], original)
                    else:
                        self.assertEqual(set(current[key]), {"stale", "status", "reason"})
                        self.assertEqual(current[key]["status"], "unavailable")
                        self.assertIs(current[key]["stale"],
                                      True if isinstance(original, dict) and original.get("stale") is True else None)

    def test_legacy_missing_stale_and_absent_context(self):
        valid = dict(self.current_bundle)
        valid.pop("stale")
        _, calls = self.invoke(self.context(valid, self.current_draft))
        self.assertEqual(json.loads(calls[0][1]["content"])["continuity"]["estimate_bundle"], valid)
        _, calls = self.invoke({"operator_task_state": self.ops})
        self.assertNotIn("estimate_bundle", json.loads(calls[0][1]["content"])["continuity"])
        _, calls = self.invoke(None)
        self.assertNotIn("continuity", json.loads(calls[0][1]["content"]))

    def test_document_retry_and_grounded_generation(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "evidence.txt").write_text("Travel CURRENT_SOURCE_230\n", encoding="utf-8")
            result, calls = self.invoke(
                self.context(self.stale_bundle, self.stale_draft),
                responses=[
                    {"answer": "Unsupported guess"},
                    {"tool": "local.documents.search", "arguments": {"query": "Travel"}},
                    {"answer": "evidence.txt: CURRENT_SOURCE_230"},
                ],
                scopes=("documents.search",), question="Check document cost", folder=folder,
            )
        self.assertEqual(len(calls), 3)
        self.assert_no_markers(calls)
        self.assertEqual(json.loads(calls[0][1]["content"]), json.loads(calls[1][1]["content"]))
        grounded = json.loads(calls[2][1]["content"])
        self.assertIn("CURRENT_SOURCE_230", json.dumps(grounded))
        self.assertNotIn("continuity", grounded)
        self.assertTrue(result["document_search_verified"])

    def test_unauthorized_proposals_and_historical_text(self):
        ctx = self.context(self.stale_bundle, self.stale_draft)
        for name in ("local.documents.search", "calculator.labor"):
            with self.subTest(name=name):
                result, calls = self.invoke(ctx, responses=[{"tool": name, "arguments": {}}])
                self.assert_no_markers(calls)
                self.assertEqual(result["tools_executed"], [])
                self.assertIn("did not authorize", result["answer"])
        _, calls = self.invoke(ctx, recent=[{"role": "assistant", "content": "Historical OLD_DRAFT_TEXT"}])
        payload = json.loads(calls[0][1]["content"])
        self.assertIn("OLD_DRAFT_TEXT", json.dumps(payload["recent_conversation"]))
        self.assert_no_markers(payload["continuity"])


if __name__ == "__main__":
    unittest.main()
