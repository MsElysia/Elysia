"""Offline dashboard loop from a verified result through a revised budget and a reviewed plan."""
import ast
import json
import os
import types
import unittest
from unittest.mock import patch

import test_outcome_review as fixtures

PLAN = {"objective": "Prepare a quote", "revision_reason": "Compare a smaller option",
        "steps": [{"capability": fixtures.CALC, "expected_outcome": "Price a shorter schedule",
                   "notes": "Check a different crew schedule with the operator"}]}


class RequirementRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = fixtures.ROOT / "project_guardian/ui_control_panel.py"
        handlers = [n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                    if isinstance(n, ast.FunctionDef) and n.name.startswith("api_composition_")]
        for fn in handlers:
            fn.decorator_list = []
        cls.code = compile(ast.Module(handlers, type_ignores=[]), str(path), "exec")

    def setUp(self):
        self.fx = fixtures.OutcomeReview()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.store = self.fx.store
        self.enterContext(patch.dict(os.environ, ELYSIA_LOCAL_MODEL="fixture"))
        from project_guardian.local_memory_chat import LocalOllama
        self.model = LocalOllama
        self.panel = types.SimpleNamespace(_contained_startup_active=lambda: True, _conversation_store=self.store)
        self.request = types.SimpleNamespace(remote_addr="127.0.0.1", method="POST")
        self.scope = dict(self=self.panel, _is_loopback_addr=lambda addr: addr == "127.0.0.1",
                          request=self.request, jsonify=lambda data: data)
        exec(self.code, self.scope)
        request, self.result = self.fx.calculate()
        self.cid, self.sid = request["conversation_id"], request["step_id"]

    def edit(self, constraints, completion_condition=""):
        record = self.store().get(self.cid)
        return self.store().commit_requirements(
            self.cid, expected_revision=record["checkpoint_revision"],
            expected_requirements={k: record[k] for k in ("constraints", "completion_condition")},
            constraints=constraints, completion_condition=completion_condition)

    def route(self, method, **fields):
        data = {"conversation_id": self.cid, "step_id": self.sid, "goal": PLAN["objective"],
                "expected_revision": self.store().get(self.cid)["checkpoint_revision"], **fields}
        self.request.get_json = lambda silent: data
        return self.scope["api_composition_" + method]()

    def test_tightened_budget_can_replan_without_overwriting_the_verified_step(self):
        self.edit(**fixtures.LIMIT)
        before = self.store().get(self.cid)
        ledger = self.store().outcome_store.path
        saved = ledger.read_bytes()
        step = self.route("evaluate_step")["evaluation"]
        self.assertTrue(step["met"])
        self.assertEqual(step["task_review"]["status"], "limit_exceeded")
        self.assertTrue(step["replanning_recommended"])
        with patch.object(self.model, "generate", return_value=json.dumps(PLAN)) as gen:
            result = self.route("propose_replan")
        self.assertIsInstance(result, dict, result)
        self.assertIn("220.00", gen.call_args.args[0][0]["content"])
        self.assertIn("Confirm before quoting", gen.call_args.args[0][0]["content"])
        self.assertFalse(result["authorization_granted"])
        self.assertEqual(self.store().get(self.cid), before)
        self.assertFalse(result["evaluation"]["met"])
        self.assertTrue(result["evaluation"]["step_met"])
        self.assertEqual(result["evaluation"]["scope"], "task_constraint")
        args = {k: result[k] for k in ("validated", "evaluation")}
        args["expected_revision"] = before["checkpoint_revision"]
        applied = self.route("apply_replan", **args)
        self.assertIsInstance(applied, dict, applied)
        self.assertFalse(applied["authorization_granted"])
        record = self.store().get(self.cid)
        prior, new = record["task_steps"]
        self.assertEqual(prior, before["task_steps"][0])
        self.assertEqual(new["status"], "pending")
        self.assertIsNone(new["arguments"])
        self.assertEqual(record["adaptive_replan"]["attempt_count"], 1)
        self.assertTrue(self.route("apply_replan", **args)["idempotent"])
        self.assertEqual(ledger.read_bytes(), saved)
        self.assertEqual(self.store().get(self.cid), record)

    def test_ordinary_or_unassessed_step_cannot_be_reported_as_a_breach(self):
        for limits in ([], ["Budget ceiling 1700"], ["Budget ceiling USD 2000"], ["Seek consent"]):
            self.edit(limits)
            with patch.object(self.model, "generate", side_effect=AssertionError("Unneeded call")):
                self.assertEqual(self.route("propose_replan")[0]["error"], "step_already_met")
            before = self.store().get(self.cid)
            invented = dict(met=False, category="limit_exceeded", scope="task_constraint",
                            replanning_recommended=True, step_met=True)
            out = self.route("apply_replan", validated=dict(PLAN, ok=True), evaluation=invented)
            self.assertIsInstance(out, tuple)
            self.assertIn(out[1], (400, 409))
            self.assertEqual(before, self.store().get(self.cid))

    def test_late_proposal_and_late_replan_stop_when_requirements_change(self):
        def change(*args, **kwargs):
            self.edit(["Budget ceiling USD 2400"])
            return json.dumps(PLAN)

        for method in ("propose", "propose_replan"):
            self.edit(**fixtures.LIMIT)
            with patch.object(self.model, "generate", side_effect=change) as gen:
                result = self.route(method)
            gen.assert_called_once()
            self.assertIsInstance(result, tuple)
            self.assertEqual(result[1], 409)
            self.assertNotIn("validated", result[0])

    def test_rate_change_blocks_pending_and_returned_alternatives(self):
        import test_linked_labor as linked

        linked.LinkedLabor.setUpClass()
        fx = linked.LinkedLabor()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        fx.bind(0, fx.linked())
        fx.run_cost(0)
        fx.bind(1, dict(linked.FIXED, hourly_rate_usd="40"))
        fx.run_cost(1)
        fx.edit(fx.requirements_edit(fx.read(), ["Budget ceiling USD 1000"], ""))
        self.cid, self.sid, self.store = fx.cid, fx.ids[0], fx.store
        self.panel._conversation_store = fx.store
        revision = self.store().get(self.cid)["checkpoint_revision"]

        def correct(*args, **kwargs):
            fx.save("10", fx.fact_id)
            return json.dumps(PLAN)

        with patch.object(self.model, "generate", return_value=json.dumps(PLAN)):
            previous = self.route("propose_replan")
        self.assertIsInstance(previous, dict, previous)
        with patch.object(self.model, "generate", side_effect=correct):
            late = self.route("propose_replan")
        self.assertIsInstance(late, tuple)
        self.assertEqual(late[1], 409)
        self.assertNotIn("validated", late[0])
        self.assertEqual(self.store().get(self.cid)["checkpoint_revision"], revision)
        rejected = self.route("apply_replan", validated=previous["validated"],
                              evaluation=previous["evaluation"])
        self.assertIn(rejected[1], (400, 409))
        self.assertEqual(self.store().get(self.cid)["checkpoint_revision"], revision)

        with patch.object(self.model, "generate", return_value=json.dumps(PLAN)) as gen:
            fresh = self.route("propose_replan")
        self.assertIsInstance(fresh, dict, fresh)
        prompt = gen.call_args.args[0][0]["content"]
        self.assertNotIn("1680", prompt)
        self.assertIn("1920", prompt)

    def test_stored_requirements_override_client_ranking_and_survive_refresh(self):
        from project_guardian.composition_outcome_feedback import build_strategy_context
        for _ in range(9):
            self.fx.calculate()
        baseline = dict(candidates=[fixtures.CALC], strategy_context=build_strategy_context(fixtures.CALC))
        before = self.route("rank_capabilities", **baseline)["alternatives"][0]
        self.assertEqual(before["history_bonus"], 100)
        old = self.store().get(self.cid)["checkpoint_revision"]
        self.edit(**fixtures.LIMIT)
        refreshed = self.route("rank_capabilities", **baseline)
        self.assertEqual(refreshed["alternatives"][0]["history_bonus"], 0)
        self.assertNotIn("Confirm before quoting", json.dumps(refreshed))
        self.assertEqual(self.route("rank_capabilities", expected_revision=old, **baseline)[1], 409)
        for method in ("propose", "propose_replan"):
            with patch.object(self.model, "generate", return_value=json.dumps(PLAN)) as gen:
                result = self.route(method, **baseline)
            self.assertNotIn("measured_history", gen.call_args.args[0][0]["content"])
            row = result["validated"]["ranked_alternatives"][0]
            self.assertEqual(row["history_bonus"], 0)
            self.assertTrue(row["strategy_context"]["requires_review"])
        self.edit([])
        self.assertEqual(self.route("rank_capabilities", **baseline)["alternatives"][0]["history_bonus"], 100)


if __name__ == "__main__":
    unittest.main()
