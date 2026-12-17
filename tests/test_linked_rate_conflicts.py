"""Offline dashboard checks for new competing facts with the original revision intact."""
import json
import unittest
from unittest.mock import patch

import test_linked_labor as fixtures


class LinkedRateConflicts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.LinkedLabor.setUpClass()

    def setUp(self):
        self.c = fixtures.LinkedLabor()
        self.addCleanup(self.c.doCleanups)
        self.c.setUp()

    def chat(self, question, proposal):
        c = self.c
        with patch.object(c.chat.LocalOllama, "generate", return_value=json.dumps(proposal)) as generate:
            result = c.scope["_contained_local_model_chat"](
                c.panel, question, allow_calculator="tool" in proposal, conversation_id=c.cid)
        self.assertIsInstance(result, dict, result)
        self.assertTrue(result["success"])
        return json.loads(generate.call_args.args[0][-1]["content"])

    def project_rate(self, project, rate, previous=None):
        c = self.c
        path = c.runtime.API_PREFIX + "/facts" + (f"/{previous}/corrections" if previous else "")
        result = c.adapter().handle("POST", path, {
            "X-Elysia-Identity": "dashboard-operator", "X-Elysia-Token": "offline"}, {
            "statement": f"Fictional labor rate is USD {rate}/hour.",
            c.runtime.SEMANTIC_LINKS_FIELD: [{"concept": "#crew_cost", "aliases": ["atlas crew"],
                                              "project_id": project, "state": "selected_existing"}]})
        self.assertEqual(result.status, 200 if previous else 201)

    def test_new_alias_conflict_blocks_pending_step_new_binding_and_same_binding_retry(self):
        c = self.c
        args = c.linked()
        self.assertEqual(set(args["rate_source"]), {"message_id", "source_id", "revision", "source_sha256"})
        bind = dict(expected_revision=c.read()["checkpoint_revision"], capability="calculator.labor",
                    arguments=args)
        c.action("bind", 0, **bind)
        self.assertTrue(c.action("bind", 0, **bind)["idempotent"])
        before = c.store().get(c.cid)
        self.assertNotEqual(c.save("50"), c.fact_id)
        with self.subTest("same binding"):
            c.action("bind", 0, 400, **bind)
        with self.subTest("new binding"):
            c.bind(1, args, 400)
        with self.subTest("pending execution"):
            c.run_cost(0, 400)
        self.assertEqual(c.store().get(c.cid), before)
        self.assertTrue(c.read()["messages"][-1].get("rate_review_required"))
        c.bind(1, fixtures.FIXED)
        self.assertEqual(c.run_cost(1)["receipt"]["result"], "1680")

    def test_new_conflict_during_execution_cannot_create_a_receipt(self):
        c = self.c
        c.bind(0, c.linked())
        before = c.store().get(c.cid)
        calculate = c.chat.calculate_local

        def concurrent_save(expression):
            c.save("50")
            return calculate(expression)

        with patch.object(c.chat, "calculate_local", side_effect=concurrent_save):
            c.run_cost(0, 400)
        self.assertEqual(c.store().get(c.cid), before)
        self.assertEqual(c.store().outcome_store.export_store()["entry_count"], 0)

    def test_cached_selection_cannot_replay_an_unbound_calculation(self):
        c = self.c
        c.linked()
        bundle = c.prompt["context_bundle"]

        def replay():
            return c.store().assemble_model_context(c.cid, "Review", memory_bundle=bundle)

        self.assertIn("USD 1680", json.dumps(replay()["recent_conversation"]))
        c.save("50")
        current = replay()
        self.assertNotIn("USD 1680", json.dumps(current["recent_conversation"]))
        self.assertTrue(current["rate_unconfirmed"])

    def test_completed_dependents_are_withheld_on_resume_but_fixed_rate_is_unchanged(self):
        c = self.c
        c.bind(0, c.linked())
        c.run_cost(0)
        c.bind(1, fixtures.FIXED)
        fixed = c.run_cost(1)["receipt"]
        c.action("bind", 2, capability="compose.aggregate_usd", arguments={"source_step_ids": c.ids[:2]})
        self.assertEqual(c.run_cost(2)["estimate_bundle"]["subtotal_usd"], "3360.00")
        before = c.store().get(c.cid)
        c.save("50")
        view = c.read()
        self.assertEqual(c.store().get(c.cid), before)
        self.assertEqual([bool(s.get("rate_review_required")) for s in view["task_steps"]], [True, False, True])
        self.assertTrue(view["estimate_bundle"]["stale"])
        self.assertEqual(view["task_steps"][1]["execution_receipt_id"], fixed["execution_id"])
        prompt = self.chat("What should I review next?", {"answer": "Review the inputs."})
        self.assertNotRegex(json.dumps(prompt), r"\b(?:1680|3360)\b")
        self.assertTrue(prompt["continuity"]["operator_task_state"]["advancement_needs_review"])

    def test_explicit_project_survives_other_project_and_reopen_then_rejects_conflicting_retry(self):
        c = self.c
        self.project_rate("atlas", "35", c.fact_id)
        self.project_rate("boreal", "70")
        self.chat("Calculate Atlas crew labor for 2 painters for 3 days and 8 hours per day on project Atlas.",
                  {"tool": "calculator.labor", "arguments": {
                      "rate_source_id": c.fact_id, "painters": 2, "days": 3, "hours_per_day": 8}})
        args = c.read()["messages"][-1]["labor_calculation"]
        self.assertEqual(args["rate_source"]["source_id"], c.fact_id)
        self.assertEqual(args["rate_source"]["project_id"], "atlas")
        altered = {**args, "rate_source": {**args["rate_source"], "project_id": "boreal"}}
        c.bind(0, altered, 400)
        c.bind(0, args)
        self.assertEqual(c.run_cost(0)["receipt"]["result"], "1680")
        c.action("reopen", 0)
        run = dict(expected_revision=c.read()["checkpoint_revision"], execution_id="exec_" + "d"*16,
                   authorize_record_completion=True, authorize_calculator=True)
        receipt = c.action("execute", 0, **run)["receipt"]
        self.assertEqual(receipt["rate_source"], args["rate_source"])
        self.assertTrue(c.action("execute", 0, **run)["idempotent"])
        before = c.store().get(c.cid)
        self.project_rate("atlas", "50")
        c.action("execute", 0, 400, **run)
        self.assertTrue(c.read()["task_steps"][0].get("rate_review_required"))
        self.assertEqual(c.store().get(c.cid), before)


if __name__ == "__main__":
    unittest.main()
