"""Durable composition outcome feedback and evidence-based ranking."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(_ROOT / "project_guardian")]
    package.__package__ = "project_guardian"
    sys.modules["project_guardian"] = package

from project_guardian.capability_composition import (
    list_composable_capabilities,
    rank_replan_candidates,
    validate_proposed_plan,
    validate_replan_proposal,
)
from project_guardian.composition_outcome_feedback import (
    DEFAULT_MIN_ATTEMPTS,
    DEFAULT_MIN_TASK_INSTANCES,
    OutcomeFeedbackError,
    OutcomeFeedbackStore,
    build_strategy_context,
    normalize_failure_class,
    resolve_outcome_feedback_root,
)
from project_guardian.conversation_continuity import (
    ContinuityError,
    ConversationStore,
    resolve_conversation_root,
)
from project_guardian.local_documents_search import folder_fingerprint


def _receipt(n: int, capability: str, *, verified: bool = True) -> dict:
    return {
        "execution_id": f"exec_{n:016x}",
        "capability": capability,
        "verified": verified,
        "outcome": {
            "capability": capability,
            "task_class": "structured_table_extraction",
            "success": verified,
            "created_utc": "2026-10-31T00:00:00Z",
        },
    }


@pytest.fixture()
def store(tmp_path: Path) -> OutcomeFeedbackStore:
    return OutcomeFeedbackStore(
        resolve_outcome_feedback_root(tmp_path),
        min_attempts=10,
        min_task_instances=3,
    )


def test_cold_start_reliability_unknown(store: OutcomeFeedbackStore):
    ranked = store.rank_capabilities(
        list_composable_capabilities(),
        available_capabilities=list_composable_capabilities(),
        task_class="structured_table_extraction",
    )
    assert ranked
    assert all(r["reliability"] == "unknown" for r in ranked)
    assert all(r["recommendation_basis"] == "current_suitability" for r in ranked)
    assert ranked[0]["authorization_granted"] is False
    # Deterministic extract_records preferred over synthesize by suitability.
    caps = [r["capability"] for r in ranked]
    assert caps.index("compose.extract_records") < caps.index("compose.synthesize")


def test_verified_learning_threshold(store: OutcomeFeedbackStore):
    table_ctx = {
        "task_class": "structured_table_extraction",
        "required_output_type": "structured_records",
        "input_structure": "markdown_table",
        "verification_mode": "source_span",
    }
    # Below threshold: still unknown.
    for i in range(5):
        store.ingest_receipt(
            _receipt(i + 1, "compose.extract_records"),
            conversation_id=f"conv_{i:016x}",
            strategy_context=table_ctx,
            evaluation={"met": True},
        )
    stats = store.stats_for(
        "compose.extract_records",
        strategy_context=build_strategy_context(
            "compose.extract_records", explicit=table_ctx
        ),
    )
    assert stats["sample_size"] == 5
    assert stats["evidence_sufficient"] is False
    assert stats["reliability"] == "unknown"

    # Reach threshold: 10 successes across 10 instances (correlation cap = 2/instance).
    for i in range(5, 15):
        store.ingest_receipt(
            _receipt(i + 1, "compose.extract_records"),
            conversation_id=f"conv_{i:016x}",
            strategy_context=table_ctx,
            evaluation={"met": True},
        )
    stats = store.stats_for(
        "compose.extract_records",
        strategy_context=build_strategy_context(
            "compose.extract_records", explicit=table_ctx
        ),
    )
    assert stats["sample_size"] >= DEFAULT_MIN_ATTEMPTS
    assert stats["task_instance_count"] >= DEFAULT_MIN_TASK_INSTANCES
    assert stats["evidence_sufficient"] is True
    assert stats["reliability"] == "measured"

    ranked = store.rank_capabilities(
        [
            {"capability": "compose.synthesize", "expected_outcome": "draft"},
            {"capability": "compose.extract_records", "expected_outcome": "rows"},
        ],
        available_capabilities=list_composable_capabilities(),
        strategy_context=table_ctx,
    )
    assert ranked[0]["capability"] == "compose.extract_records"
    assert ranked[0]["recommendation_basis"] == "measured_history"
    assert "measured" in ranked[0]["rationale"]


def test_duplicate_receipt_idempotent(store: OutcomeFeedbackStore):
    r = _receipt(1, "compose.aggregate_usd")
    a = store.ingest_receipt(r, conversation_id="conv_aaaaaaaaaaaaaaaa", task_class="deterministic_calculation")
    b = store.ingest_receipt(r, conversation_id="conv_aaaaaaaaaaaaaaaa", task_class="deterministic_calculation")
    assert a["ingested"] is True
    assert b["idempotent"] is True
    assert (
        store.stats_for(
            "compose.aggregate_usd", task_class="deterministic_calculation"
        )["sample_size"]
        == 1
    )


def test_failure_classification():
    assert normalize_failure_class("evidence_criteria_unmet") == "insufficient_evidence"
    assert normalize_failure_class("unauthorized") == "unauthorized_request"
    assert normalize_failure_class("invalid_arguments") == "invalid_input"
    assert normalize_failure_class("tool_exception") == "unsuccessful_execution"
    assert normalize_failure_class("unavailable_capability") == "unavailable_dependency"


def test_unauthorized_failure_excluded_from_reliability(store: OutcomeFeedbackStore):
    for i in range(12):
        store.ingest_receipt(
            {
                **_receipt(i + 1, "local.documents.search", verified=False),
                "outcome": {
                    "capability": "local.documents.search",
                    "task_class": "authorized_document_retrieval",
                    "success": False,
                    "failure_category": "unauthorized",
                },
            },
            conversation_id=f"conv_{(i % 4):016x}",
            task_class="authorized_document_retrieval",
            step={
                "capability": "local.documents.search",
                "last_failure_category": "unauthorized",
            },
        )
    stats = store.stats_for(
        "local.documents.search", task_class="authorized_document_retrieval"
    )
    # Auth failures do not count toward reliability samples.
    assert stats["sample_size"] == 0
    assert stats["reliability"] == "unknown"


def test_hostile_fabricated_success_rejected(store: OutcomeFeedbackStore):
    with pytest.raises(OutcomeFeedbackError, match="verified=True"):
        store.ingest_receipt(
            {
                "execution_id": "exec_abcdef0123456789",
                "capability": "compose.synthesize",
                "verified": False,
                "outcome": {"success": True, "task_class": "grounded_synthesis"},
            }
        )
    with pytest.raises(OutcomeFeedbackError, match="model-generated"):
        store.ingest_receipt(
            {
                "execution_id": "exec_abcdef0123456789",
                "capability": "compose.synthesize",
                "verified": True,
                "outcome": {
                    "success": True,
                    "provenance": "model_claim",
                    "task_class": "grounded_synthesis",
                },
            }
        )
    with pytest.raises(OutcomeFeedbackError, match="execution_id"):
        store.ingest_receipt(
            {
                "execution_id": "made_up",
                "capability": "compose.synthesize",
                "verified": True,
                "outcome": {"success": True},
            }
        )


def test_corrupt_store_recovers(tmp_path: Path):
    root = resolve_outcome_feedback_root(tmp_path)
    store = OutcomeFeedbackStore(root, min_attempts=10, min_task_instances=3)
    store.ingest_receipt(
        _receipt(1, "compose.extract_fields"),
        conversation_id="conv_bbbbbbbbbbbbbbbb",
        task_class="structured_field_extraction",
    )
    # Corrupt primary file.
    store.path.write_text("{not-json", encoding="utf-8")
    store2 = OutcomeFeedbackStore(root, min_attempts=10, min_task_instances=3)
    exported = store2.export_store()
    # Either recovered from .bak or reinitialized without crashing.
    assert exported["schema"].startswith("elysia.composition-outcome-feedback")
    assert exported["authorization_granted"] is False


def test_rank_replan_uses_outcome_store(store: OutcomeFeedbackStore):
    table_ctx = {
        "task_class": "structured_table_extraction",
        "required_output_type": "structured_records",
        "input_structure": "markdown_table",
        "verification_mode": "source_span",
    }
    for i in range(10):
        store.ingest_receipt(
            _receipt(i + 1, "compose.extract_records"),
            conversation_id=f"conv_{i:016x}",
            strategy_context=table_ctx,
            evaluation={"met": True},
        )
    ranked = rank_replan_candidates(
        [
            {"capability": "compose.synthesize", "expected_outcome": "x"},
            {"capability": "compose.extract_records", "expected_outcome": "y"},
        ],
        available_capabilities=list_composable_capabilities(),
        outcome_store=store,
        strategy_context=table_ctx,
    )
    assert ranked[0]["capability"] == "compose.extract_records"
    assert ranked[0]["evidence_sufficient"] is True


def test_validate_plan_exposes_selection(store: OutcomeFeedbackStore):
    docs_ctx = {
        "task_class": "authorized_document_retrieval",
        "required_output_type": "document_excerpts",
        "input_structure": "free_text",
        "verification_mode": "evidence_criteria",
    }
    for i in range(10):
        store.ingest_receipt(
            _receipt(i + 1, "local.documents.search"),
            conversation_id=f"conv_{i:016x}",
            strategy_context=docs_ctx,
            evaluation={"met": True},
        )
    validated = validate_proposed_plan(
        {
            "objective": "Find orchard notes",
            "steps": [
                {
                    "capability": "compose.synthesize",
                    "expected_outcome": "guess",
                },
                {
                    "capability": "local.documents.search",
                    "expected_outcome": "retrieve notes",
                },
            ],
        },
        list_composable_capabilities(),
        outcome_store=store,
        strategy_context=docs_ctx,
    )
    assert validated["executable"] is False
    assert validated["authorization_granted"] is False
    assert validated["selected_next_capability"] == "local.documents.search"
    assert validated["recommendation_basis"] == "measured_history"


def test_execution_ingests_and_survives_restart(tmp_path: Path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "note.md").write_text("Variety: Cedar Belle\n", encoding="utf-8")
    conv_root = resolve_conversation_root(tmp_path)
    cs = ConversationStore(conv_root)
    assert cs.outcome_store is not None
    conv = cs.create(objective="Find variety")
    cid = conv["conversation_id"]
    saved = cs.commit_operator_task_state(
        cid,
        expected_revision=0,
        outstanding_steps=["search variety"],
        next_safe_action="search variety",
    )
    step_id = saved["conversation"]["task_steps"][0]["step_id"]
    rev = int(saved["conversation"]["checkpoint_revision"])
    fp = folder_fingerprint(str(docs))
    bound = cs.bind_operator_step(
        cid,
        step_id=step_id,
        expected_revision=rev,
        capability="local.documents.search",
        arguments={
            "query": "Cedar Belle",
            "min_matches": 1,
            "required_substring": "Cedar Belle",
            "expected_relative_path": "note.md",
            "folder_label": docs.name,
            "folder_fingerprint": fp,
        },
    )
    rev = int(bound["conversation"]["checkpoint_revision"])
    ok = cs.execute_verified_bound_step(
        cid,
        step_id=step_id,
        expected_revision=rev,
        authorize_documents_search=True,
        authorize_record_completion=True,
        documents_folder=str(docs),
    )
    assert ok["verified"] is True
    stats = cs.outcome_store.stats_for("local.documents.search")
    assert stats["verified_success_count"] >= 1

    # Restart: new store instance reads same durable file.
    cs2 = ConversationStore(conv_root)
    stats2 = cs2.outcome_store.stats_for("local.documents.search")
    assert stats2["verified_success_count"] == stats["verified_success_count"]
    exported = cs2.outcome_store.export_store()
    assert exported["authorization_granted"] is False


def test_missing_search_failure_ingested(tmp_path: Path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "note.md").write_text("hello\n", encoding="utf-8")
    cs = ConversationStore(resolve_conversation_root(tmp_path))
    conv = cs.create(objective="Find missing")
    cid = conv["conversation_id"]
    saved = cs.commit_operator_task_state(
        cid,
        expected_revision=0,
        outstanding_steps=["search"],
        next_safe_action="search",
    )
    step_id = saved["conversation"]["task_steps"][0]["step_id"]
    rev = int(saved["conversation"]["checkpoint_revision"])
    bound = cs.bind_operator_step(
        cid,
        step_id=step_id,
        expected_revision=rev,
        capability="local.documents.search",
        arguments={"query": "zzz-no-match", "min_matches": 1, "folder_label": docs.name},
    )
    rev = int(bound["conversation"]["checkpoint_revision"])
    with pytest.raises(ContinuityError, match="evidence criteria unmet"):
        cs.execute_verified_bound_step(
            cid,
            step_id=step_id,
            expected_revision=rev,
            authorize_documents_search=True,
            authorize_record_completion=True,
            documents_folder=str(docs),
        )
    stats = cs.outcome_store.stats_for("local.documents.search")
    assert stats["failure_count"] >= 1
    classes = stats["failure_class_counts"]
    assert "insufficient_evidence" in classes


# #88: score retained observations, not copies of the same outcome.
_DUP_CAP = "compose.extract_records"
_DUP_CTX = {
    "task_class": "structured_table_extraction",
    "required_output_type": "structured_records",
    "input_structure": "markdown_table",
    "verification_mode": "source_span",
}


def _feedback_snapshot(store):
    return {p.name: p.read_bytes() for p in store.path.parent.iterdir() if p.is_file()}


def _duplicate_store(tmp_path):
    return OutcomeFeedbackStore(resolve_outcome_feedback_root(tmp_path),
        min_attempts=4, min_task_instances=3, max_observations_per_instance=2)


def _seed_feedback(store, number, instance, *, capability=_DUP_CAP, ctx=_DUP_CTX):
    result = store.ingest_receipt(
        _receipt(number, capability),
        conversation_id=f"conv_{instance:016x}" if instance is not None else None,
        strategy_context=ctx, evaluation={"met": True}, duration_ms=100,
    )
    assert result["ingested"] is True and result["authorization_granted"] is False
    return result["entry"]


def _score_feedback(store, *, read_only=False):
    return store.stats_for(_DUP_CAP,
        strategy_context=build_strategy_context(_DUP_CAP, explicit=_DUP_CTX),
        read_only_history=read_only)


def _feedback_recommendations(store, *, ctx=_DUP_CTX, objective="Extract fictional records"):
    available = list_composable_capabilities()
    steps = [{"capability": _DUP_CAP, "expected_outcome": "Extract verified table rows"},
             {"capability": "compose.extract_fields", "expected_outcome": "Extract labels"}]
    proposal = {"objective": objective, "steps": steps}
    ranked = store.rank_capabilities(steps, available_capabilities=available,
        strategy_context=ctx)
    replanned = rank_replan_candidates(steps, available_capabilities=available,
        outcome_store=store, strategy_context=ctx)
    plan = validate_proposed_plan(proposal, available, outcome_store=store,
        strategy_context=ctx)
    replan = validate_replan_proposal(proposal, original_objective=proposal["objective"],
        available_capabilities=available, evaluation={"met": False, "category": "incorrect_result",
        "replanning_recommended": True}, failed_capability="compose.extract_fields",
        outcome_store=store, strategy_context=ctx)
    for validation in (plan, replan):
        assert validation["executable"] is False
        assert validation["authorization_inherited"] is False
        assert validation["authorization_granted"] is False
        assert validation["selected_next_capability"] == _DUP_CAP
        assert validation["objective"] == proposal["objective"]
        assert validation["ranked_alternatives"][0]["authorization_granted"] is False
    assert len(ranked) == len(replanned) == 1
    assert ranked[0]["authorization_granted"] is False
    assert replanned[0] == ranked[0]
    return ranked[0], plan, replan


@pytest.mark.parametrize("damage", [
    "exact-copy", "same-entry-conflict", "same-scoped-receipt-new-entry",
    "missing-entry-id-copy", "malformed-entry-id-copy", "malformed-receipt-id-copy",
    "wrong-context-copy", "wrong-capability-copy", "nonhost-copy",
])
def test_duplicate_retained_feedback_cannot_promote_plan(tmp_path, damage):
    import copy

    store = _duplicate_store(tmp_path)
    original = _seed_feedback(store, 1, 1)
    _seed_feedback(store, 2, 2)
    _seed_feedback(store, 3, 3)
    pristine = _score_feedback(store)
    assert pristine["sample_size"] == 3 and pristine["reliability"] == "unknown"
    cold, cold_plan, cold_replan = _feedback_recommendations(store)
    assert cold["history_bonus"] == 0
    assert cold_plan["recommendation_basis"] == cold_replan["recommendation_basis"] == "current_suitability"

    # The writer is idempotent. Only a disposable fixture emulates duplicated
    # retained rows, as might occur in an imported/restored or damaged file.
    copy_row = copy.deepcopy(original)
    if damage == "same-entry-conflict":
        copy_row.update(task_instance_id="conv_0000000000000004", duration_ms=9000,
                        success=False, verification_status="failed",
                        failure_category="incorrect_result", failure_class="unsuccessful_execution")
    elif damage == "same-scoped-receipt-new-entry":
        copy_row["entry_id"] = "out_" + "f" * 20
        copy_row["duration_ms"] = 9000
    elif damage == "missing-entry-id-copy":
        copy_row.pop("entry_id")
    elif damage == "malformed-entry-id-copy":
        copy_row["entry_id"] = ["not", "an", "identity"]
    elif damage == "malformed-receipt-id-copy":
        copy_row["receipt_id"] = ["not", "an", "identity"]
    elif damage == "wrong-context-copy":
        copy_row["comparison_key"] = "ck_" + "f" * 16
    elif damage == "wrong-capability-copy":
        copy_row["capability"] = "compose.extract_fields"
    elif damage == "nonhost-copy":
        copy_row["provenance"] = "model_claim"
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    raw["entries"].append(copy_row)
    store.path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    before = _feedback_snapshot(store)

    # Read the exact retained bytes again via an ordinary reopened store.
    reopened = _duplicate_store(tmp_path)
    normal = _score_feedback(reopened)
    readonly = _score_feedback(reopened, read_only=True)
    ranked, plan, replan = _feedback_recommendations(reopened)
    print(f"{damage}: normal={normal['sample_size']}/{normal['reliability']} "
          f"readonly={readonly['sample_size']}/{readonly['reliability']} "
          f"history_bonus={ranked['history_bonus']} "
          f"plan={plan['recommendation_basis']} replan={replan['recommendation_basis']}")
    assert _feedback_snapshot(reopened) == before
    # All ambiguous copies are excluded; never choose one contradictory row.
    # The independent good receipts still contribute their actual observations.
    assert normal["raw_entry_count"] == (3 if damage in {
        "wrong-context-copy", "wrong-capability-copy", "nonhost-copy"} else 4)
    if damage == "wrong-context-copy":
        assert reopened.stats_for(_DUP_CAP, comparison_key=copy_row["comparison_key"])["sample_size"] == 0
    elif damage == "wrong-capability-copy":
        assert reopened.stats_for(copy_row["capability"])["sample_size"] == 0
    assert normal["sample_size"] == readonly["sample_size"] == 2
    assert normal["verified_success_count"] == 2 and normal["failure_count"] == 0
    assert normal["mean_duration_ms"] == 100 and normal["task_instance_count"] == 2
    assert normal["reliability"] == readonly["reliability"] == "unknown"
    assert normal["observed_success_rate_numerator"] is None
    assert normal["observed_success_rate_denominator"] is None
    assert normal["authorization_granted"] is readonly["authorization_granted"] is False
    assert ranked["history_bonus"] == 0 and ranked["usefulness_score"] == cold["usefulness_score"]
    assert ranked["recommendation_basis"] == plan["recommendation_basis"] == replan["recommendation_basis"] == "current_suitability"


def test_distinct_writer_feedback_measures_without_overcounting_correlated_retries(tmp_path):
    store = _duplicate_store(tmp_path)
    first = _seed_feedback(store, 1, 1)
    before = _feedback_snapshot(store)
    retry = store.ingest_receipt(_receipt(1, _DUP_CAP), conversation_id="conv_0000000000000001",
        strategy_context=_DUP_CTX, evaluation={"met": True}, duration_ms=100)
    assert retry["ingested"] is False and retry["idempotent"] is True and retry["entry"] == first
    assert _feedback_snapshot(store) == before
    entries = [first] + [_seed_feedback(store, n, instance)
        for n, instance in ((2, 1), (3, 1), (4, 2), (5, 3))]
    assert len({e["entry_id"] for e in entries}) == len({e["receipt_id"] for e in entries}) == 5
    before = _feedback_snapshot(store)
    reopened = _duplicate_store(tmp_path)
    normal, readonly = _score_feedback(reopened), _score_feedback(reopened, read_only=True)
    for stats in (normal, readonly):
        assert stats["raw_entry_count"] == 5
        assert stats["sample_size"] == 4  # 3 distinct receipts from one instance capped at 2
        assert stats["task_instance_count"] == 3
        assert stats["observed_success_rate_numerator"] == stats["observed_success_rate_denominator"] == 4
        assert stats["reliability"] == "measured" and stats["authorization_granted"] is False
    ranked, plan, replan = _feedback_recommendations(reopened)
    assert ranked["history_bonus"] > 0
    assert ranked["recommendation_basis"] == plan["recommendation_basis"] == replan["recommendation_basis"] == "measured_history"
    assert _feedback_snapshot(reopened) == before


def test_ordinary_writer_scopes_and_legacy_diagnostics_are_preserved(tmp_path):
    store = _duplicate_store(tmp_path)
    first = _seed_feedback(store, 42, 1)
    alternate_ctx = dict(_DUP_CTX, input_structure="csv_table")
    alternate = _seed_feedback(store, 42, 1, ctx=alternate_ctx)
    field_ctx = dict(_DUP_CTX, required_output_type="structured_fields")
    fields = _seed_feedback(store, 42, 1, capability="compose.extract_fields", ctx=field_ctx)
    # Current writer permits distinct capability/context entries for one
    # receipt and assigns different deterministic entry IDs. Do not impose
    # synthesis/read-only global receipt uniqueness on ordinary scoring.
    assert first["receipt_id"] == alternate["receipt_id"] == fields["receipt_id"]
    assert len({first["entry_id"], alternate["entry_id"], fields["entry_id"]}) == 3
    anonymous = _seed_feedback(store, 43, None, capability="legacy.fixture",
        ctx={"task_class": "legacy_diagnostic"})
    assert anonymous["task_instance_id"] is None
    assert anonymous["strategy_context"]["context_complete"] is False
    before = _feedback_snapshot(store)
    reopened = _duplicate_store(tmp_path)
    assert _score_feedback(reopened)["sample_size"] == 1
    assert reopened.stats_for(_DUP_CAP, strategy_context=build_strategy_context(
        _DUP_CAP, explicit=alternate_ctx))["sample_size"] == 1
    assert reopened.stats_for(_DUP_CAP, task_class=_DUP_CTX["task_class"])["sample_size"] == 2
    assert reopened.stats_for("compose.extract_fields", strategy_context=build_strategy_context(
        "compose.extract_fields", explicit=field_ctx))["sample_size"] == 1
    # The intentionally stricter existing read-only path is unchanged.
    assert _score_feedback(reopened, read_only=True)["sample_size"] == 0
    diagnostic = reopened.stats_for("legacy.fixture", task_class="legacy_diagnostic")
    assert diagnostic["sample_size"] == diagnostic["verified_success_count"] == 1
    assert diagnostic["task_instance_count"] == 0
    assert diagnostic["reliability"] == "unknown" and diagnostic["authorization_granted"] is False
    assert _feedback_snapshot(reopened) == before

    # Damage only the first scope. Legitimate other contexts/capabilities
    # of the same receipt must remain creditable in normal scoring.
    raw = json.loads(reopened.path.read_text(encoding="utf-8"))
    raw["entries"].append(dict(first, entry_id="out_" + "e" * 20))
    reopened.path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    before = _feedback_snapshot(reopened)
    assert _score_feedback(reopened)["sample_size"] == 0
    assert reopened.stats_for(_DUP_CAP, strategy_context=build_strategy_context(
        _DUP_CAP, explicit=alternate_ctx))["sample_size"] == 1
    assert reopened.stats_for("compose.extract_fields", strategy_context=build_strategy_context(
        "compose.extract_fields", explicit=field_ctx))["sample_size"] == 1
    assert reopened.stats_for(_DUP_CAP, task_class=_DUP_CTX["task_class"])["sample_size"] == 1
    assert reopened.stats_for("legacy.fixture", task_class="legacy_diagnostic")["sample_size"] == 1
    assert _feedback_snapshot(reopened) == before


@pytest.mark.parametrize("damage", ["both-missing", "both-nonstring", "scope-incomplete"])
@pytest.mark.parametrize("order", ["appended", "reordered-keys-first"])
def test_repeated_keyless_observation_cannot_promote_plan(tmp_path, damage, order):
    import copy

    store = _duplicate_store(tmp_path)
    ctx = dict(_DUP_CTX, task_class="independent_public_table")
    # Exact writer-seeded receipt/instance numbers from independent TEST.
    receipts = [_seed_feedback(store, number, instance, ctx=ctx)
                for number, instance in ((31, 1), (32, 2), (33, 3))]
    damaged, second, third = copy.deepcopy(receipts)
    if damage == "both-missing":
        damaged.pop("entry_id")
        damaged.pop("receipt_id")
    elif damage == "both-nonstring":
        damaged["entry_id"] = ["unavailable"]
        damaged["receipt_id"] = ["unavailable"]
    else:
        damaged.pop("entry_id")
        damaged.pop("task_class")
    raw = json.loads(store.path.read_text(encoding="utf-8"))

    def replace_entries(entries):
        raw["entries"] = entries
        store.path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

    def snapshot():
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                for p in store.path.parent.iterdir() if p.is_file()}

    def score(expected_samples, raw_entries):
        before = snapshot()
        reopened = _duplicate_store(tmp_path)
        strategy = build_strategy_context(_DUP_CAP, explicit=ctx)
        ordinary = reopened.stats_for(_DUP_CAP, strategy_context=strategy)
        readonly = reopened.stats_for(_DUP_CAP, strategy_context=strategy, read_only_history=True)
        ranked, plan, replan = _feedback_recommendations(
            reopened, ctx=ctx, objective="Extract public table records")
        print(f"{damage}/{order} raw={raw_entries} "
              f"normal={ordinary['sample_size']}/{ordinary['reliability']} "
              f"readonly={readonly['sample_size']}/{readonly['reliability']} "
              f"bonus={ranked['history_bonus']} plan={plan['recommendation_basis']} "
              f"replan={replan['recommendation_basis']}")
        assert snapshot() == before
        assert ordinary["raw_entry_count"] == raw_entries
        assert ordinary["sample_size"] == ordinary["verified_success_count"] == expected_samples
        assert ordinary["failure_count"] == 0 and ordinary["mean_duration_ms"] == 100
        assert ordinary["reliability"] == readonly["reliability"] == "unknown"
        assert ordinary["observed_success_rate_numerator"] is None
        assert ordinary["observed_success_rate_denominator"] is None
        assert readonly["sample_size"] == 2
        assert ordinary["authorization_granted"] is readonly["authorization_granted"] is False
        assert ranked["history_bonus"] == 0
        assert ranked["recommendation_basis"] == plan["recommendation_basis"] == replan["recommendation_basis"] == "current_suitability"

    # The unique incomplete row retains its existing ordinary diagnostic credit.
    replace_entries([damaged, second, third])
    score(3, 3)

    duplicate = copy.deepcopy(damaged)
    if order == "reordered-keys-first":
        # JSON object member ordering is not observation identity, including
        # nested context objects. No field or value changes in the copy.
        duplicate["strategy_context"] = dict(reversed(list(duplicate["strategy_context"].items())))
        duplicate = dict(reversed(list(duplicate.items())))
        assert duplicate == damaged
        replace_entries([duplicate, second, damaged, third])
    else:
        replace_entries([damaged, second, third, duplicate])
    # Only the independent good rows count; the malformed copies have no
    # additional observation to contribute, whichever comes first.
    score(2, 4)


def test_distinct_incomplete_observations_keep_ordinary_diagnostics(tmp_path):
    store = _duplicate_store(tmp_path)
    rows = [_seed_feedback(store, n, n) for n in (1, 2, 3)]
    # These are different retained rows, not two copies. The limited fix must
    # not convert absence of identity metadata into one global duplicate key.
    for row in rows[:2]:
        row.pop("entry_id")
        row.pop("receipt_id")
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    raw["entries"] = rows
    store.path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    before = _feedback_snapshot(store)
    reopened = _duplicate_store(tmp_path)
    ordinary = _score_feedback(reopened)
    assert ordinary["sample_size"] == 3 and ordinary["reliability"] == "unknown"
    assert ordinary["task_instance_count"] == 3 and ordinary["authorization_granted"] is False
    assert _score_feedback(reopened, read_only=True)["sample_size"] == 1
    assert _feedback_snapshot(reopened) == before


# Scoring must reject impossible retained writer lengths without tightening
# ordinary legacy admission or rewriting the underlying evidence.
_WRITER_FIELDS = [
    ("task_class", 80), ("failure_category", 80), ("recovery", 80),
    ("task_instance_id", 40), ("required_output_type", 40),
    ("input_structure", 40), ("verification_mode", 40),
    ("completion_condition", 200),
]
_CONTEXT_FIELDS = {"required_output_type", "input_structure", "verification_mode",
                   "completion_condition"}


def _length_snapshot(root):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def _length_row(store, number, ctx, *, category=None, recovery=None, instance=None):
    receipt = _receipt(number, _DUP_CAP, verified=category is None)
    receipt["outcome"].update(failure_category=category, recovery=recovery)
    result = store.ingest_receipt(
        receipt, conversation_id=instance or f"conv_{number:016x}",
        strategy_context=ctx, evaluation={"met": category is None},
        duration_ms=400 if number == 1 else 100,
    )
    assert result["ingested"] and not result["authorization_granted"]
    return result["entry"]


@pytest.mark.parametrize("field,limit", _WRITER_FIELDS)
@pytest.mark.parametrize("character", ["x", "界"])
def test_retained_writer_length_boundary_scoring(tmp_path, field, limit, character):
    store = _duplicate_store(tmp_path)
    value = character * limit
    if field == "failure_category" and character == "x":
        value = "incorrect_result".ljust(limit)
    ctx = dict(_DUP_CTX)
    if field in _CONTEXT_FIELDS or field == "task_class":
        # Use an exact character boundary, including multibyte input,
        # rather than a UTF-8 byte limit.
        ctx[field] = value
    row = _length_row(store, 1, ctx,
        category=value if field == "failure_category" else None,
        recovery=value if field == "recovery" else None,
        instance=value if field == "task_instance_id" else None)
    container = row["strategy_context"] if field in _CONTEXT_FIELDS else row
    assert container[field] == value and len(container[field]) == limit
    for n in range(2, 5):
        _length_row(store, n, ctx)
    raw = json.loads(store.path.read_bytes())
    assert len(raw["entries"]) == 4
    # The writer allows arbitrary explicit output types and task-instance
    # strings; strict explanations already require known output + conv ID.
    strict_clean = 0 if field == "required_output_type" else 3 if field == "task_instance_id" else 4
    ck = row["comparison_key"]
    failed = int(field == "failure_category")
    before = _length_snapshot(tmp_path)
    ordinary = store.stats_for(_DUP_CAP, comparison_key=ck)
    strict = store.stats_for(_DUP_CAP, comparison_key=ck, read_only_history=True)
    assert ordinary["sample_size"] == 4
    assert ordinary["verified_success_count"] == 4 - failed
    assert ordinary["observed_success_rate_denominator"] == 4
    assert ordinary["mean_duration_ms"] == 175
    assert strict["sample_size"] == strict_clean
    if field != "required_output_type":
        ranked, plan, replan = _feedback_recommendations(store, ctx=ctx)
        assert ranked["history_bonus"] == (4 - failed) * 25 + 20
        assert plan["recommendation_basis"] == replan["recommendation_basis"] == "measured_history"
    assert _length_snapshot(tmp_path) == before
    target = raw["entries"][0]
    container = target["strategy_context"] if field in _CONTEXT_FIELDS else target
    container[field] += " " if field == "failure_category" and character == "x" else character
    store.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    before = _length_snapshot(tmp_path)
    reopened = _duplicate_store(tmp_path)
    ordinary = reopened.stats_for(_DUP_CAP, comparison_key=ck)
    strict = reopened.stats_for(_DUP_CAP, comparison_key=ck, read_only_history=True)
    print(f"{field}/{character}: ordinary={ordinary['sample_size']}/{ordinary['reliability']} "
          f"strict={strict['sample_size']}/{strict['reliability']} raw={ordinary['raw_entry_count']}")
    if field != "required_output_type":
        ranked, plan, replan = _feedback_recommendations(reopened, ctx=ctx)
        print(f"bonus={ranked['history_bonus']} plan={plan['recommendation_basis']} "
              f"replan={replan['recommendation_basis']}")
    assert ordinary["raw_entry_count"] == 4
    assert ordinary["sample_size"] == ordinary["verified_success_count"] == 3
    assert ordinary["failure_count"] == 0 and ordinary["mean_duration_ms"] == 100
    assert ordinary["task_instance_count"] == 3
    assert ordinary["reliability"] == strict["reliability"] == "unknown"
    assert ordinary["observed_success_rate_numerator"] is None
    assert ordinary["observed_success_rate_denominator"] is None
    assert strict["sample_size"] == min(strict_clean, 3)
    assert strict["excluded_damaged_entries"] == 4 - min(strict_clean, 3)
    assert not ordinary["authorization_granted"] and not strict["authorization_granted"]
    if field != "required_output_type":
        assert ranked["history_bonus"] == 0
        assert ranked["recommendation_basis"] == plan["recommendation_basis"] == replan["recommendation_basis"] == "current_suitability"
    assert _length_snapshot(tmp_path) == before


@pytest.mark.parametrize("field", ["input_structure", "verification_mode"])
def test_overlong_context_with_consistent_derived_identity_is_not_comparable(tmp_path, field):
    from project_guardian.composition_outcome_feedback import comparison_key_for
    import hashlib

    store = _duplicate_store(tmp_path)
    ctx = dict(_DUP_CTX, **{field: "界" * 40})
    row = _length_row(store, 1, ctx)
    assert store._valid_comparable_observation(row)
    raw = json.loads(store.path.read_bytes())
    target = raw["entries"][0]
    target["strategy_context"][field] += "界"
    # Keep the derived key/id internally consistent, so independent identity
    # and comparison-key guards do not accidentally hide the length defect.
    ck = comparison_key_for(dict(target["strategy_context"], task_class=target["task_class"]))
    target["comparison_key"] = ck
    identity = f"{target['receipt_id']}|{target['capability']}|{target['task_class']}|{ck}|1"
    target["entry_id"] = "out_" + hashlib.sha256(identity.encode()).hexdigest()[:20]
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = _length_snapshot(tmp_path)
    stats = store.stats_for(_DUP_CAP, comparison_key=ck, read_only_history=True)
    assert stats["sample_size"] == 0 and stats["excluded_damaged_entries"] == 1
    assert _length_snapshot(tmp_path) == before


def test_length_scoring_preserves_optional_legacy_and_environmental_evidence(tmp_path):
    store = _duplicate_store(tmp_path)
    for n in range(1, 5):
        _length_row(store, n, _DUP_CTX)
    nonquality = _length_row(store, 5, _DUP_CTX, category="unauthorized".ljust(80))
    assert nonquality["counts_toward_reliability"] is False
    assert normalize_failure_class(nonquality["failure_category"]) == normalize_failure_class("unauthorized")
    raw = json.loads(store.path.read_bytes())
    first, second, third, fourth, _ = raw["entries"]
    # Unique legacy/incomplete rows used to retain ordinary scoring credit;
    # absent, None and empty values do not violate a maximum string length.
    first.pop("strategy_context")
    second["strategy_context"] = {"completion_condition": None, "input_structure": ""}
    third["strategy_context"]["verification_mode"] = None
    fourth["recovery"] = ""
    fourth.pop("failure_category")
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = _length_snapshot(tmp_path)
    ordinary = _score_feedback(store)
    strict = _score_feedback(store, read_only=True)
    assert ordinary["raw_entry_count"] == 5
    assert ordinary["sample_size"] == ordinary["verified_success_count"] == 4
    assert ordinary["observed_success_rate_numerator"] == ordinary["observed_success_rate_denominator"] == 4
    assert strict["sample_size"] == 0 and strict["excluded_damaged_entries"] == 4
    assert _length_snapshot(tmp_path) == before


@pytest.mark.parametrize("field,limit", [("failure_category", 80), ("recovery", 80),
                                         ("completion_condition", 200)])
def test_synthesis_writer_bound_admission_preserves_provenance(tmp_path, field, limit):
    store = _duplicate_store(tmp_path)
    cap = "compose.synthesize"
    ctx = build_strategy_context(cap, explicit={"completion_condition": "界" * 200})
    for n in range(1, 5):
        receipt = _receipt(n, cap, verified=n != 1)
        receipt["generation"] = {"source": "local_model", "model_attempts": 1,
                                 "model_failures": ["output_rejected"] if n == 1 else []}
        if n == 1:
            receipt["outcome"].update(failure_category="incorrect_result".ljust(80),
                                      recovery="界" * 80)
        result = store.ingest_receipt(receipt, conversation_id=f"conv_{n:016x}",
            strategy_context=ctx, evaluation={"met": n != 1}, duration_ms=100)
        assert result["ingested"] and result["authorization_granted"] is False
        assert store._valid_comparable_observation(result["entry"])
    raw = json.loads(store.path.read_bytes())
    target = raw["entries"][0]
    for readonly in (False, True):
        stats = store.stats_for(cap, strategy_context=ctx, read_only_history=readonly)
        assert stats["observed_success_rate_numerator"] == 3
        assert stats["observed_success_rate_denominator"] == 4
    container = target["strategy_context"] if field == "completion_condition" else target
    assert len(container[field]) == limit
    container[field] += " " if field == "failure_category" else "界"
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = _length_snapshot(tmp_path)
    for readonly in (False, True):
        stats = _duplicate_store(tmp_path).stats_for(cap, strategy_context=ctx, read_only_history=readonly)
        assert stats["sample_size"] == stats["verified_success_count"] == 3
        assert stats["reliability"] == "unknown"
        assert stats["failure_count"] == stats["recovered_output_count"] == 0
        assert stats["authorization_granted"] is False
    assert _length_snapshot(tmp_path) == before


def test_length_scoring_excludes_only_impossible_rows_from_measured_denominator(tmp_path):
    store = _duplicate_store(tmp_path)
    for n in range(1, 6):
        _length_row(store, n, _DUP_CTX,
                    category="invalid_arguments".ljust(80) if n == 1 else None)
    raw = json.loads(store.path.read_bytes())
    assert raw["entries"][0]["failure_class"] == "invalid_input"
    for readonly in (False, True):
        stats = _score_feedback(store, read_only=readonly)
        assert (stats["observed_success_rate_numerator"], stats["observed_success_rate_denominator"]) == (4, 5)
        assert stats["failure_class_counts"]["invalid_input"] == 1
    raw["entries"][0]["failure_category"] += " "
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = _length_snapshot(tmp_path)
    for readonly in (False, True):
        stats = _score_feedback(store, read_only=readonly)
        assert (stats["observed_success_rate_numerator"], stats["observed_success_rate_denominator"]) == (4, 4)
        assert stats["failure_count"] == 0 and stats["mean_duration_ms"] == 100
        ranked = store.rank_capabilities([_DUP_CAP], strategy_context=_DUP_CTX,
                                         read_only_history=readonly)[0]
        assert ranked["history_bonus"] == 120 and not ranked["authorization_granted"]
    assert _length_snapshot(tmp_path) == before


def test_overlong_duplicate_still_invalidates_matching_identity(tmp_path):
    store = _duplicate_store(tmp_path)
    for n in range(1, 5):
        _length_row(store, n, _DUP_CTX)
    raw = json.loads(store.path.read_bytes())
    raw["entries"].append(dict(raw["entries"][0], recovery="x" * 81))
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = _length_snapshot(tmp_path)
    for readonly in (False, True):
        stats = _score_feedback(store, read_only=readonly)
        assert stats["sample_size"] == 3 and stats["reliability"] == "unknown"
    assert _length_snapshot(tmp_path) == before


# Ordinary scoring rejects explicit contradictions, not incomplete legacy
# metadata or surprising but possible output of the current receipt writer.
@pytest.mark.parametrize("damage,category,changes", [
    ("failed_success", None, {"verification_status": "failed"}),
    ("unmet_success", None, {"strategy_context.completion_condition_met": False}),
    ("integer_success", None, {"success": 1}),
    ("null_success", None, {"success": None}),
    ("text_success", None, {"success": "true"}),
    ("integer_credit", None, {"counts_toward_reliability": 1}),
    ("null_credit", None, {"counts_toward_reliability": None}),
    ("text_credit", None, {"counts_toward_reliability": "false"}),
    ("bad_status", None, {"verification_status": "pending"}),
    ("nonboolean_completion", None, {"strategy_context.completion_condition_met": 1}),
    ("unauthorized_credit", "unauthorized", {"counts_toward_reliability": True}),
    ("unavailable_credit", "unavailable_capability", {"counts_toward_reliability": True}),
    ("environment_credit", "upstream_stale", {"counts_toward_reliability": True}),
    ("forged_exclusion_class", "unauthorized", {"failure_class": "unsuccessful_execution",
                                               "counts_toward_reliability": True}),
    ("wrong_failure_class", "invalid_arguments", {"failure_class": "unsuccessful_execution"}),
    ("unknown_class", "incorrect_result", {"failure_class": "custom_impossible_class"}),
    ("nonstring_category", "incorrect_result", {"failure_category": ["incorrect_result"]}),
    ("nonstring_class", "incorrect_result", {"failure_class": ["unsuccessful_execution"]}),
    ("boundary_impossible_class", "invalid_arguments".ljust(80), {"failure_class": "insufficient_evidence"}),
    ("boundary_unknown_prefix", "界" * 80, {"failure_class": "invalid_input"}),
])
def test_ordinary_contradictory_retained_feedback_excluded(tmp_path, damage, category, changes):
    store = _duplicate_store(tmp_path)
    target = _length_row(store, 1, _DUP_CTX, category=category)
    for n in (2, 3, 4):
        _length_row(store, n, _DUP_CTX)
    clean = _score_feedback(store)
    strict_clean = _score_feedback(store, read_only=True)
    eligible = target["counts_toward_reliability"]
    assert clean["sample_size"] == strict_clean["sample_size"] == (4 if eligible else 3)
    assert clean["reliability"] == ("measured" if eligible else "unknown")
    ranked, plan, replan = _feedback_recommendations(store)
    expected_clean_bonus = (120 if category is None else 95) if eligible else 0
    assert ranked["history_bonus"] == expected_clean_bonus
    assert plan["recommendation_basis"] == replan["recommendation_basis"] == clean["reliability"].replace(
        "measured", "measured_history").replace("unknown", "current_suitability")
    raw = json.loads(store.path.read_bytes())
    assert len({row["entry_id"] for row in raw["entries"]}) == 4
    for key, value in changes.items():
        if "." in key:
            parent, key = key.split(".")
            raw["entries"][0][parent][key] = value
        else:
            raw["entries"][0][key] = value
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = _length_snapshot(tmp_path)
    reopened = _duplicate_store(tmp_path)
    ordinary = _score_feedback(reopened)
    strict = _score_feedback(reopened, read_only=True)
    ranked, plan, replan = _feedback_recommendations(reopened)
    print(f"{damage}: normal={ordinary['sample_size']}/{ordinary['reliability']} "
          f"strict={strict['sample_size']}/{strict['reliability']} bonus={ranked['history_bonus']} "
          f"plan={plan['recommendation_basis']} replan={replan['recommendation_basis']}")
    assert _length_snapshot(tmp_path) == before
    assert ordinary["raw_entry_count"] == 4
    assert ordinary["sample_size"] == ordinary["verified_success_count"] == 3
    assert ordinary["failure_count"] == 0 and ordinary["mean_duration_ms"] == 100
    assert ordinary["task_instance_count"] == 3
    assert ordinary["reliability"] == strict["reliability"] == "unknown"
    assert ordinary["observed_success_rate_numerator"] is ordinary["observed_success_rate_denominator"] is None
    assert strict["sample_size"] == 3 and strict["excluded_damaged_entries"] == 1
    assert not ordinary["authorization_granted"] and not strict["authorization_granted"]
    assert ranked["history_bonus"] == 0
    assert ranked["recommendation_basis"] == plan["recommendation_basis"] == replan["recommendation_basis"] == "current_suitability"


@pytest.mark.parametrize("verified,success,met,category,expected_success,expected_class,eligible", [
    (True, False, True, None, False, "unsuccessful_execution", True),
    (True, True, True, "custom outcome", True, "unsuccessful_execution", True),
    (True, True, True, "unauthorized", True, "unauthorized_request", False),
    (True, True, True, "verified_success", True, "unsuccessful_execution", True),
    (False, "truthy", True, None, False, None, True),
    (True, "truthy", False, None, False, None, True),
    (True, False, None, "   ", False, "unsuccessful_execution", True),
    (False, False, False, "unauthorized".ljust(80), False, "unauthorized_request", False),
    (False, False, False, "unauthorized".ljust(80) + "x", False, "unsuccessful_execution", True),
    (False, False, False, " " * 80 + "unauthorized", False, "unauthorized_request", False),
    (False, False, False, " " * 75 + "unavailable_capability", False, "unavailable_dependency", False),
    (False, False, False, " " * 67 + "invalid_arguments", False, "invalid_input", True),
    (False, False, False, "界" * 81, False, "unsuccessful_execution", True),
    (False, False, False, "INVALID_ARGUMENTS".ljust(80), False, "invalid_input", True),
    (False, False, False, "upstream_stale".ljust(80) + "界", False, "unsuccessful_execution", True),
])
def test_genuine_writer_relationships_remain_ordinary_observations(
        tmp_path, verified, success, met, category, expected_success, expected_class, eligible):
    store = _duplicate_store(tmp_path)
    receipt = _receipt(1, _DUP_CAP, verified=verified)
    receipt["outcome"].update(success=success, failure_category=category)
    kwargs = dict(conversation_id="conv_0000000000000001", strategy_context=_DUP_CTX,
                  evaluation=None if met is None else {"met": met}, duration_ms=400)
    written = store.ingest_receipt(receipt, **kwargs)
    assert written["ingested"] and not written["authorization_granted"]
    row = written["entry"]
    assert row["success"] is expected_success
    assert row["failure_class"] == expected_class
    assert row["counts_toward_reliability"] is eligible
    assert row["strategy_context"]["completion_condition_met"] is met
    if category:
        assert row["failure_category"] == category[:80]
    for n in (2, 3, 4):
        _length_row(store, n, _DUP_CTX)
    before = _length_snapshot(tmp_path)
    retry = store.ingest_receipt(receipt, **kwargs)
    assert retry["idempotent"] and not retry["ingested"] and retry["entry"] == row
    assert _length_snapshot(tmp_path) == before
    stats = _score_feedback(_duplicate_store(tmp_path))
    assert stats["raw_entry_count"] == 4
    assert stats["sample_size"] == 3 + int(eligible)
    assert stats["verified_success_count"] == 3 + int(eligible and expected_success)
    assert stats["failure_count"] == int(eligible and not expected_success)
    assert stats["reliability"] == ("measured" if eligible else "unknown")
    assert stats["authorization_granted"] is False
    assert _length_snapshot(tmp_path) == before


def test_ordinary_contradiction_filter_precedes_correlation_cap(tmp_path):
    store = _duplicate_store(tmp_path)
    _length_row(store, 1, _DUP_CTX, category="incorrect_result", instance="conv_0000000000000001")
    _length_row(store, 2, _DUP_CTX, instance="conv_0000000000000001")
    _length_row(store, 3, _DUP_CTX, instance="conv_0000000000000002")
    _length_row(store, 4, _DUP_CTX, instance="conv_0000000000000003")
    _length_row(store, 5, _DUP_CTX, instance="conv_0000000000000001")
    raw = json.loads(store.path.read_bytes())
    raw["entries"][-1]["verification_status"] = "failed"
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = _length_snapshot(tmp_path)
    reopened = _duplicate_store(tmp_path)
    stats = _score_feedback(reopened)
    ranked, plan, replan = _feedback_recommendations(reopened)
    print(f"correlation normal={stats['verified_success_count']}/{stats['sample_size']} "
          f"mean={stats['mean_duration_ms']} bonus={ranked['history_bonus']}")
    assert stats["raw_entry_count"] == 5 and stats["sample_size"] == 4
    assert stats["verified_success_count"] == 3 and stats["failure_count"] == 1
    assert stats["mean_duration_ms"] == 175
    assert (stats["observed_success_rate_numerator"], stats["observed_success_rate_denominator"]) == (3, 4)
    assert ranked["history_bonus"] == 95
    assert plan["recommendation_basis"] == replan["recommendation_basis"] == "measured_history"
    assert _score_feedback(reopened, read_only=True)["sample_size"] == 4
    assert _length_snapshot(tmp_path) == before


def test_ordinary_contradiction_filter_preserves_missing_legacy_metadata(tmp_path):
    store = _duplicate_store(tmp_path)
    for n in (1, 2, 3, 4):
        _length_row(store, n, _DUP_CTX)
    raw = json.loads(store.path.read_bytes())
    a, b, c, d = raw["entries"]
    a.pop("verification_status")
    a.pop("failure_class")
    b.pop("counts_toward_reliability")
    b.pop("failure_category")
    c["strategy_context"].pop("completion_condition_met")
    d.pop("strategy_context")
    d.pop("success")
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = _length_snapshot(tmp_path)
    stats = _score_feedback(_duplicate_store(tmp_path))
    assert stats["raw_entry_count"] == stats["sample_size"] == 4
    assert stats["verified_success_count"] == 3 and stats["failure_count"] == 1
    assert stats["reliability"] == "measured"
    assert _score_feedback(store, read_only=True)["sample_size"] == 0
    assert _length_snapshot(tmp_path) == before
