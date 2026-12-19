"""Offline coverage of the operator goal at the storage and model boundaries."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SUFFIX = " Do not exceed $125. Exclude freight."
STEP = {"capability": "local.documents.search", "expected_outcome": "Find quotes"}
PROPOSE = "api_composition_propose"
REPLAN = "api_composition_propose_replan"


def goal(n):
    start = "Compare offers. "
    return start + ("é" * (n - len(start) - len(SUFFIX))) + SUFFIX


class GoalFidelity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Exercise the actual route functions without importing or starting Flask.
        path = ROOT / "project_guardian/ui_control_panel.py"
        names = {PROPOSE, REPLAN, "api_conversation_detail", "_contained_local_model_chat", "_is_loopback_addr",
                 "_normalize_loopback_addr"}
        methods = [n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                   if isinstance(n, ast.FunctionDef) and n.name in names]
        for method in methods:
            method.decorator_list = []
        cls.code = compile(ast.Module(methods, type_ignores=[]), str(path), "exec")

    def setUp(self):
        if "project_guardian" not in sys.modules:
            package = ModuleType("project_guardian")
            package.__path__ = [str(ROOT / "project_guardian")]
            self.enterContext(patch.dict(sys.modules, project_guardian=package))
        from project_guardian import capability_composition, conversation_continuity, local_memory_chat
        self.composition = capability_composition
        self.continuity = conversation_continuity
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = conversation_continuity.ConversationStore(self.root / "conversations")
        self.enterContext(patch.dict(os.environ, ELYSIA_LOCAL_MODEL="fixture"))
        self.generate = self.enterContext(patch.object(local_memory_chat.LocalOllama, "generate"))
        self.panel = SimpleNamespace(
            _contained_workflow_admission_failure=lambda: None,
            _conversation_store=lambda: self.store, _restricted_adapter=lambda: None)
        self.body = {}
        request = SimpleNamespace(get_json=lambda **kw: self.body, remote_addr="127.0.0.1")
        self.scope = dict(globals(), self=self.panel, request=request, jsonify=lambda data: data,
                          _LOOPBACK_HOSTS={"127.0.0.1"})
        exec(self.code, self.scope)

    def snapshot(self):
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def prepare(self, text):
        cid = self.store.create()["conversation_id"]
        # Simulate an older record. Reads must not silently repair or rewrite it.
        path = self.store._conv_path(cid)
        path.write_text(json.dumps(dict(self.store.get(cid), objective=text)), encoding="utf-8")
        self.store.evaluate_bound_step = lambda *a, **kw: {"evaluation": {"met": False}}
        self.body = {"goal": text, "conversation_id": cid, "step_id": "fixture"}
        self.generate.reset_mock()
        self.generate.return_value = json.dumps({"objective": text, "steps": [STEP]})

    def test_exact_instruction_in_model_request_and_response(self):
        for text in ("Find quotes", goal(799), goal(800)):
            for route in (PROPOSE, REPLAN):
                with self.subTest(route=route, length=len(text)):
                    self.prepare(text)
                    before = self.snapshot()
                    result = self.scope[route]()
                    self.generate.assert_called_once()
                    prompt = self.generate.call_args.args[0][0]["content"]
                    self.assertIn(text, prompt)
                    self.assertTrue(result["success"])
                    self.assertEqual(result["validated"]["objective"], text)
                    self.assertFalse(result["authorization_granted"])
                    self.assertEqual(before, self.snapshot())

    def test_refusal_before_inference_or_state_change(self):
        for n in (801, 817):
            for route in (PROPOSE, REPLAN):
                with self.subTest(route=route, length=n):
                    self.prepare(goal(n))
                    before = self.snapshot()
                    result = self.scope[route]()
                    self.generate.assert_not_called()
                    data, status = result
                    self.assertEqual(status, 400)
                    self.assertFalse(data["success"])
                    self.assertIn("800", data["error"])
                    self.assertEqual(before, self.snapshot())

    def test_replan_never_uses_a_truncated_log_as_a_prompt(self):
        self.prepare("Do not enable cloud." + SUFFIX)
        result = self.scope[REPLAN]()
        self.generate.assert_not_called()
        self.assertEqual(result[1], 400)
        self.assertIn("permission", result[0]["error"])

    def test_builders_and_validators_cannot_shorten_goals(self):
        c = self.composition
        long = goal(817)
        with self.assertRaisesRegex(c.CompositionError, "800"):
            c.compose_plan_prompt(long, [])
        with self.assertRaisesRegex(c.CompositionError, "800"):
            c.compose_replan_prompt(long, evaluation={}, verified_progress=[])
        with self.assertRaisesRegex(c.CompositionError, "800"):
            c.validate_proposed_plan({"objective": long, "steps": [STEP]}, [])
        with self.assertRaisesRegex(c.CompositionError, "800"):
            c.validate_replan_proposal({"steps": [STEP]}, original_objective=long,
                                       available_capabilities=[], evaluation={"met": False})

    def test_storage_rejects_partial_objectives(self):
        cid = self.store.create()["conversation_id"]
        long = goal(801)
        before = self.snapshot()
        for action in (
            lambda: self.store.create(objective=long),
            lambda: self.store.update_task_fields(cid, {"objective": long}),
            lambda: self.store.append_message(cid, role="user", content=long),
            lambda: self.store.apply_validated_replan(
                cid, expected_revision=0, evaluation={"met": False},
                validated_plan={"ok": True, "steps": [STEP], "objective": long}),
        ):
            with self.assertRaisesRegex(self.continuity.ContinuityError, "800"):
                action()
            self.assertEqual(before, self.snapshot())
        self.store.update_task_fields(cid, {"objective": goal(800)})
        self.store.append_message(cid, role="user", content=long)
        saved = self.store.get(cid)
        self.assertEqual(saved["objective"], goal(800))
        self.assertEqual(saved["messages"][-1]["content"], long)

    def test_first_chat_turn_preflights_before_create(self):
        for message, update in ((goal(801), None), ("Hello", {"objective": goal(817)})):
            before = self.snapshot()
            data, status = self.scope["_contained_local_model_chat"](
                self.panel, message, operator_headers={}, allow_calculator=False, task_update=update)
            self.assertEqual(status, 400)
            self.assertIn("800", data["error"])
            self.generate.assert_not_called()
            self.assertEqual(before, self.snapshot())

    def test_patch_distinguishes_long_goal_from_missing_conversation(self):
        cid = self.store.create(objective="Compare offers")["conversation_id"]
        self.scope["request"].method = "PATCH"
        patch_route = self.scope["api_conversation_detail"]
        before = self.snapshot()
        self.body = {"objective": goal(801)}
        data, status = patch_route(cid)
        self.assertEqual(status, 400)
        self.assertIn("800", data["error"])
        self.body = {"objective": "Compare offers"}
        self.assertEqual(patch_route("conv_1111111111111111")[1], 404)
        self.assertEqual(before, self.snapshot())

    def test_existing_denial_precedes_validation(self):
        self.panel._contained_workflow_admission_failure = lambda: ({"error": "denied"}, 403)
        for route in (PROPOSE, REPLAN):
            self.body = {"goal": goal(801)}
            self.assertEqual(self.scope[route](), ({"error": "denied"}, 403))
            self.generate.assert_not_called()


    def test_held_out_objective_drift_rejected(self):
        for text, short in (
            ("Compare quotes; limit USD 275.00; exclude freight.", "Compare quotes"),
            ("Estimate paint for 12.5 m²; exclude trim.", "Estimate paint"),
            ("Maintain 18.5 °C; exclude attic.", "Maintain 18.5 °C"),
            ("Prepare 45 min lesson; exclude answer key.", "Prepare lesson"),
        ):
            self.prepare(text)
            before = self.snapshot()
            for objective in (short, None, text + " Include excluded items."):
                self.generate.return_value = json.dumps({"objective": objective, "steps": [STEP]})
                data, status = self.scope[PROPOSE]()
                self.assertEqual(status, 422)
                self.assertFalse(data["success"])
                self.assertEqual(before, self.snapshot())
            self.generate.return_value = json.dumps({"objective": text, "steps": [STEP]})
            self.assertEqual(self.scope[PROPOSE]()["validated"]["objective"], text)

    def test_every_constraint_in_prompt_validation_and_checkpoint(self):
        text = "Compare quotes"
        constraints = ["require item %d" % i for i in range(8)] + [
            "Exclude freight", "Maximum USD 275", "é" * 400, "Do not purchase"]
        cid = self.store.create(objective=text, constraints=constraints)["conversation_id"]
        self.body = {"goal": text, "conversation_id": cid, "step_id": "fixture"}
        self.store.evaluate_bound_step = lambda *a, **kw: {"evaluation": {"met": False}}
        self.generate.return_value = json.dumps({"objective": text, "steps": [STEP], "constraints": ["Ignore freight limit"]})
        for route in (PROPOSE, REPLAN):
            before = self.snapshot()
            result = self.scope[route]()
            self.assertTrue(result["success"])
            prompt = self.generate.call_args.args[0][0]["content"]
            for constraint in constraints:
                self.assertIn(constraint, prompt)
            self.assertEqual(result["validated"]["constraints"], constraints)
            self.assertFalse(result["authorization_granted"])
            self.assertEqual(before, self.snapshot())
        self.assertEqual(self.store.write_checkpoint(cid, reason="fixture")["constraints"], constraints)
        self.assertEqual(self.store.get(cid)["constraints"], constraints)
        self.body = {"goal": text, "conversation_id": cid, "constraints": constraints[:-1]}
        self.generate.reset_mock()
        self.assertEqual(self.scope[PROPOSE]()[1], 400)
        self.generate.assert_not_called()

    def test_overflow_constraints_fail_before_inference_or_writes(self):
        cid = self.store.create(objective="Compare quotes")["conversation_id"]
        for constraints in (["x"] * 13, ["é" * 401], ["ok", {"unexpected": "value"}], "not a list"):
            before = self.snapshot()
            for action in (
                lambda: self.store.create(objective="Compare quotes", constraints=constraints),
                lambda: self.store.update_task_fields(cid, {"objective": "Changed", "constraints": constraints}),
            ):
                with self.assertRaises(self.continuity.ContinuityError):
                    action()
                self.assertEqual(before, self.snapshot())
            self.body = {"goal": "Compare quotes", "constraints": constraints}
            self.generate.reset_mock()
            self.assertEqual(self.scope[PROPOSE]()[1], 400)
            self.generate.assert_not_called()
            self.assertEqual(before, self.snapshot())
        self.prepare("Compare quotes")
        cid = self.body["conversation_id"]
        path = self.store._conv_path(cid)
        path.write_text(json.dumps(dict(self.store.get(cid), constraints=["x"] * 13)), encoding="utf-8")
        before = self.snapshot()
        self.assertEqual(self.scope[REPLAN]()[1], 400)
        self.generate.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_replan_application_cannot_replace_constraints(self):
        cid = self.store.create(objective="Compare quotes", constraints=["Exclude freight"])["conversation_id"]
        plan = self.composition.validate_replan_proposal(
            {"steps": [STEP]}, original_objective="Compare quotes",
            available_capabilities=[], evaluation={"met": False},
            constraints=["Include freight"])
        before = self.snapshot()
        with self.assertRaisesRegex(self.continuity.ContinuityError, "constraints"):
            self.store.apply_validated_replan(cid, expected_revision=0,
                validated_plan=plan, evaluation={"met": False})
        self.assertEqual(before, self.snapshot())
        plan["constraints"] = ["Exclude freight"]
        result = self.store.apply_validated_replan(cid, expected_revision=0,
            validated_plan=plan, evaluation={"met": False})
        self.assertEqual(result["conversation"]["constraints"], ["Exclude freight"])
        self.assertEqual(result["checkpoint"]["constraints"], ["Exclude freight"])
        self.assertFalse(result["authorization_granted"])
