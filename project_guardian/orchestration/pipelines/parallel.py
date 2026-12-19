# project_guardian/orchestration/pipelines/parallel.py
from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, List

from ..judge.deterministic import DeterministicJudge, pick_best_node, strip_json_fence
from ..judge.model_judge import ModelJudge
from ...cloud_api_state import openai_routing_disabled_by_policy
from ..router.rules import parse_model_ref
from ..types import NodeResult, PipelineResult, RouteDecision, TaskRequest
from .nodes import run_llm_node
from ...prompts.prompt_builder import build_prompt

logger = logging.getLogger(__name__)


def _explicit_target(ref: object) -> bool:
    """The parser's implicit local defaults are unsuitable for missing router decisions."""
    if type(ref) is not str or ref.strip() != ref:
        return False
    provider, _, model = ref.partition(":")
    return provider.lower() in {"ollama", "openai"} and bool(model.strip())


class ParallelCompareAndJudgePipeline:
    pipeline_id = "parallel_compare_and_judge"

    def __init__(
        self,
        get_adapter: Callable[[str], Any],
        telemetry_log: Callable[[Any], Awaitable[None]],
    ) -> None:
        self._get_adapter = get_adapter
        self._telemetry_log = telemetry_log
        self._det = DeterministicJudge()

    async def run(self, request: TaskRequest, route: RouteDecision, guardian: Any = None) -> PipelineResult:
        def blocked(reason: str) -> PipelineResult:
            return PipelineResult(task_id=request.task_id, pipeline_id=self.pipeline_id,
                                  success=False, final_output=None, route_reason=route.reason,
                                  error=reason)

        # Both the rules and telemetry routers may intentionally repeat the
        # same local target. Repetition is never permission to add a provider.
        fan = route.fanout_models
        if type(fan) not in (list, tuple) or len(fan) != 2 or not all(map(_explicit_target, fan)):
            return blocked("invalid_parallel_route")
        a_ref, b_ref = fan
        judge_ref = route.judge_model
        providers = (parse_model_ref(a_ref)[0], parse_model_ref(b_ref)[0])
        if "openai" in providers and openai_routing_disabled_by_policy():
            return blocked("parallel_provider_disabled")
        adapt_a = self._get_adapter(a_ref)
        adapt_b = self._get_adapter(b_ref)
        if (adapt_a.provider_name, adapt_b.provider_name) != providers:
            return blocked("parallel_provider_mismatch")
        actual = {(ad.provider_name, ad.model_name) for ad in (adapt_a, adapt_b)}
        reason = route.reason
        if len(actual) == 1:
            reason = f"{reason}; same_model".lstrip("; ")
        nodes: List[NodeResult] = []

        sys_a = build_prompt(
            "planner",
            "orchestrator",
            task_text="Branch A: answer the user task.",
            extra_rules=["Independent phrasing from branch B."],
        )
        sys_b = build_prompt(
            "planner",
            "orchestrator",
            task_text="Branch B: answer the user task.",
            extra_rules=["Independent phrasing from branch A."],
        )
        prompt = request.prompt[:24_000]

        # Adapter resolution is a callback; policy may change before sending.
        if providers[0] == "openai" and openai_routing_disabled_by_policy():
            return blocked("parallel_provider_disabled")
        nr_a = await run_llm_node(
            node_id="fanout_a",
            adapter=adapt_a,
            task_id=request.task_id,
            task_type=request.task_type,
            pipeline_id=self.pipeline_id,
            prompt=prompt,
            system=sys_a,
            telemetry_log=self._telemetry_log,
            temperature=0.35,
        )
        if adapt_b.provider_name != providers[1]:
            return blocked("parallel_provider_mismatch")
        if providers[1] == "openai" and openai_routing_disabled_by_policy():
            return blocked("parallel_provider_disabled")
        nr_b = await run_llm_node(
            node_id="fanout_b",
            adapter=adapt_b,
            task_id=request.task_id,
            task_type=request.task_type,
            pipeline_id=self.pipeline_id,
            prompt=prompt,
            system=sys_b,
            telemetry_log=self._telemetry_log,
            temperature=0.35,
        )
        nodes.extend([nr_a, nr_b])

        det = await self._det.compare([nr_a, nr_b], request)
        nodes.append(det)

        winner = pick_best_node([nr_a, nr_b])
        chosen = winner.output
        # A route names a judge but cannot grant export of local answers.
        # Check before resolving a judge, and never ask a branch to judge itself.
        if det.review_verdict == "inconclusive" and _explicit_target(judge_ref):
            try:
                jp, jm = parse_model_ref(judge_ref)
                allowed = jp == "ollama" or ("ollama" not in providers and not openai_routing_disabled_by_policy())
                if allowed and (jp, jm) not in actual:
                    j_adapt = self._get_adapter(judge_ref)
                    if (j_adapt.provider_name == jp and (jp, j_adapt.model_name) not in actual
                            and (jp != "openai" or not openai_routing_disabled_by_policy())):
                        mj = ModelJudge(j_adapt)
                        mres = await mj.compare([nr_a, nr_b], request)
                        nodes.append(mres)
                        chosen = mres.output
            except Exception as e:
                logger.debug("parallel model judge skipped: %s", e)

        ft = strip_json_fence(str(chosen or ""))
        parsed: Any = ft
        try:
            if ft.strip().startswith("{"):
                parsed = json.loads(ft)
        except Exception:
            parsed = ft

        ok = bool(str(ft).strip())
        return PipelineResult(
            task_id=request.task_id,
            pipeline_id=self.pipeline_id,
            success=ok,
            final_output=parsed,
            node_results=nodes,
            route_reason=reason,
            error=None if ok else "parallel_judge_failed",
        )
