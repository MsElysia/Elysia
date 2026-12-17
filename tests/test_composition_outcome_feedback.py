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


def _draft(root, path, *, constrained=False):
    import json

    cs = ConversationStore(resolve_conversation_root(root))
    cid = cs.create(objective="Summarize staffing",
                    completion_condition="Get approval" if constrained else "")["conversation_id"]
    steps = cs.commit_operator_task_state(
        cid, expected_revision=0, outstanding_steps=["Setup", "Summary", "Review"],
        next_safe_action="Setup",
    )["conversation"]["task_steps"]
    labor, summary, review = [s["step_id"] for s in steps]

    def bind(sid, cap, args):
        return cs.bind_operator_step(
            cid, expected_revision=cs.get(cid)["checkpoint_revision"], step_id=sid,
            capability=cap, arguments=args,
        )["conversation"]["checkpoint_revision"]

    rev = bind(labor, "calculator.labor", {"hourly_rate_usd": "46", "painters": 1,
                                            "hours_per_day": 4, "days": 1})
    cs.execute_verified_bound_step(cid, step_id=labor, expected_revision=rev,
                                   authorize_calculator=True, authorize_record_completion=True)
    rev = bind(summary, "compose.synthesize", {"evidence_step_ids": [labor]})

    class Model:
        calls = 0

        def generate(self, messages, **options):
            self.calls += 1
            if path == "host_after_error":
                raise RuntimeError("private exception detail")
            text = "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY\nSetup $184."
            if path == "host_after_rejection" or (path == "model_retry" and self.calls == 1):
                text += " Private rejected $888."
            # Model text and metadata cannot set host attribution.
            return json.dumps({"draft": text, "draft_path": "host_after_error", "recovery": "fabricated"})

    model = Model()
    kwargs = dict(expected_revision=rev, step_id=summary, authorize_compose_synthesize=True,
                  authorize_record_completion=True, draft_model=model)
    result = cs.execute_verified_bound_step(cid, **kwargs)
    assert result["verified"]
    cs = ConversationStore(resolve_conversation_root(root))
    saved = cs.get(cid)
    assert saved["objective"] == "Summarize staffing" and saved["next_safe_action"] == "Review"
    assert saved["task_steps"][-1]["step_id"] == review
    receipt = cs.get_checkpoint(cid)["last_execution_receipt"]
    step = saved["task_steps"][1]
    draft = saved["estimate_draft"]
    assert receipt == result["receipt"]
    assert not draft["approved"] and "184" in draft["text"] and "888" not in draft["text"]
    assert model.calls == (1 if path == "model" else 2)
    for item in (receipt, step["result_reference"], step["execution_history"][-1], draft):
        assert item["draft_path"] == path
    evaluation = cs.evaluate_bound_step(cid, step_id=summary)["evaluation"]
    assert evaluation["met"] and not evaluation["authorization_granted"]
    assert evaluation["draft_path"] == path
    assert evaluation["review_required"] is path.startswith("host_")
    entries = cs.outcome_store.export_store()["entries"]
    entry, = [e for e in entries if e["receipt_id"] == receipt["execution_id"]]
    assert entry["draft_path"] == path
    assert entry["recovery"] == receipt["outcome"]["recovery"]
    assert "Private rejected" not in repr(saved) + repr(entries)
    assert "private exception detail" not in repr(saved) + repr(entries)
    replay = cs.execute_verified_bound_step(cid, execution_id=receipt["execution_id"], **kwargs)
    assert replay["idempotent"] and replay["receipt"] == receipt
    assert cs.outcome_store.export_store()["entries"] == entries
    assert model.calls == (1 if path == "model" else 2)
    return cs.outcome_store, entry


@pytest.mark.parametrize("path,success,recovery", [
    ("model", True, None), ("model_retry", True, "model_retry"),
    ("host_after_rejection", False, "host_fallback"), ("host_after_error", None, "host_fallback"),
])
def test_draft_verification_and_strategy_attribution_are_separate(tmp_path, path, success, recovery):
    store, entry = _draft(tmp_path, path)
    assert entry["success"] is success and entry["recovery"] == recovery
    assert entry["verification_status"] == "verified"
    assert entry["counts_toward_reliability"] is (success is not None)
    if success:
        assert entry["failure_category"] is entry["failure_class"] is None
    stats = store.stats_for("compose.synthesize")
    assert stats["sample_size"] == int(success is not None)
    assert stats["verified_success_count"] == int(success is True)
    assert stats["failure_count"] == int(success is False)


def test_ten_verified_host_recoveries_cannot_recommend_failed_model(tmp_path):
    for _ in range(10):
        store, entry = _draft(tmp_path, "host_after_rejection")
    ctx = build_strategy_context("compose.synthesize")
    row, = rank_replan_candidates([{"capability": "compose.synthesize"}],
                                  outcome_store=store, strategy_context=ctx)
    assert row["history_bonus"] == 0 and not row["authorization_granted"]
    stats = row["stats"]
    assert stats["raw_entry_count"] == stats["host_fallback_count"] == 10
    assert stats["observed_success_rate_numerator"] == 0
    assert stats["observed_success_rate_denominator"] == 10
    assert stats["failure_class_counts"] == {"unsuccessful_execution": 10}


def test_legacy_draft_entries_are_visible_without_rewriting_or_awarding_credit(store):
    import json

    store.ingest_receipt(_receipt(1, "compose.synthesize"), conversation_id="conv_aaaaaaaaaaaaaaaa")
    record = json.loads(store.path.read_text(encoding="utf-8"))
    row = record["entries"][0]
    row.pop("draft_path", None)
    row.update(success=True, counts_toward_reliability=True, failure_category="verified_success",
               failure_class="unsuccessful_execution")
    store.path.write_text(json.dumps(record), encoding="utf-8")
    before = store.path.read_bytes()
    stats = store.stats_for("compose.synthesize")
    assert stats["raw_entry_count"] == 1 and stats["sample_size"] == 0
    entry, = store.export_store()["entries"]
    assert entry["success"] is None and entry["counts_toward_reliability"] is False
    assert entry["failure_class"] is None and entry["failure_category"] is None
    assert store.path.read_bytes() == before


def test_an_explicit_task_condition_is_not_established_by_draft_verification(tmp_path):
    store, entry = _draft(tmp_path, "model", constrained=True)
    assert entry["success"] is None
    assert store.stats_for("compose.synthesize")["sample_size"] == 0
