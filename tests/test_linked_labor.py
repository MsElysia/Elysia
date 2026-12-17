"""Synthetic dashboard exercise. Only transport, route decorators and generation are replaced."""
import ast
from copy import deepcopy
import ipaddress
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import types
from typing import Any, Dict, Optional
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIXED = dict(hourly_rate_usd="35", painters=2, days=3, hours_per_day=8)


class LinkedLabor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse((ROOT / "project_guardian/ui_control_panel.py").read_text(encoding="utf-8"))
        names = {"_contained_local_model_chat", "_conversation_store", "api_conversation_detail",
                 "api_composition_propose", "api_composition_propose_replan",
                 "api_bind_task_step", "api_execute_task_step", "api_reopen_task_step",
                 "_is_loopback_addr", "_normalize_loopback_addr"}
        methods = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in names]
        for method in methods:
            method.decorator_list = []
        cls.code = compile(ast.Module(methods, type_ignores=[]), "dashboard", "exec")

    def setUp(self):
        if "project_guardian" not in sys.modules:
            self.enterContext(patch.dict(sys.modules))
            package = types.ModuleType("project_guardian")
            package.__path__ = [str(ROOT / "project_guardian")]
            sys.modules["project_guardian"] = package
        from project_guardian import restricted_runtime_adapter as runtime
        from project_guardian import local_memory_chat
        self.chat = local_memory_chat
        self.enterContext(patch.dict(os.environ, {"ELYSIA_LOCAL_MODEL": "fixture",
                                                "ELYSIA_CONTEXT_BUDGET_TOKENS": "8192"}))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("No network")))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = runtime
        self.request = types.SimpleNamespace(remote_addr="127.0.0.1", method="GET")
        self.panel = types.SimpleNamespace(
            orchestrator=types.SimpleNamespace(config={"disposable_root": str(self.root)}),
            _contained_startup_active=lambda: True, _dashboard_operator_token=lambda: "offline",
            _restricted_adapter=self.adapter, _conversation_store=self.store)
        self.scope = dict(globals(), self=self.panel, request=self.request, jsonify=lambda value: value,
                          logger=logging.getLogger("offline"), _LOOPBACK_HOSTS={"127.0.0.1"},
                          _DASHBOARD_OPERATOR_IDENTITY="dashboard-operator")
        exec(self.code, self.scope)
        self.fact_id = self.save("35")
        self.cid = self.seed()
        self.ids = [s["step_id"] for s in self.read()["task_steps"]]

    def adapter(self):
        r = self.runtime
        return r.RestrictedRuntimeAdapter(
            principals=[r.LocalPrincipal("dashboard-operator", "offline", r.OPERATOR_FACT_PERMISSIONS)],
            memory_filepath=str(self.root / "memory.json"))

    def save(self, rate, prior=None):
        r = self.runtime
        path = r.API_PREFIX + "/facts" + ("/" + prior + "/corrections" if prior else "")
        response = self.adapter().handle("POST", path, {"X-Elysia-Identity": "dashboard-operator",
                                                       "X-Elysia-Token": "offline"}, {
            "statement": f"Fictional labor rate is USD {rate} per hour.",
            r.SEMANTIC_LINKS_FIELD: [{"concept": "#crew_cost", "aliases": ["atlas crew"],
                                      "state": "selected_existing"}]})
        self.assertEqual(response.status, 200 if prior else 201)
        return response.body["fact"]["fact_id"]

    def store(self):
        return self.scope["_conversation_store"](self.panel)

    def seed(self):
        store = self.store()
        cid = store.create(objective="Atlas estimate", constraints=["Budget ceiling 1700"],
                           completion_condition="Confirm before quoting")["conversation_id"]
        store.commit_operator_task_state(cid, expected_revision=0,
                                         outstanding_steps=["Variable", "Fixed", "Combined"],
                                         next_safe_action="Variable")
        return cid

    def read(self):
        self.request.method = "GET"
        return self.scope["api_conversation_detail"](self.cid)["conversation"]

    def ask(self, grant=True, ordinary=False):
        def fake(messages, **kwargs):
            self.prompt = json.loads(messages[1]["content"])
            if ordinary:
                return json.dumps({"answer": "Review"})
            return json.dumps({"tool": "calculator.labor", "arguments": {
                "rate_source_id": self.fact_id, "painters": 2, "days": 3, "hours_per_day": 8}})
        with patch.object(self.chat.LocalOllama, "generate", side_effect=fake):
            result = self.scope["_contained_local_model_chat"](
                self.panel, "Calculate Atlas crew labor for 2 painters for 3 days and 8 hours per day.",
                allow_calculator=grant, conversation_id=self.cid)
        self.assertIsInstance(result, dict, result)
        self.assertTrue(result["success"])
        self.assertFalse(result["authorization_inherited"])
        return result

    def action(self, action, index, status=200, **body):
        payload = {"expected_revision": self.store().get(self.cid)["checkpoint_revision"], **body}
        self.request.method = "POST"
        self.request.get_json = lambda silent: dict(payload)
        result = self.scope["api_" + action + "_task_step"](self.cid, self.ids[index])
        output, code = result if isinstance(result, tuple) else (result, 200)
        self.assertEqual(code, status, output.get("error"))
        self.assertEqual(output["success"], status == 200)
        return output

    def bind(self, index, args, status=200):
        return self.action("bind", index, status, capability="calculator.labor", arguments=args)

    def run_cost(self, index, status=200):
        return self.action("execute", index, status, authorize_calculator=index != 2,
                           authorize_compose_aggregate=index == 2, authorize_record_completion=True)

    def linked(self):
        self.ask()
        msg = self.read()["messages"][-1]
        self.assertEqual(msg["kind"], "verified_labor")
        return msg["labor_calculation"]

    def requirements_edit(self, current, constraints, done):
        return dict(expected_revision=current["checkpoint_revision"], expected_requirements={
            "constraints": current["constraints"], "completion_condition": current["completion_condition"],
        }, constraints=constraints, completion_condition=done)

    def edit(self, body, status=200):
        self.request.method = "PATCH"
        self.request.get_json = lambda silent: dict(body)
        result = self.scope["api_conversation_detail"](self.cid)
        data, code = result if isinstance(result, tuple) else (result, 200)
        self.assertEqual(code, status)
        self.assertEqual(data["success"], code == 200)
        return data

    def test_budget_and_approval_survive_rate_correction(self):
        expected = {"constraints": ["Budget ceiling 1700"], "completion_condition": "Confirm before quoting"}
        for cost in ("1680", "1920"):
            if cost == "1920":
                self.save("40", self.fact_id)
            result = self.ask()
            self.assertIn(cost, result["reply"])
            self.assertEqual(self.prompt["continuity"].get("task_requirements"), expected)
            self.assertEqual(self.prompt["continuity"]["authorization_state"], "none")
            if cost == "1920":
                self.assertNotIn("1680", json.dumps(self.prompt))

    def test_revisioned_edit_replay_conflict_clear_and_preserve_work(self):
        self.bind(0, FIXED)
        self.run_cost(0)
        before = self.read()
        body = self.requirements_edit(before, ["Under 2000", "Internal only"], "Two people review")
        result = self.edit(body)
        self.assertFalse(result["idempotent"])
        self.assertTrue(self.edit(body)["idempotent"])
        self.edit({**body, "constraints": ["different"]}, 409)
        self.edit({"constraints": []}, 409)
        current = self.read()
        self.assertEqual(current["checkpoint_revision"], before["checkpoint_revision"] + 1)
        for key in ("task_steps", "operator_task_state", "next_safe_action", "outstanding_steps"):
            self.assertEqual(current[key], before[key])
        self.assertEqual(self.store().get_checkpoint(self.cid)["constraints"], body["constraints"])
        self.ask(False, ordinary=True)
        self.assertEqual(self.prompt["continuity"]["task_requirements"]["completion_condition"], "Two people review")
        self.edit(self.requirements_edit(current, [], ""))
        self.ask(False, ordinary=True)
        self.assertNotIn("task_requirements", self.prompt["continuity"])

    def test_edit_detects_uncheckpointed_change_and_malformed_inputs(self):
        before = self.read()
        body = self.requirements_edit(before, ["Keep all 15 entries " + str(i) for i in range(15)], "Review")
        for invalid in (dict(expected_revision=True), dict(constraints=["x" * 401]),
                        dict(constraints=["x"] * 21), dict(completion_condition=["no"]),
                        dict(constraints=[{"fact_id": "abc"}]), dict(constraints=["x\ny"]),
                        dict(outstanding_steps=[]), dict(completion_condition="x" * 801)):
            self.edit({**body, **invalid}, 400)
        self.assertEqual(before, self.read())
        self.store().update_task_fields(self.cid, {"completion_condition": "New condition"})
        self.edit(body, 409)
        self.edit(self.requirements_edit(self.read(), body["constraints"], "Review"))
        self.assertEqual(self.store().get_checkpoint(self.cid)["constraints"], body["constraints"])

    def test_requirements_change_during_inference_discards_reply(self):
        def change(*args, **kwargs):
            self.edit(self.requirements_edit(self.read(), ["Changed during turn"], "Check"))
            return json.dumps({"answer": "Obsolete advice"})
        with patch.object(self.chat.LocalOllama, "generate", side_effect=change):
            response, status = self.scope["_contained_local_model_chat"](
                self.panel, "What remains?", allow_calculator=False, conversation_id=self.cid)
        self.assertEqual(status, 409)
        self.assertIsNone(response["reply"])
        self.assertNotIn("Obsolete advice", json.dumps(self.read()))

    def test_reopen_only_dependent_work_after_restart(self):
        args = self.linked()
        self.assertEqual(args["rate_source"]["revision"], 1)
        self.assertEqual(self.store().outcome_store.export_store()["entry_count"], 0)
        self.bind(0, args)
        self.action("execute", 0, 403, authorize_record_completion=True)
        self.action("execute", 0, 403, authorize_calculator=True)
        first = self.run_cost(0)["receipt"]
        self.assertEqual(first["result"], "1680")
        self.assertEqual(first["rate_source"], args["rate_source"])
        self.bind(1, FIXED)
        fixed = self.run_cost(1)["receipt"]
        self.action("bind", 2, capability="compose.aggregate_usd",
                    arguments={"source_step_ids": self.ids[:2]})
        self.assertEqual(self.run_cost(2)["estimate_bundle"]["subtotal_usd"], "3360.00")
        raw = self.store().get(self.cid)
        self.save("40", self.fact_id)
        view = self.read()
        self.assertEqual(self.store().get(self.cid), raw)
        self.assertTrue(view["estimate_bundle"]["stale"])
        self.assertEqual([bool(s.get("rate_review_required")) for s in view["task_steps"]],
                         [True, False, True])
        for i in range(3):
            ev = self.store().evaluate_bound_step(self.cid, step_id=self.ids[i])
            self.assertEqual(ev["evaluation"]["met"], i == 1)
        self.assertFalse(self.ask(False)["tools_executed"])
        self.assertNotIn("1680", json.dumps(self.prompt))
        self.assertNotIn("3360", json.dumps(self.prompt))
        self.assertTrue(self.prompt["continuity"]["operator_task_state"]["advancement_needs_review"])
        self.action("reopen", 0)
        self.run_cost(0, 400)
        self.bind(0, args, 400)
        fresh = self.linked()
        self.assertEqual(fresh["rate_source"]["revision"], 2)
        self.bind(0, fresh)
        self.assertEqual(self.run_cost(0)["receipt"]["result"], "1920")
        self.assertEqual(self.run_cost(2)["estimate_bundle"]["subtotal_usd"], "3600.00")
        view = self.read()
        self.assertEqual(view["task_steps"][1]["execution_receipt_id"], fixed["execution_id"])
        self.assertIn(first["execution_id"], json.dumps(view["task_steps"][0]["execution_history"]))
        self.assertFalse(any(s.get("rate_review_required") for s in view["task_steps"]))
        self.assertEqual(self.store().chat_summaries(self.cid)["estimate_bundle"]["subtotal_usd"], "3600.00")

    def test_plan_recommendations_exclude_blocked_steps_with_measured_history(self):
        aggregate = "compose.aggregate_usd"
        search = "local.documents.search"
        context = dict(task_class="invoice_totals", required_output_type="usd_aggregate",
                       input_structure="numeric", verification_mode="deterministic_recompute")
        feedback = self.store().outcome_store
        for n in range(12):
            feedback.ingest_receipt(
                dict(execution_id=f"exec_{n:016x}", capability=aggregate, verified=True),
                conversation_id=f"conv_{n:016x}", strategy_context=context, evaluation={"met": True})
        measured = feedback.rank_capabilities([aggregate], strategy_context=context)
        self.assertEqual(measured[0]["recommendation_basis"], "measured_history")
        plan = dict(objective="Total invoices", steps=[
            dict(capability=search, expected_outcome="Find invoices"),
            dict(capability=aggregate, expected_outcome="Calculate total", depends_on=[0])])
        for strategy, expected in [(None, search), (context, None)]:
            with self.subTest(strategy=strategy):
                self.request.method = "POST"
                self.request.get_json = lambda silent: dict(goal=plan["objective"], strategy_context=strategy)
                with patch.object(self.chat.LocalOllama, "generate", return_value=json.dumps(plan)):
                    result = self.scope["api_composition_propose"]()
                self.assertEqual(result["recommended_capability"], expected)
                self.assertEqual(result["capability_ranking"], result["validated"]["ranked_alternatives"])
                self.assertEqual([item["capability"] for item in result["capability_ranking"]],
                                 [search] if expected else [])
                self.assertEqual(result["validated"]["steps"][1]["depends_on"], [0])
                self.assertFalse(result["authorization_granted"])

    def test_rate_correction_blocks_declared_dependency_without_shared_arguments(self):
        steps = [{"capability": "calculator.labor", "expected_outcome": label, "depends_on": deps}
                 for label, deps in (("Variable", []), ("Fixed", [0]))]
        self.store().commit_operator_task_state(self.cid, expected_revision=1, validated_steps=steps)
        self.ids = [s["step_id"] for s in self.read()["task_steps"]]
        self.bind(0, self.linked())
        self.run_cost(0)
        self.bind(1, FIXED)
        self.save("40", self.fact_id)
        self.assertTrue(self.read()["task_steps"][1]["rate_review_required"])
        before = self.store().get(self.cid)
        from project_guardian.conversation_continuity import ContinuityError
        with self.assertRaises(ContinuityError):
            self.store().complete_operator_step(self.cid, expected_revision=before["checkpoint_revision"],
                                                step_id=self.ids[1])
        self.run_cost(1, status=400)
        self.assertEqual(self.store().get(self.cid), before)

    def test_no_unreviewed_or_foreign_links(self):
        args = self.linked()
        for key, bad in (("revision", True), ("source_sha256", "0"*64), ("source_id", "fact_" + "a"*16),
                         ("message_id", "msg_" + "a"*12), ("token", "dummy")):
            changed = deepcopy(args)
            changed["rate_source"][key] = bad
            self.bind(0, changed, 400)
        self.bind(0, {**args, "days": 7}, 400)
        self.bind(0, {**args, "hourly_rate_usd": "45"}, 400)
        self.cid = self.seed()
        self.ids = [s["step_id"] for s in self.read()["task_steps"]]
        self.bind(0, args, 400)
        self.assertIsNone(self.read()["task_steps"][0]["capability"])

    def test_corrected_chat_history_is_not_an_implicit_rate_or_tool_grant(self):
        self.linked()
        self.ask(False, ordinary=True)
        self.assertIn("1680", json.dumps(self.prompt["recent_conversation"]))
        self.save("40", self.fact_id)
        self.ask(False, ordinary=True)
        self.assertFalse(self.prompt["recent_conversation"])
        self.assertIn("1680", self.read()["messages"][1]["content"])
        self.assertNotIn("labor_calculation", self.read()["messages"][-1])
        self.assertEqual(self.read()["task_steps"][0]["status"], "pending")

    def test_pending_consumers_reject_missing_or_revised_source(self):
        self.bind(0, self.linked())
        self.run_cost(0)
        self.bind(1, FIXED)
        self.run_cost(1)
        self.action("bind", 2, capability="compose.aggregate_usd", arguments={"source_step_ids": self.ids[:2]})
        with patch.object(self.panel, "_restricted_adapter", side_effect=OSError("offline")):
            self.assertTrue(self.read()["task_steps"][0]["rate_review_required"])
            self.run_cost(2, 400)
        self.save("40", self.fact_id)
        self.save("35", self.fact_id)
        self.run_cost(2, 400)
        self.assertEqual(self.read()["task_steps"][2]["status"], "pending")

    def test_receipt_retry_must_match_step_and_current_source(self):
        self.bind(0, self.linked())
        revision = self.read()["checkpoint_revision"]
        params = dict(expected_revision=revision, execution_id="exec_" + "a"*16,
                      authorize_record_completion=True, authorize_calculator=True)
        self.action("execute", 0, **params)
        self.assertTrue(self.action("execute", 0, **params)["idempotent"])
        self.save("40", self.fact_id)
        self.action("execute", 1, 409, **params)
        self.action("execute", 0, 400, **params)
        self.assertEqual(self.store().outcome_store.export_store()["entry_count"], 1)

    def test_rate_change_during_calculation_cannot_record_success(self):
        self.bind(0, self.linked())
        before = self.store().get(self.cid)
        calculate = self.chat.calculate_local

        def concurrent_edit(expression):
            self.save("40", self.fact_id)
            return calculate(expression)

        with patch.object(self.chat, "calculate_local", side_effect=concurrent_edit):
            self.run_cost(0, 400)
        self.assertEqual(self.store().get(self.cid), before)
        self.assertEqual(self.store().outcome_store.export_store()["entry_count"], 0)

    def test_correction_after_chat_is_filtered_even_without_binding(self):
        self.ask()
        self.save("40", self.fact_id)
        self.ask(False, ordinary=True)
        self.assertNotIn("1680", json.dumps(self.prompt))
        self.assertEqual(self.read()["next_safe_action"], "Variable")

    def test_divergent_linked_execution_history_requires_review(self):
        self.bind(0, self.linked())
        self.run_cost(0)
        path = self.store()._conv_path(self.cid)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["task_steps"][0]["execution_history"][-1]["rate_source"]["revision"] = 2
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(self.read()["task_steps"][0]["rate_review_required"])

    def test_cached_primary_changed_externally_cannot_authorize_old_price(self):
        cached = self.adapter()
        with patch.object(self.panel, "_restricted_adapter", return_value=cached):
            self.bind(0, self.linked())
            self.save("40", self.fact_id)
            self.assertTrue(self.read()["task_steps"][0]["rate_review_required"])
            self.run_cost(0, 400)
            proposal = {"tool": "calculator.labor", "arguments": {
                "rate_source_id": self.fact_id, "painters": 2, "days": 3, "hours_per_day": 8}}
            with patch.object(self.chat.LocalOllama, "generate", return_value=json.dumps(proposal)):
                output, status = self.scope["_contained_local_model_chat"](
                    self.panel, "Calculate Atlas crew labor.", allow_calculator=True, conversation_id=self.cid)
            self.assertEqual(status, 400)
            self.assertIsNone(output["reply"])
            self.assertNotIn("1680", json.dumps(output))
        self.assertTrue(self.read()["task_steps"][0]["rate_review_required"])
        self.bind(0, self.linked())
        self.assertEqual(self.run_cost(0)["receipt"]["result"], "1920")

    def test_unbound_cached_rate_is_rejected_before_model_input(self):
        cached = self.adapter()
        with patch.object(self.panel, "_restricted_adapter", return_value=cached):
            self.linked()
            self.save("40", self.fact_id)
            with patch.object(self.chat.LocalOllama, "generate") as generate:
                response, status = self.scope["_contained_local_model_chat"](
                    self.panel, "What is the Atlas crew labor rate?", allow_calculator=False,
                    conversation_id=self.cid)
            generate.assert_not_called()
            self.assertEqual(status, 400)
            self.assertIsNone(response["reply"])
            self.assertNotIn("1680", json.dumps(response))

    def test_no_binding_inferred_from_text_or_unselected_evidence(self):
        self.store().append_message(self.cid, role="assistant",
            content="Labor expense: USD 1680. Memory source: " + self.fact_id + ", revision 1.")
        self.assertNotIn("labor_calculation", self.read()["messages"][-1])
        self.ask(False, ordinary=True)
        self.assertNotIn("1680", json.dumps(self.prompt))
        self.linked()
        for bundle in (None, {"evidence": []}, {"project_ambiguity": {"requires_clarification": True}}):
            context = self.store().assemble_model_context(self.cid, "Continue", memory_bundle=bundle)
            self.assertFalse(context["recent_conversation"])
            self.assertTrue(context["rate_unconfirmed"])

    def test_direct_fixed_input_does_not_require_fact_access(self):
        with patch.object(self.panel, "_restricted_adapter", side_effect=AssertionError("No fact load")):
            self.bind(1, dict(hourly_rate_usd="52.30", painters=4, days=1, hours_per_day=7))
            receipt = self.run_cost(1)["receipt"]
            self.assertEqual(receipt["result"], "1464.4")
            self.assertNotIn("rate_source", receipt)


if __name__ == "__main__":
    unittest.main()
