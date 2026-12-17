"""Regression coverage for dependency-safe plan and replan recommendations."""
from __future__ import annotations

import unittest

from project_guardian.capability_composition import (
    CompositionError,
    OUTCOME_TOOL_OK_INSUFFICIENT,
    list_composable_capabilities,
    validate_proposed_plan,
    validate_replan_proposal,
)


class PreferBlockedOutcomeStore:
    """Adversarial history that favors a downstream aggregate step."""

    def rank_capabilities(
        self,
        candidates,
        *,
        available_capabilities,
        task_class=None,
        strategy_context=None,
    ):
        ranked = []
        for candidate in candidates:
            cap = candidate["capability"]
            ranked.append(
                {
                    **candidate,
                    "reliability": "measured",
                    "evidence_sufficient": True,
                    "recommendation_basis": "measured_history",
                    "rationale": "synthetic measured history",
                    "authorization_granted": False,
                    "_priority": 0 if cap == "compose.aggregate_usd" else 1,
                }
            )
        ranked.sort(key=lambda item: item.pop("_priority"))
        return ranked


def invoice_plan():
    return {
        "objective": "Total invoice amounts",
        "steps": [
            {
                "capability": "local.documents.search",
                "expected_outcome": "find invoices",
                "depends_on": [],
            },
            {
                "capability": "compose.extract_fields",
                "expected_outcome": "extract invoice amounts",
                "depends_on": [0],
            },
            {
                "capability": "compose.aggregate_usd",
                "expected_outcome": "sum invoice amounts",
                "depends_on": [1],
            },
        ],
    }


class PlanDependencyReadinessTests(unittest.TestCase):
    def test_plan_selects_only_ready_root_without_history(self):
        validated = validate_proposed_plan(
            invoice_plan(), list_composable_capabilities()
        )
        self.assertEqual(
            validated["selected_next_capability"], "local.documents.search"
        )
        self.assertEqual(
            [item["capability"] for item in validated["ranked_alternatives"]],
            ["local.documents.search"],
        )
        self.assertEqual(
            [step["depends_on"] for step in validated["steps"]],
            [[], [0], [1]],
        )
        self.assertEqual(
            [step["capability"] for step in validated["steps"]],
            [
                "local.documents.search",
                "compose.extract_fields",
                "compose.aggregate_usd",
            ],
        )
        self.assertFalse(validated["authorization_granted"])

    def test_plan_filters_blocked_steps_before_history_ranking(self):
        validated = validate_proposed_plan(
            invoice_plan(),
            list_composable_capabilities(),
            outcome_store=PreferBlockedOutcomeStore(),
        )
        self.assertEqual(
            validated["selected_next_capability"], "local.documents.search"
        )
        self.assertEqual(len(validated["ranked_alternatives"]), 1)

    def test_independent_ready_alternatives_still_rank_normally(self):
        plan = invoice_plan()
        plan["steps"].insert(
            1,
            {
                "capability": "compose.extract_records",
                "expected_outcome": "extract independent rows",
                "depends_on": [],
            },
        )
        plan["steps"][2]["depends_on"] = [0]
        plan["steps"][3]["depends_on"] = [2]
        validated = validate_proposed_plan(
            plan, list_composable_capabilities()
        )
        self.assertEqual(
            validated["selected_next_capability"], "compose.extract_records"
        )
        self.assertEqual(
            {item["capability"] for item in validated["ranked_alternatives"]},
            {"local.documents.search", "compose.extract_records"},
        )

    def test_replan_filters_blocked_steps_before_history_ranking(self):
        validated = validate_replan_proposal(
            {**invoice_plan(), "revision_reason": "try a dependency-safe route"},
            original_objective="Total invoice amounts",
            available_capabilities=list_composable_capabilities(),
            evaluation={
                "met": False,
                "category": OUTCOME_TOOL_OK_INSUFFICIENT,
                "replanning_recommended": True,
                "reason": "prior route lacked evidence",
            },
            outcome_store=PreferBlockedOutcomeStore(),
        )
        self.assertEqual(
            validated["selected_next_capability"], "local.documents.search"
        )
        self.assertEqual(len(validated["ranked_alternatives"]), 1)
        self.assertFalse(validated["authorization_inherited"])
        self.assertFalse(validated["authorization_granted"])

    def test_rejects_malformed_dependency_containers_and_edges(self):
        invalid_values = (
            None,
            "0",
            {"step": 0},
            [True],
            [0.0],
            ["0"],
            [-1],
            [1],
            [2],
            list(range(9)),
        )
        for value in invalid_values:
            with self.subTest(depends_on=value):
                plan = invoice_plan()
                plan["steps"][1]["depends_on"] = value
                with self.assertRaisesRegex(CompositionError, "depends_on"):
                    validate_proposed_plan(plan, list_composable_capabilities())


if __name__ == "__main__":
    unittest.main()
