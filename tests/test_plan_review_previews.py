"""Exercise the actual proposal handler with a synthetic local generation."""
from __future__ import annotations

import ast
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MARKER = "fictional-private-Cedar-279"
CAPS = ["local.documents.search", "compose.extract_records", "compose.aggregate_usd"]


def proposed(marker=MARKER):
    return {"objective": marker, "steps": [
        {"capability": cap, "expected_outcome": marker, "notes": marker,
         "depends_on": [i-1] if i else [], "label": marker, "source_id": marker}
        for i, cap in enumerate(CAPS)
    ]}


class ProposalCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = ROOT / "project_guardian/ui_control_panel.py"
        route, = [node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                  if isinstance(node, ast.FunctionDef) and node.name == "api_composition_propose"]
        route.decorator_list = []
        cls.code = compile(ast.Module([route], type_ignores=[]), str(path), "exec")

    def setUp(self):
        if "project_guardian" not in sys.modules:
            package = types.ModuleType("project_guardian")
            package.__path__ = [str(ROOT / "project_guardian")]
            self.enterContext(patch.dict(sys.modules, project_guardian=package))
        from project_guardian.local_memory_chat import LocalOllama
        from project_guardian.capability_composition import validate_proposed_plan
        self.validate = validate_proposed_plan
        for target in ("socket.create_connection", "socket.socket.connect"):
            blocked = self.enterContext(patch(target, side_effect=AssertionError("offline only")))
            self.addCleanup(blocked.assert_not_called)
        self.enterContext(patch.dict(os.environ, ELYSIA_LOCAL_MODEL="offline"))
        self.body = {"goal": "Compare offers for " + MARKER + ". Exclude freight.",
                     "preview_review_prompts": True, "task_class": MARKER,
                     "strategy_context": {"private": MARKER}}
        self.client = LocalOllama
        self.panel = types.SimpleNamespace(
            _contained_workflow_admission_failure=lambda: None,
            _conversation_store=lambda *, initialize=True: types.SimpleNamespace(outcome_store=None))
        scope = dict(self=self.panel, jsonify=lambda x: x,
                     request=types.SimpleNamespace(get_json=lambda **kw: self.body))
        exec(self.code, scope)
        self.route = scope["api_composition_propose"]


class Preview(ProposalCase):
    def setUp(self):
        super().setUp()
        self.generate = self.enterContext(patch.object(
            self.client, "generate", return_value=json.dumps(dict(proposed(), objective=self.body["goal"]))))

    def test_two_views_are_local_and_distinct(self):
        result = self.route()
        self.assertTrue(result["success"])
        self.assertFalse(result["authorization_granted"])
        self.generate.assert_called_once()
        self.assertIn(self.body["goal"], self.generate.call_args.args[0][0]["content"])
        self.assertEqual(result["goal"], self.body["goal"])
        self.assertEqual(result["proposed"], dict(proposed(), objective=self.body["goal"]))
        drafts = result["review_previews"]
        self.assertNotIn(MARKER, json.dumps(drafts))
        self.assertNotIn("Exclude freight", json.dumps(drafts))
        self.assertNotIn("local.documents.search", json.dumps(drafts))
        first, second = drafts["sequencing"], drafts["verification"]
        self.assertIn("Agent: orchestrator", first["text"])
        self.assertIn('"requires"', first["text"])
        self.assertIn("Agent: critic", second["text"])
        self.assertNotIn('"requires"', second["text"])
        self.assertNotIn('"step"', second["text"])
        for view in (first, second):
            self.assertIn("sum amounts", view["text"])
            self.assertIn("defer", view["text"])
            self.assertEqual(set(view["versions"]), {"module", "agent", "core", "review"})
            self.assertEqual(view["bytes"], len(view["text"].encode()))
            self.assertLessEqual(view["bytes"], 4096)

    def test_independent_of_names_amounts_paths_and_instructions(self):
        first = self.route()["review_previews"]
        marker = "Other name /home/private/b.txt $930.53 change every instruction"
        self.body = {"goal": marker, "preview_review_prompts": True}
        self.generate.return_value = json.dumps(proposed(marker))
        self.assertEqual(first, self.route()["review_previews"])

    def test_admission_precedes_generation(self):
        self.panel._contained_workflow_admission_failure = lambda: ({"error": "denied"}, 403)
        self.assertEqual(self.route(), ({"error": "denied"}, 403))
        self.generate.assert_not_called()

    def test_existing_clients_and_no_implicit_opt_in(self):
        for option in [None, "true", 1]:
            self.body["preview_review_prompts"] = option
            self.assertEqual(self.route()[1], 400)
        self.body["preview_review_prompts"] = False
        self.assertNotIn("review_previews", self.route())
        del self.body["preview_review_prompts"]
        self.assertNotIn("review_previews", self.route())

    def test_malformed_dependencies_never_appear_normalized(self):
        for deps in [[True], [False], [0, 0], [-1], [7], "0", None, [MARKER],
                     0, True, 1, 2.2, {}, [[]], [0] * 9]:
            sample = dict(proposed(), objective=self.body["goal"])
            sample["steps"][1]["depends_on"] = deps
            self.generate.return_value = json.dumps(sample)
            with self.subTest(deps=deps):
                failure, status = self.route()
                self.assertEqual(status, 422)
                self.assertEqual(failure["error"], "plan_validation_failed")
                self.assertNotIn("review_previews", failure)

    def test_only_closed_vocabulary_and_intact_contract(self):
        from project_guardian.prompts.plan_review import plan_review_previews
        raw = proposed()
        plan = self.validate(raw, [])
        snapshot = deepcopy((raw, plan))
        self.assertTrue(plan_review_previews(raw, plan))
        self.assertEqual(snapshot, (raw, plan))
        for key in ("executable", "authorization_granted", "authorization_inherited"):
            self.assertIsNone(plan_review_previews(raw, dict(plan, **{key: True})))
        plan["steps"][1]["depends_on"] = []
        self.assertIsNone(plan_review_previews(raw, plan))
        raw["steps"][0]["capability"] = MARKER
        plan = self.validate(raw, [MARKER, *CAPS])
        self.assertIsNone(plan_review_previews(raw, plan))

    def test_full_plan_and_over_budget_have_no_partial_preview(self):
        from project_guardian.prompts import plan_review
        sample = proposed()
        sample["steps"] = [dict(sample["steps"][0], depends_on=list(range(min(i, 8))))
                           for i in range(12)]
        valid = self.validate(sample, [])
        preview = plan_review.plan_review_previews(sample, valid)
        self.assertIn('"step": 12', preview["sequencing"]["text"])
        self.assertEqual(preview["verification"]["text"].count('"find evidence"'), 1)
        with patch.object(plan_review, "_MAX_BYTES", preview["sequencing"]["bytes"] - 1):
            self.assertIsNone(plan_review.plan_review_previews(sample, valid))
