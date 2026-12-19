"""Offline coverage of the operator goal at the storage and model boundaries."""
from __future__ import annotations

import ast
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
from types import MethodType, ModuleType, SimpleNamespace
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
        names = {PROPOSE, REPLAN, "api_conversation_detail", "api_conversation_task_state", "api_bind_task_step", "api_execute_task_step", "api_composition_evaluate_step", "api_composition_rank_capabilities", "api_reopen_task_step", "_contained_local_model_chat", "_is_loopback_addr",
                 "_normalize_loopback_addr", "_contained_workflow_admission_failure",
                 "_contained_data_admission_failure", "_dashboard_operator_auth_failure",
                 "_dashboard_operator_token_matches", "_restricted_routes_enabled",
                 "_contained_startup_active"}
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

    def enable_real_admission(self):
        # Real admission chain with a synthetic dashboard principal. Each
        # route opens its own store, as the real panel does.
        class Response(dict):
            def get_json(self):
                return dict(self)
        self.scope["jsonify"] = Response
        self.scope["_DASHBOARD_OPERATOR_IDENTITY"] = "dashboard-operator"
        self.panel.host = "127.0.0.1"
        self.panel.orchestrator = SimpleNamespace(config={"contained_startup": True})
        self.panel._dashboard_operator_token = lambda: "synthetic-credential"
        for name in ("_contained_workflow_admission_failure", "_contained_data_admission_failure",
                     "_dashboard_operator_auth_failure", "_dashboard_operator_token_matches",
                     "_restricted_routes_enabled", "_contained_startup_active"):
            setattr(self.panel, name, MethodType(self.scope[name], self.panel))
        self.panel._conversation_store = lambda: self.continuity.ConversationStore(self.store.root)
        self.scope["request"].headers = {"X-Elysia-Identity": "dashboard-operator",
                                          "X-Elysia-Token": "synthetic-credential"}

    def test_dashboard_stale_plan_round_trip(self):
        self.enable_real_admission()

        def dashboard_apply(cid, detail, proposal):
            proc = subprocess.run(["node", "tests/test_strategy_recommendation_ui.js", "--plan-bridge"],
                cwd=ROOT, input=json.dumps({"detail": detail, "proposal": proposal}),
                text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            sent = json.loads(proc.stdout)
            self.assertEqual(sent["url"], f"/api/conversations/{cid}/task-state")
            return sent

        original = "Compare synthetic supplier quotes"
        for changed in ({"constraints": ["Exclude freight"]}, {"objective": "Compare local pickup only"}):
            with self.subTest(changed=changed):
                cid = self.store.create(objective=original, constraints=["Include freight"])["conversation_id"]
                request = self.scope["request"]
                request.method = "GET"
                detail = self.scope["api_conversation_detail"](cid)
                self.body = {"goal": original, "conversation_id": cid, "constraints": ["Include freight"]}
                self.generate.return_value = json.dumps({"objective": original, "steps": [
                    {**STEP, "expected_outcome": "Find quotes including freight"}]})
                proposal = self.scope[PROPOSE]()
                self.assertTrue(proposal["success"])
                request.method = "PATCH"
                self.body = changed.copy()
                edited = self.scope["api_conversation_detail"](cid)
                self.assertTrue(edited["success"])
                self.assertEqual(self.store.get(cid)["checkpoint_revision"], 0)
                before = self.snapshot()
                sent = dashboard_apply(cid, detail, proposal)
                self.assertEqual(sent["proposal"]["goal"], original)
                request.method = "POST"
                self.body = sent["body"]
                result = self.scope["api_conversation_task_state"](cid)
                self.assertIsInstance(result, tuple, "Stale dashboard plan was persisted")
                self.assertEqual(result[1], 409)
                self.assertEqual(before, self.snapshot())
                reopened = self.continuity.ConversationStore(self.store.root)
                self.assertEqual(reopened.get(cid)["outstanding_steps"], [])
                self.assertEqual(reopened.get(cid)["checkpoint_revision"], 0)
                # Missing credential denies before store writes.
                headers = request.headers
                request.headers = {}
                self.assertEqual(self.scope["api_conversation_task_state"](cid)[1], 401)
                self.assertEqual(before, self.snapshot())
                request.headers = headers
                # Fresh proposal and actual dashboard save now succeed.
                request.method = "GET"
                detail = self.scope["api_conversation_detail"](cid)
                current = detail["conversation"]
                self.body = {"goal": current["objective"], "conversation_id": cid,
                             "constraints": current["constraints"]}
                self.generate.return_value = json.dumps({"objective": current["objective"], "steps": [
                    {**STEP, "expected_outcome": "Find quotes respecting current requirements"}]})
                proposal = self.scope[PROPOSE]()
                sent = dashboard_apply(cid, detail, proposal)
                self.assertEqual(sent["body"]["plan_context"], {
                    "objective": current["objective"], "constraints": current["constraints"]})
                request.method = "POST"
                self.body = sent["body"]
                result = self.scope["api_conversation_task_state"](cid)
                self.assertTrue(result["saved"])
                self.assertFalse(result["authorization_inherited"])
                self.assertEqual(result["checkpoint"]["constraints"], current["constraints"])
                self.assertEqual(result["checkpoint"]["objective"], current["objective"])
                self.assertEqual(reopened.get(cid)["outstanding_steps"],
                    ["local.documents.search: Find quotes respecting current requirements"])
                self.assertTrue(self.scope["api_conversation_task_state"](cid)["idempotent"])

    def test_shared_store_lock_and_stale_retry(self):
        other = self.continuity.ConversationStore(self.store.root)
        self.assertIs(self.store._lock, other._lock)
        cid = self.store.create(objective="Compare quotes", constraints=["Include freight"])["conversation_id"]
        args = dict(expected_revision=0, outstanding_steps=["Find quotes"],
                    next_safe_action="Find quotes",
                    plan_context={"objective": "Compare quotes", "constraints": ["Include freight"]})
        saved = other.commit_operator_task_state(cid, **args)
        self.assertTrue(saved["saved"])
        self.assertTrue(self.store.commit_operator_task_state(cid, **args)["idempotent"])
        other.update_task_fields(cid, {"constraints": ["Exclude freight"]})
        before = self.snapshot()
        with self.assertRaisesRegex(self.continuity.StaleTaskEditError, "changed"):
            self.store.commit_operator_task_state(cid, **args)
        self.assertEqual(before, self.snapshot())
        # Manual edit does not need proposal context.
        self.assertTrue(other.commit_operator_task_state(cid, expected_revision=1,
            outstanding_steps=["Find freight-free quotes"], next_safe_action="Find freight-free quotes")["saved"])

    def test_malformed_plan_context_rejected_without_writes(self):
        cid = self.store.create(objective="Compare quotes")["conversation_id"]
        self.scope["request"].method = "POST"
        before = self.snapshot()
        for context in (None, [], {}, {"objective": "Compare quotes"},
                        {"objective": "Compare quotes", "constraints": None},
                        {"objective": "Compare quotes", "constraints": [], "authorization": True}):
            self.body = {"expected_revision": 0, "outstanding_steps": ["Find quotes"],
                         "next_safe_action": "Find quotes", "plan_context": context}
            data, status = self.scope["api_conversation_task_state"](cid)
            self.assertEqual(status, 400)
            self.assertFalse(data["saved"])
            self.assertEqual(before, self.snapshot())

    def test_dashboard_plan_dependency_sequence_and_receipt_scope(self):
        objective = "Find a synthetic lesson outline; exclude answer key."
        constraints = ["Exclude answer key"]
        cid = self.store.create(objective=objective, constraints=constraints)["conversation_id"]
        request = self.scope["request"]
        request.method = "GET"
        detail = self.scope["api_conversation_detail"](cid)
        request.method = "POST"
        self.body = {"goal": objective, "conversation_id": cid, "constraints": constraints}
        self.generate.return_value = json.dumps({"objective": objective, "steps": [
            {**STEP, "expected_outcome": "Find lesson outline"},
            {**STEP, "expected_outcome": "Check outline", "depends_on": [0]},
        ]})
        proposal = self.scope[PROPOSE]()
        self.assertTrue(proposal["success"])
        proc = subprocess.run(["node", "tests/test_strategy_recommendation_ui.js", "--plan-bridge"],
            cwd=ROOT, input=json.dumps({"detail": detail, "proposal": proposal}),
            text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.body = json.loads(proc.stdout)["body"]
        result = self.scope["api_conversation_task_state"](cid)
        self.assertTrue(result["saved"])
        steps = result["conversation"]["task_steps"]
        first, child = [s["step_id"] for s in steps]
        self.assertEqual(steps[1]["prerequisite_step_ids"], [first])
        self.assertEqual(result["checkpoint"]["task_steps"], steps)
        self.assertIsNone(steps[1]["capability"])
        self.assertFalse(result["authorization_inherited"])
        self.panel._conversation_store = lambda: self.continuity.ConversationStore(self.store.root)
        docs = self.root / "fixture-docs"
        docs.mkdir()
        (docs / "lesson.txt").write_text("Lesson outline: synthetic sample", encoding="utf-8")
        def call(route, sid, **body):
            request.method = "POST"
            self.body = {"expected_revision": self.store.get(cid)["checkpoint_revision"], **body}
            return self.scope[route](cid, sid)
        for sid in (first, child):
            self.assertTrue(call("api_bind_task_step", sid, capability="local.documents.search",
                arguments={"query": "Lesson outline", "expected_relative_path": "lesson.txt"})["success"])
        grants = {"authorize_documents_search": True, "authorize_record_completion": True,
                  "documents_folder": str(docs)}
        before = self.snapshot()
        response, status = call("api_execute_task_step", child, **grants)
        self.assertEqual(status, 400)
        self.assertIn("prerequisites", response["error"])
        self.assertEqual(before, self.snapshot())
        self.assertTrue(call("api_execute_task_step", first, **grants)["verified"])
        before = self.snapshot()
        self.assertEqual(call("api_execute_task_step", child, authorize_record_completion=True)[1], 403)
        self.assertEqual(before, self.snapshot())
        last = call("api_execute_task_step", child, **grants)
        self.assertTrue(last["verified"])
        request.method = "POST"
        self.body = {"expected_revision": last["checkpoint"]["revision"] - 1,
                     "execution_id": last["receipt"]["execution_id"], "authorize_record_completion": True}
        before = self.snapshot()
        self.assertEqual(self.scope["api_execute_task_step"](cid, child)[1], 403)
        self.assertEqual(before, self.snapshot())
        self.body = {"conversation_id": cid, "step_id": child, "expected_outcome": "Send an email"}
        evaluation = self.scope["api_composition_evaluate_step"]()["evaluation"]
        self.assertFalse(evaluation["met"])
        self.assertTrue(evaluation["historical_receipt_verified"])
        self.assertFalse(evaluation["receipt_verified"])
        self.assertEqual(evaluation["current_evidence_status"], "unknown")
        self.body.update(authorize_documents_search=True, documents_folder=str(docs))
        current = self.scope["api_composition_evaluate_step"]()["evaluation"]
        self.assertTrue(current["receipt_verified"])
        self.assertFalse(current["goal_completion_verified"])
        self.assertTrue(call("api_reopen_task_step", first)["success"])
        record = self.store.get(cid)
        self.assertEqual(record["task_steps"][1]["prerequisite_step_ids"], [first])
        self.assertEqual(record["task_steps"][1]["status"], "pending")
        self.assertTrue(record["task_steps"][1]["result_reference"]["stale"])
        self.assertEqual(self.store.blocked_plan_steps(record), [child])

    def test_plan_text_overflow_refuses_instead_of_clipping(self):
        original = "Compare quotes"
        self.prepare(original)
        self.generate.return_value = json.dumps({"objective": original, "steps": [
            {**STEP, "expected_outcome": "X" * 410 + " Exclude freight."}]})
        before = self.snapshot()
        self.assertEqual(self.scope[PROPOSE]()[1], 422)
        self.assertEqual(before, self.snapshot())

    def test_current_source_plan_execution_and_replay(self):
        self.enable_real_admission()
        from project_guardian import local_documents_search as docs_module
        request = self.scope["request"]
        for change in ("modified", "deleted", "hash_only"):
            with self.subTest(change=change):
                objective = "Read synthetic lesson outline; exclude answer key"
                constraints = ["Exclude answer key"]
                cid = self.store.create(objective=objective, constraints=constraints)["conversation_id"]
                directory = self.root / change
                directory.mkdir()
                root_file = directory / "root.txt"
                root_file.write_text("Outline: 45 minutes", encoding="utf-8")
                (directory / "child.txt").write_text("Review outline", encoding="utf-8")
                (directory / "unrelated.txt").write_text("Other task", encoding="utf-8")
                self.body = {"expected_revision": 0, "plan_context": {"objective": objective, "constraints": constraints},
                    "validated_steps": [
                        {**STEP, "expected_outcome": "Read outline"},
                        {**STEP, "expected_outcome": "Review outline", "depends_on": [0]},
                        {**STEP, "expected_outcome": "Read unrelated task"},
                        *([{**STEP, "expected_outcome": "Confirm outline", "depends_on": [1]}]
                          if change == "modified" else []),
                    ]}
                request.method = "POST"
                result = self.scope["api_conversation_task_state"](cid)
                steps = result["conversation"]["task_steps"]
                first, child, unrelated = [s["step_id"] for s in steps[:3]]
                grandchild = steps[3]["step_id"] if len(steps) > 3 else None
                def call(route, sid, **body):
                    request.method = "POST"
                    self.body = {"expected_revision": self.store.get(cid)["checkpoint_revision"], **body}
                    return self.scope[route](cid, sid)
                for sid, query, filename in ((first, "Outline", "root.txt"),
                                             (child, "Review", "child.txt"), (unrelated, "Other task", "unrelated.txt")):
                    self.assertTrue(call("api_bind_task_step", sid, capability="local.documents.search",
                        arguments={"query": query, "expected_relative_path": filename})["success"])
                if grandchild:
                    self.assertTrue(call("api_bind_task_step", grandchild, capability="local.documents.search",
                        arguments={"query": "Review", "expected_relative_path": "child.txt"})["success"])
                grants = {"authorize_documents_search": True, "authorize_record_completion": True,
                          "documents_folder": str(directory)}
                self.assertTrue(call("api_execute_task_step", unrelated, **grants)["verified"])
                unrelated_receipt = self.store.get(cid)["task_steps"][2].copy()
                receipt = call("api_execute_task_step", first, **grants)
                self.assertTrue(receipt["verified"])
                replay = {"expected_revision": receipt["checkpoint"]["revision"] - 1,
                          "execution_id": receipt["receipt"]["execution_id"], **grants}
                before = self.snapshot()
                current_replay = call("api_execute_task_step", first, **replay)
                with self.subTest(current_retry=True):
                    self.assertTrue(current_replay["idempotent"])
                    self.assertFalse(current_replay["executed"])
                    self.assertFalse(current_replay["advanced"])
                    self.assertEqual(before, self.snapshot())
                if change == "deleted":
                    root_file.unlink()
                elif change == "hash_only":
                    root_file.write_text("Outline: 45 minutes\nUnrelated edit", encoding="utf-8")
                else:
                    root_file.write_text("Outline: 30 minutes", encoding="utf-8")
                before = self.snapshot()
                # No read scope on detail/ranking/evaluation: no folder I/O.
                with patch.object(docs_module, "verify_document_matches", side_effect=AssertionError("ungranted read")), \
                     patch.object(docs_module, "folder_fingerprint", side_effect=AssertionError("ungranted folder")):
                    request.method = "GET"
                    detail = self.scope["api_conversation_detail"](cid)
                    self.assertIn(child, detail["blocked_plan_steps"])
                    self.assertIn(child, detail["plan_evidence_recheck_steps"])
                    self.assertNotIn(child, detail["historically_blocked_plan_steps"])
                    request.method = "POST"
                    self.body = {"conversation_id": cid, "step_id": child,
                                 "expected_revision": self.store.get(cid)["checkpoint_revision"]}
                    self.assertEqual(self.scope["api_composition_rank_capabilities"]()[1], 409)
                    self.body = {"conversation_id": cid, "step_id": first}
                    ev = self.scope["api_composition_evaluate_step"]()["evaluation"]
                    self.assertTrue(ev["historical_receipt_verified"])
                    self.assertFalse(ev["receipt_verified"])
                    self.assertEqual(ev["current_evidence_status"], "unknown")
                    self.assertEqual(call("api_execute_task_step", child,
                                          authorize_record_completion=True)[1], 403)
                self.assertEqual(before, self.snapshot())
                # Explicit grant, wrong root: refuse before reading any matches.
                wrong = self.root / "wrong-folder"
                wrong.mkdir(exist_ok=True)
                with patch.object(docs_module, "verify_document_matches", side_effect=AssertionError("wrong-root read")):
                    self.assertEqual(call("api_execute_task_step", child,
                        **{**grants, "documents_folder": str(wrong)})[1], 400)
                self.assertEqual(call("api_execute_task_step", first, **replay)[1], 400)
                self.assertEqual(call("api_execute_task_step", child, **grants)[1], 400)
                self.body = {"conversation_id": cid, "step_id": first, **grants}
                ev = self.scope["api_composition_evaluate_step"]()["evaluation"]
                self.assertFalse(ev["receipt_verified"])
                self.assertTrue(ev["historical_receipt_verified"])
                self.assertEqual(ev["current_evidence_status"], "unverified")
                self.assertEqual(before, self.snapshot())
                projection = self.store.chat_summaries(cid, authorize_documents_search=True, documents_folder=str(directory))
                self.assertIn(first, projection["stale_step_ids"])
                self.assertNotIn(unrelated, projection["stale_step_ids"])
                self.assertEqual(self.store.get(cid)["task_steps"][2], unrelated_receipt)
                self.assertTrue(call("api_reopen_task_step", first)["success"])
                self.assertIn(child, self.store.blocked_plan_steps(self.store.get(cid)))
                # Explicit repair/reopen followed by a new verified receipt restores the circuit.
                root_file.write_text("Outline: 45 minutes (corrected)", encoding="utf-8")
                self.assertTrue(call("api_execute_task_step", first, **grants)["verified"])
                self.assertTrue(call("api_execute_task_step", child, **grants)["verified"])
                self.assertEqual(self.store.get(cid)["task_steps"][2], unrelated_receipt)
                if grandchild:
                    root_file.write_text("Outline: 20 minutes", encoding="utf-8")
                    before = self.snapshot()
                    self.assertEqual(call("api_execute_task_step", grandchild, **grants)[1], 400)
                    self.body = {"conversation_id": cid, "step_id": child, **grants}
                    ev = self.scope["api_composition_evaluate_step"]()["evaluation"]
                    self.assertTrue(ev["historical_receipt_verified"])
                    self.assertFalse(ev["receipt_verified"])
                    self.assertFalse(ev["prerequisites_ready"])
                    self.assertEqual(before, self.snapshot())
                    self.assertTrue(call("api_reopen_task_step", first)["success"])
                    self.assertEqual(self.store.get(cid)["task_steps"][2], unrelated_receipt)
                    self.assertIn(grandchild, self.store.blocked_plan_steps(self.store.get(cid)))

    def test_current_full_search_match_range(self):
        self.enable_real_admission()
        request = self.scope["request"]
        from project_guardian import local_documents_search as docs_module
        for count, long_body in ((6, ""), (7, ""), (12, ""), (12, "abcdefghij"*23),
                                 (12, "\u65e5"*60), (12, "\u00e9"*60), (7, "\u00e9"*150)):
            with self.subTest(count=count, chars=len(long_body), kind=long_body[:1]):
                directory = self.root / ("range-" + str(count) + "-" + str(len(long_body)) + "-" + str(ord(long_body[0]) if long_body else 0))
                directory.mkdir()
                # A requirement and its path occur only in the last match.
                paths = [directory / f"source-{n:02}.txt" for n in range(count)]
                for n, path in enumerate(paths):
                    path.write_text("  lesson " + ("required phrase" if n == count - 1 else "ordinary")
                                    + (" " + long_body if long_body else "") + "  \n",
                                    encoding="utf-8")
                (directory / "review.txt").write_text("Review task", encoding="utf-8")
                goal = "Read all lesson matches then review"
                cid = self.store.create(objective=goal)["conversation_id"]
                request.method = "POST"
                self.body = {"expected_revision": 0, "plan_context": {"objective": goal, "constraints": []},
                    "validated_steps": [{**STEP, "expected_outcome": "Read lesson matches"},
                                        {**STEP, "expected_outcome": "Review", "depends_on": [0]}]}
                initial = self.scope["api_conversation_task_state"](cid)
                root, child = [s["step_id"] for s in initial["conversation"]["task_steps"]]
                def call(route, sid, **fields):
                    request.method = "POST"
                    self.body = {"expected_revision": self.store.get(cid)["checkpoint_revision"], **fields}
                    return self.scope[route](cid, sid)
                self.assertTrue(call("api_bind_task_step", root, capability="local.documents.search",
                    arguments={"query": "lesson", "min_matches": count, "required_substring": "required phrase",
                               "expected_relative_path": paths[-1].name})["success"])
                self.assertTrue(call("api_bind_task_step", child, capability="local.documents.search",
                    arguments={"query": "Review", "expected_relative_path": "review.txt"})["success"])
                grants = {"authorize_documents_search": True, "authorize_record_completion": True,
                          "documents_folder": str(directory)}
                result = call("api_execute_task_step", root, **grants)
                self.assertIsInstance(result, dict, result)
                self.assertTrue(result["verified"])
                self.assertEqual(result["receipt"]["match_count"], count)
                self.assertLessEqual(len(self.continuity._canonical(json.loads(self.store._checkpoint_path(cid).read_text(encoding="utf-8"))).encode("utf-8")),
                                     self.continuity.MAX_CHECKPOINT_BYTES)
                self.assertFalse(list(self.root.rglob("*.pending.json")))
                step = result["conversation"]["task_steps"][0]
                self.assertEqual(len(step["result_reference"]["excerpts"]), 6)
                proof = step["execution_history"][-1].get("verification_tail")
                if count > 6:
                    self.assertEqual(len(proof), 3)
                    self.assertEqual(len(docs_module.expand_document_tail_paths(proof[0])), count - 6)
                    ref = step["result_reference"]
                    self.assertEqual(ref["excerpt_format"], docs_module.SHARED_EXCERPT_FORMAT)
                    # Persist scope only once; downstream evidence resolves
                    # the same full fields, with no file I/O or new grant.
                    from project_guardian.capability_composition import resolve_upstream_evidence
                    with patch.object(docs_module, "_read_bounded", side_effect=AssertionError("display read")):
                        expanded = resolve_upstream_evidence(result["conversation"]["task_steps"], root)["excerpts"]
                    for stored, hit in zip(ref["excerpts"], expanded):
                        common = {"relative_path", "line", "excerpt_sha256", "source_sha256"}
                        self.assertIn(set(stored), (common | {"excerpt"}, common | {"excerpt_utf8"}))
                        self.assertEqual(hit["folder_fingerprint"], ref["folder_fingerprint"])
                        self.assertEqual(hit["folder_label"], ref["folder_label"])
                        self.assertEqual(hit["filename"], stored["relative_path"].rsplit("/", 1)[-1])
                        self.assertEqual({k: hit[k] for k in common}, {k: stored[k] for k in common})
                        self.assertEqual(__import__("hashlib").sha256(hit["excerpt"].encode("utf-8")).hexdigest(),
                                         stored["excerpt_sha256"])
                else:
                    self.assertIsNone(proof)
                    self.assertNotIn("excerpt_format", step["result_reference"])
                facing = self.store._model_facing_checkpoint(result["checkpoint"])
                self.assertNotIn("verification_tail", facing["task_steps"][0]["execution_history"][-1])
                if count > 6:
                    self.assertEqual(facing["task_steps"][0]["result_reference"]["excerpts"], expanded)
                    self.assertNotIn("excerpt_format", facing["task_steps"][0]["result_reference"])
                replay = {**grants, "expected_revision": result["checkpoint"]["revision"] - 1,
                          "execution_id": result["receipt"]["execution_id"]}
                before = self.snapshot()
                with patch.object(docs_module, "verify_document_matches", side_effect=AssertionError("ungranted read")), \
                     patch.object(docs_module, "folder_fingerprint", side_effect=AssertionError("ungranted folder")):
                    self.body = {"conversation_id": cid, "step_id": root}
                    self.assertFalse(self.scope["api_composition_evaluate_step"]()["evaluation"]["receipt_verified"])
                if count > 6:
                    # Missing tail or altered captured data cannot be accepted
                    # as a smaller successful receipt.
                    import copy
                    for kind in ("missing", "tampered", "prefix", "label", "format"):
                        damaged = copy.deepcopy(result["conversation"]["task_steps"])
                        row = damaged[0]["execution_history"][-1]
                        if kind == "missing":
                            row.pop("verification_tail")
                        elif kind == "tampered":
                            damaged_paths = list(docs_module.expand_document_tail_paths(row["verification_tail"][0]))
                            damaged_paths[-1] = "review.txt"
                            row["verification_tail"][0] = damaged_paths
                        elif kind == "prefix":
                            item = damaged[0]["result_reference"]["excerpts"][0]
                            key = "excerpt" if "excerpt" in item else "excerpt_utf8"
                            item[key] += " modified"
                        elif kind == "label":
                            damaged[0]["result_reference"]["folder_label"] = "changed"
                        else:
                            damaged[0]["result_reference"]["excerpt_format"] = "unknown"
                        with patch.object(docs_module, "verify_document_matches", side_effect=AssertionError("invalid proof read")), \
                             patch.object(docs_module, "reconstruct_document_tail", side_effect=AssertionError("invalid manifest read")):
                            check = self.store._current_evidence_checker(damaged, authorize_documents_search=True,
                                                                        documents_folder=str(directory))
                            self.assertFalse(check(root))
                self.body = {"conversation_id": cid, "step_id": root, **grants}
                current = self.scope["api_composition_evaluate_step"]()["evaluation"]
                self.assertTrue(current["receipt_verified"])
                same = call("api_execute_task_step", root, **replay)
                self.assertTrue(same["verified"])
                self.assertFalse(same["executed"])
                self.assertEqual(before, self.snapshot())
                if long_body:
                    # Near-maximal and multilingual excerpts must also fit
                    # the existing budget for initial and dependent receipts.
                    dependent = call("api_execute_task_step", child, **grants)
                    self.assertIsInstance(dependent, dict, dependent)
                    self.assertTrue(dependent["verified"])
                    self.assertLessEqual(len(self.continuity._canonical(json.loads(self.store._checkpoint_path(cid).read_text(encoding="utf-8"))).encode("utf-8")),
                                         self.continuity.MAX_CHECKPOINT_BYTES)
                    self.assertFalse(list(self.root.rglob("*.pending.json")))
                    continue
                # A late match, beyond the presentation excerpt cap, gets edited.
                if count == 7:
                    paths[-1].unlink()
                else:
                    paths[-1].write_text("lesson required phrase\nchanged bytes", encoding="utf-8")
                before = self.snapshot()
                self.assertEqual(call("api_execute_task_step", root, **replay)[1], 400)
                self.assertEqual(call("api_execute_task_step", child, **grants)[1], 400)
                self.assertEqual(before, self.snapshot())
                self.assertTrue(call("api_reopen_task_step", root)["success"])
                paths[-1].write_text("lesson required phrase\ncorrected", encoding="utf-8")
                again = call("api_execute_task_step", root, **grants)
                self.assertIsInstance(again, dict, again)
                self.assertTrue(again["verified"])
                self.assertTrue(call("api_execute_task_step", child, **grants)["verified"])

    def test_scoped_tail_reconstructs_shared_file_and_match_kinds(self):
        from project_guardian import local_documents_search as docs_module
        directory = self.root / "scope"
        directory.mkdir()
        shared = directory / "needle.txt"
        shared.write_text("\n".join("needle item " + str(i) for i in range(16)), encoding="utf-8")
        unrelated = directory / "other.txt"
        unrelated.write_text("Unrelated private synthetic source", encoding="utf-8")
        captured = docs_module.search_local_documents(str(directory), "needle", authorize_search=True)["matches"]
        self.assertEqual(len(captured), 12)
        self.assertEqual(captured[0]["match_kind"], "filename")
        self.assertTrue(all(hit["relative_path"] == "needle.txt" for hit in captured))
        paths = ["needle.txt"]
        original_read = docs_module._read_bounded
        reads = []
        def read(path, limit):
            reads.append(path)
            self.assertEqual(path, shared)
            self.assertLessEqual(limit, docs_module.DEFAULT_MAX_FILE_BYTES)
            return original_read(path, limit)
        with patch.object(docs_module.os, "scandir", side_effect=AssertionError("unexpected traversal")), \
             patch.object(docs_module, "_read_bounded", side_effect=read):
            with self.assertRaises(docs_module.DocumentSearchError):
                docs_module.reconstruct_document_tail(str(directory), "needle", captured[:6],
                    paths, count=6, authorize_search=False)
            self.assertEqual(reads, [])
            rebuilt = docs_module.reconstruct_document_tail(str(directory), "needle", captured[:6],
                paths, count=6, authorize_search=True)
            self.assertEqual(rebuilt, captured[6:])
            self.assertEqual(reads, [shared])
        # A deterministic token fallback uses the same shared matcher.
        token_file = directory / "tokens.txt"
        token_file.write_text("alpha value beta", encoding="utf-8")
        token = docs_module.search_local_documents(str(directory), "alpha beta", authorize_search=True)["matches"]
        self.assertEqual(token[0]["match_kind"], "token_and")
        self.assertEqual(docs_module.reconstruct_document_tail(str(directory), "alpha beta", [],
                         ["tokens.txt"], count=1, authorize_search=True), token)

    def test_supported_utf8_checkpoint_boundary(self):
        self.enable_real_admission()
        request = self.scope["request"]
        # Independent TEST reproducers, ordinary valid source bodies.
        cases = [
            (12, "accented", "\u00e9" * 150, False),
            (12, "japanese", ("点検記録：設備の状態、測定結果、確認事項を記録しました。 " * 5).strip(), False),
            (12, "nested", "\u00e9" * 123, True),
        ]
        # Sweep the supported match range, several UTF-8 encodings and
        # asymmetric nested paths, including dense near-boundary lengths.
        cases.extend((count, "range", char * n, deep)
                     for count in (7, 8, 10, 12)
                     for char, n in (("x", 240), ("é", 125), ("é", 150), ("日", 125),
                                     ("日", 145), ("😀", 65), ("😀", 75))
                     for deep in (False, True))
        cases.extend((12, "dense", "é" * n, deep)
                     for n in range(105, 161, 2) for deep in (False, True))
        for index, (count, kind, suffix, deep) in enumerate(cases):
            with self.subTest(count=count, kind=kind, chars=len(suffix), deep=deep):
                folder = self.root / ("b" + str(index))
                folder.mkdir()
                for i in range(count):
                    source = folder / f"source_{i:02}.txt"
                    if deep and i >= 6:
                        source = folder / ("d"*60 + str(i)) / ("e"*60) / source.name
                        source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_text(f"CHECKLIST ENTRY {i}: " + suffix, encoding="utf-8")
                (folder / "successor.txt").write_text("FOLLOWUP: independent notes.", encoding="utf-8")
                objective = "Review checklist and followup"
                cid = self.store.create(objective=objective)["conversation_id"]
                request.method = "POST"
                self.body = {"expected_revision": 0, "plan_context": {"objective": objective, "constraints": []},
                             "validated_steps": [{**STEP, "expected_outcome": "Review checklist"},
                                                 {**STEP, "expected_outcome": "Review followup", "depends_on": [0]}]}
                initial = self.scope["api_conversation_task_state"](cid)
                root, child = [s["step_id"] for s in initial["conversation"]["task_steps"]]
                def call(route, sid, **fields):
                    request.method = "POST"
                    self.body = {"expected_revision": self.store.get(cid)["checkpoint_revision"], **fields}
                    return self.scope[route](cid, sid)
                self.assertTrue(call("api_bind_task_step", root, capability="local.documents.search",
                    arguments={"query": "CHECKLIST ENTRY", "min_matches": count})["success"])
                self.assertTrue(call("api_bind_task_step", child, capability="local.documents.search",
                    arguments={"query": "FOLLOWUP", "min_matches": 1})["success"])
                grants = {"authorize_documents_search": True, "authorize_record_completion": True,
                          "documents_folder": str(folder)}
                result = call("api_execute_task_step", root, **grants)
                self.assertIsInstance(result, dict, result)
                self.assertTrue(result["verified"])
                self.assertEqual(result["receipt"]["match_count"], count)
                def check_checkpoint():
                    checkpoint = json.loads(self.store._checkpoint_path(cid).read_text(encoding="utf-8"))
                    self.assertLessEqual(len(self.continuity._canonical(checkpoint).encode("utf-8")),
                                         self.continuity.MAX_CHECKPOINT_BYTES)
                    self.assertFalse(list(self.store._conv_dir(cid).glob("*.pending.json")))
                check_checkpoint()
                # Compare actual persisted bytes with the equivalent legacy
                # scope-duplicated record, without changing any text or match.
                from project_guardian import local_documents_search as docs_module
                old_shape = json.loads(self.store._checkpoint_path(cid).read_text(encoding="utf-8"))
                actual_size = len(self.continuity._canonical(old_shape).encode("utf-8"))
                old_root = old_shape["task_steps"][0]
                reference = old_root["result_reference"]
                reference["excerpts"] = docs_module.expand_document_reference_excerpts(reference)
                reference.pop("excerpt_format")
                old_root["execution_history"][-1].pop("verification_tail")
                old_size = len(self.continuity._canonical(old_shape).encode("utf-8"))
                self.assertLess(actual_size, old_size)
                before = self.snapshot()
                replay = call("api_execute_task_step", root, **grants,
                              expected_revision=result["checkpoint"]["revision"] - 1,
                              execution_id=result["receipt"]["execution_id"])
                self.assertTrue(replay["verified"])
                self.assertFalse(replay["executed"])
                self.assertEqual(before, self.snapshot())
                dependent = call("api_execute_task_step", child, **grants)
                self.assertIsInstance(dependent, dict, dependent)
                self.assertTrue(dependent["verified"])
                check_checkpoint()

    def test_compact_document_encoding_exact_and_bounded(self):
        import hashlib
        import base64
        import zlib
        from project_guardian import local_documents_search as docs_module
        for text in ("Short text", "点検記録：設備の状態" * 20, "\u00e9" * 150, "\U0001f600" * 150,
                     "  exact whitespace\n", " ".join(str(i) for i in range(90))):
            with self.subTest(length=len(text)):
                text = text[:docs_module.DEFAULT_MAX_EXCERPT_CHARS]
                row = {"relative_path": "source.txt", "line": 1, "excerpt": text,
                       "excerpt_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                       "source_sha256": "a" * 64}
                compact = docs_module.compact_document_excerpt(row)
                ref = {"excerpts": [compact] * 6, "excerpt_format": docs_module.SHARED_EXCERPT_FORMAT,
                       "folder_fingerprint": "a" * 16, "folder_label": "fixture", "match_count": 12}
                expanded = docs_module.expand_document_reference_excerpts(ref)[0]
                self.assertEqual(expanded["excerpt"], text)
                self.assertEqual(expanded["excerpt_sha256"], row["excerpt_sha256"])
                self.assertLessEqual(len(self.continuity._canonical(compact)), len(self.continuity._canonical(row)))
        paths = ["\"unicode-é/" + "repeat"*20 + str(i) + ".txt" for i in range(6)]
        packed = docs_module.compact_document_tail_paths(paths)
        self.assertEqual(docs_module.expand_document_tail_paths(packed), paths)
        payload = "z1:" + base64.urlsafe_b64encode(zlib.compress(b"x" * 2048)).decode("ascii")
        with self.assertRaises(docs_module.DocumentSearchError):
            docs_module._expand_utf8(payload, limit=1128)
        for bad in ("z1:not valid!", "u1:!!!", "z1:" + base64.urlsafe_b64encode(zlib.compress(b"abc") + b"trailing").decode("ascii")):
            with self.assertRaises(docs_module.DocumentSearchError):
                docs_module._expand_utf8(bad, limit=64)
