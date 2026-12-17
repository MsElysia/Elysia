"""Private task requirements restrict the use of verified step history."""
import json
import unittest

import test_outcome_review as fixtures


class RequirementRanking(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.OutcomeReview()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.store = self.fx.store  # A fresh store on every call.

    def assert_suitability_only(self, row):
        self.assertEqual(row["recommendation_basis"], "current_suitability")
        self.assertEqual(row["history_bonus"], 0)
        self.assertEqual(row["usefulness_score"], 10 * row["suitability_score"])
        self.assertEqual(row["latency_note"], "unknown")
        self.assertFalse(row["authorization_granted"])
        self.assertTrue(row["strategy_context"]["requires_review"])
        self.assertFalse(row["strategy_context"]["comparable_to_request"])
        self.assertIn("review", row["rationale"])
        for report in (row, row["stats"]):
            self.assertFalse(report["evidence_sufficient"])
            self.assertEqual(report["reliability"], "unknown")
        self.assertEqual(row["stats"]["sample_size"], 0)
        self.assertEqual(row["stats"]["verified_success_count"], 0)
        self.assertIsNone(row["stats"]["observed_success_rate_numerator"])
        self.assertIsNone(row["stats"]["observed_success_rate_denominator"])
        self.assertIsNone(row["stats"]["mean_duration_ms"])

    def test_adding_changing_and_clearing_requirements_after_verified_work(self):
        from project_guardian.composition_outcome_feedback import build_strategy_context

        for _ in range(10):
            request, result = self.fx.calculate()
        cid = request["conversation_id"]
        original = self.fx.rank()
        self.assertEqual(original["history_bonus"], 100)
        ledger = self.store().outcome_store.path
        before = ledger.read_bytes()
        empty = dict(constraints=[], completion_condition="")
        current = empty
        for desired, status in (
            (fixtures.LIMIT, "limit_exceeded"),
            (dict(constraints=["Budget ceiling USD 2000"], completion_condition=""), "review_required"),
            (dict(constraints=[], completion_condition="Confirm before quoting"), "review_required"),
            (empty, None),
        ):
            with self.subTest(desired=desired):
                store = self.store()
                store.commit_requirements(cid, expected_revision=store.get(cid)["checkpoint_revision"],
                                          expected_requirements=current, **desired)
                current = desired
                resumed = self.store()
                record = resumed.get(cid)
                self.assertEqual(record["task_steps"][0]["execution_receipt_id"],
                                 result["receipt"]["execution_id"])
                self.assertEqual((resumed.review_result(record) or {}).get("status"), status)
                ctx = build_strategy_context(fixtures.CALC, conversation=record)
                ranked, = resumed.outcome_store.rank_capabilities([fixtures.CALC], strategy_context=ctx)
                if status:
                    self.assert_suitability_only(ranked)
                else:
                    self.assertEqual(ranked, original)
                self.assertEqual(self.fx.rank(), original)
                self.assertEqual(ledger.read_bytes(), before)

    def test_clearing_requirements_does_not_promote_an_unassessed_receipt(self):
        for _ in range(9):
            self.fx.calculate()
        request, _ = self.fx.calculate(**fixtures.LIMIT)
        cid = request["conversation_id"]
        store = self.store()
        before = store.outcome_store.path.read_bytes()
        store.commit_requirements(cid, expected_revision=store.get(cid)["checkpoint_revision"],
                                  expected_requirements=fixtures.LIMIT, constraints=[], completion_condition="")
        ordinary = self.fx.rank()
        self.assertEqual(ordinary["stats"]["unassessed_count"], 1)
        self.assertEqual(ordinary["stats"]["sample_size"], 9)
        self.assertEqual(ordinary["history_bonus"], 0)
        self.assertEqual(self.store().outcome_store.path.read_bytes(), before)

    def test_review_blocks_success_and_latency_bias_between_equal_candidates(self):
        from project_guardian.composition_outcome_feedback import build_strategy_context, contexts_comparable

        draft, alternative = "estimate.draft", "compose.synthesize"
        store = self.store().outcome_store
        base = build_strategy_context(draft)
        for i in range(10):
            store.ingest_receipt(
                {"execution_id": f"exec_{i:016x}", "capability": draft, "verified": True},
                evaluation={"met": True}, conversation_id=f"conv_{i:016x}", duration_ms=1)
        candidates = [draft, alternative, fixtures.CALC]
        ordinary = store.rank_capabilities(candidates, strategy_context=base)
        self.assertEqual(ordinary[0]["capability"], draft)
        self.assertEqual(ordinary[0]["history_bonus"], 120)
        incomplete, = store.rank_capabilities([draft], strategy_context={"task_class": base["task_class"]})
        self.assertEqual(incomplete["reliability"], "unknown")
        self.assertEqual(incomplete["history_bonus"], 0)
        flagged, = store.rank_capabilities([draft], strategy_context={"requires_review": True})
        self.assert_suitability_only(flagged)
        for fields in ({"requires_review": True}, {"constraints": ["Private criterion"]},
                       {"completion_condition": "Private criterion", "completion_condition_met": True}):
            with self.subTest(fields=fields):
                ctx = {**base, **fields}
                self.assertFalse(contexts_comparable(base, ctx))
                self.assertFalse(contexts_comparable(ctx, base))
                stats = store.stats_for(draft, comparison_key=base["comparison_key"], strategy_context=ctx)
                self.assertEqual(stats["sample_size"], 0)
                self.assertEqual(stats["reliability"], "unknown")
                ranked = store.rank_capabilities(candidates, strategy_context=ctx)
                self.assertEqual([row["capability"] for row in ranked], [alternative, draft])
                self.assertNotIn("Private criterion", json.dumps(ranked))
                for row in ranked:
                    self.assert_suitability_only(row)
                replay = store.rank_capabilities(candidates, strategy_context=ranked[0]["strategy_context"])
                self.assertEqual(replay, ranked)
        self.assertEqual(store.rank_capabilities(candidates, strategy_context=base), ordinary)


if __name__ == "__main__":
    unittest.main()
