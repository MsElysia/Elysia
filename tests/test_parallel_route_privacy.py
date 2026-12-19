"""Synthetic router-to-comparison regressions. No real adapters or providers."""
from __future__ import annotations

import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from project_guardian.orchestration.pipelines import parallel
from project_guardian.orchestration.pipelines.parallel import ParallelCompareAndJudgePipeline
from project_guardian.orchestration.router import rules
from project_guardian.orchestration.types import RouteDecision, TaskRequest


LOCAL = "ollama:fixture:1"
REMOTE = "openai:fixture"


class ParallelRoutePrivacy(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "ELYSIA_OLLAMA_MODEL": "fixture:1",
            "ELYSIA_DISABLE_OPENAI_ROUTING": "1",
        }))
        self.request = TaskRequest(task_id="synthetic", task_type="critique", prompt="local test marker")
        self.resolved = []
        self.calls = []
        self.pipe = ParallelCompareAndJudgePipeline(self.resolve, AsyncMock())

    def resolve(self, ref):
        self.resolved.append(ref)
        provider, name = rules.parse_model_ref(ref)
        adapter = Mock(provider_name=provider, model_name=name)
        adapter.estimate_cost.return_value = 0.0

        async def generate(prompt, **kwargs):
            self.calls.append((ref, prompt))
            return "short synthetic answer"  # Inconclusive, so judge routing is exercised.

        adapter.generate = generate
        return adapter

    def decision(self, refs, judge=None):
        return RouteDecision(self.pipe.pipeline_id, fanout_models=refs, judge_model=judge)

    async def test_real_router_local_fallback_never_adds_cloud(self):
        router = rules.RulesRouter({"routes": {"critique": {
            "fanout_models": [LOCAL, REMOTE], "judge_model": REMOTE,
        }}})
        route = await router.resolve(self.request)
        self.assertEqual(route.fanout_models, [LOCAL, LOCAL])
        self.assertIsNone(route.judge_model)
        result = await self.pipe.run(self.request, route)
        self.assertTrue(result.success)
        self.assertEqual(self.resolved, [LOCAL, LOCAL])
        self.assertEqual(self.calls, [(LOCAL, self.request.prompt)] * 2)
        self.assertIn("same_model", result.route_reason)

    async def test_no_defaults_for_missing_or_malformed_slots(self):
        for slots in ([], [LOCAL], [LOCAL, ""], [LOCAL, None], [LOCAL, "openai:"],
                      [LOCAL, "unknown:fixture"], [LOCAL, LOCAL, REMOTE], "xy"):
            with self.subTest(slots=slots):
                route = self.decision(slots, REMOTE)
                route.executor_model = REMOTE
                result = await self.pipe.run(self.request, route)
                self.assertFalse(result.success)
                self.assertFalse(result.node_results)
                self.assertNotIn(self.request.prompt, result.error)
                self.assertFalse(self.resolved)

    async def test_telemetry_escalation_stays_local(self):
        self.request.task_type = "reasoning"
        store = Mock()
        store.aggregate_route_metrics = AsyncMock(return_value={"llm_total": 9, "llm_ok": 1})
        router = rules.RulesRouter({"defaults": {"planner_model": LOCAL}}, telemetry_store=store)
        route = await router.resolve(self.request)
        self.assertEqual(route.pipeline_id, self.pipe.pipeline_id)
        self.assertEqual(route.fanout_models, [LOCAL, LOCAL])
        result = await self.pipe.run(self.request, route)
        self.assertTrue(result.success)
        self.assertEqual(self.resolved, [LOCAL, LOCAL])

    async def test_stale_remote_selection_respects_disabled_policy(self):
        result = await self.pipe.run(self.request, self.decision([LOCAL, REMOTE]))
        self.assertFalse(result.success)
        self.assertEqual(self.resolved, [])

    async def test_available_provider_is_not_consent_to_complete_a_missing_pair(self):
        with patch.object(rules, "_openai_available", return_value=True):
            for configured in ([], [LOCAL]):
                router = rules.RulesRouter({"defaults": {"planner_model": LOCAL},
                                            "routes": {"critique": {"fanout_models": configured}}})
                route = await router.resolve(self.request)
                self.assertEqual(route.fanout_models, [LOCAL, LOCAL])

    async def test_telemetry_cannot_invent_cloud_workers_or_judges(self):
        from project_guardian.orchestration.router import policy
        self.request.task_type = "reasoning"
        store = Mock()
        store.aggregate_route_metrics = AsyncMock(return_value={"llm_total": 9, "llm_ok": 1})
        router = rules.RulesRouter({"defaults": {"planner_model": LOCAL}}, telemetry_store=store)
        with patch.object(rules, "_openai_available", return_value=True), patch.object(
                policy, "_openai_available", return_value=True):
            route = await router.resolve(self.request)
        self.assertEqual(route.fanout_models, [LOCAL, LOCAL])
        self.assertIsNone(route.judge_model)

    async def test_disabling_provider_during_first_branch_blocks_second_send(self):
        with patch.object(parallel, "openai_routing_disabled_by_policy", create=True,
                          side_effect=[False, True]):
            result = await self.pipe.run(self.request, self.decision([LOCAL, REMOTE]))
        self.assertFalse(result.success)
        self.assertEqual(self.calls, [(LOCAL, self.request.prompt)])

    async def test_remote_judge_cannot_receive_local_outputs(self):
        with patch.object(parallel, "openai_routing_disabled_by_policy", create=True,
                          return_value=False):
            for second in ("ollama:second", REMOTE):
                with self.subTest(second=second):
                    self.resolved.clear()
                    route = self.decision([LOCAL, second], "openai:judge")
                    result = await self.pipe.run(self.request, route)
                    self.assertTrue(result.success)
                    self.assertEqual(self.resolved, [LOCAL, second])
                    self.assertNotIn("model_judge", [n.node_id for n in result.node_results])

    async def test_self_judge_and_unnamed_judge_are_skipped(self):
        for judge in (LOCAL, "openai:", "unknown:fixture"):
            with self.subTest(judge=judge):
                self.resolved.clear()
                route = self.decision([LOCAL, "ollama:second"], judge)
                result = await self.pipe.run(self.request, route)
                self.assertTrue(result.success)
                self.assertEqual(self.resolved, [LOCAL, "ollama:second"])

    async def test_injected_adapter_cannot_change_provider(self):
        def wrong_provider(ref):
            return self.resolve(REMOTE)

        pipe = ParallelCompareAndJudgePipeline(wrong_provider, AsyncMock())
        result = await pipe.run(self.request, self.decision([LOCAL, LOCAL]))
        self.assertFalse(result.success)
        self.assertFalse(self.calls)

    async def test_route_cannot_gain_a_judge_during_generation(self):
        route = self.decision([LOCAL, "ollama:second"])
        async def mutate(event):
            route.judge_model = "ollama:late"

        pipe = ParallelCompareAndJudgePipeline(self.resolve, mutate)
        result = await pipe.run(self.request, route)
        self.assertTrue(result.success)
        self.assertEqual(self.resolved, [LOCAL, "ollama:second"])

    async def test_explicit_distinct_local_judge_remains_available(self):
        route = self.decision([LOCAL, "ollama:second"], "ollama:judge")
        result = await self.pipe.run(self.request, route)
        self.assertEqual(self.resolved, [LOCAL, "ollama:second", "ollama:judge"])
        self.assertEqual(result.node_results[-1].node_id, "model_judge")

    async def test_policy_revoked_during_adapter_resolution_blocks_first_send(self):
        def resolve(ref):
            adapter = self.resolve(ref)
            if ref == REMOTE:
                os.environ["ELYSIA_DISABLE_OPENAI_ROUTING"] = "1"
            return adapter

        with patch.dict(os.environ, {"ELYSIA_DISABLE_OPENAI_ROUTING": "0"}):
            pipe = ParallelCompareAndJudgePipeline(resolve, AsyncMock())
            result = await pipe.run(self.request, self.decision([REMOTE, LOCAL]))
        self.assertFalse(result.success)
        self.assertFalse(self.calls)

    async def test_policy_revoked_during_judge_resolution_skips_judge(self):
        judge = "openai:judge"
        def resolve(ref):
            adapter = self.resolve(ref)
            if ref == judge:
                os.environ["ELYSIA_DISABLE_OPENAI_ROUTING"] = "1"
            return adapter

        with patch.dict(os.environ, {"ELYSIA_DISABLE_OPENAI_ROUTING": "0"}):
            pipe = ParallelCompareAndJudgePipeline(resolve, AsyncMock())
            result = await pipe.run(self.request, self.decision([REMOTE, "openai:second"], judge))
        self.assertTrue(result.success)
        self.assertEqual([ref for ref, _ in self.calls], [REMOTE, "openai:second"])
        self.assertNotIn("model_judge", [n.node_id for n in result.node_results])
