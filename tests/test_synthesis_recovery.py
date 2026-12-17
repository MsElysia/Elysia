"""Normal task execution must preserve failed attempts and truthful recovery credit."""
from __future__ import annotations

import copy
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

from project_guardian import conversation_continuity as continuity
from project_guardian.capability_composition import (
    list_composable_capabilities,
    validate_replan_proposal,
)
from project_guardian.composition_outcome_feedback import (
    OutcomeFeedbackError,
    OutcomeFeedbackStore,
    build_strategy_context,
    resolve_outcome_feedback_root,
)
from project_guardian.conversation_continuity import (
    ContinuityError,
    ConversationStore,
    resolve_conversation_root,
)


class ScriptedModel:
    """Only the local model dependency is substituted; host checks are real."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def generate(self, messages, *, json_mode=False):
        self.calls.append(copy.deepcopy(messages))
        response = self.responses[len(self.calls) - 1]
        if isinstance(response, Exception):
            raise response
        return response


def _valid_draft(phrase="source reviewed"):
    return json.dumps({"draft": f"WORKING DRAFT\nVerified amount USD 80.00. {phrase}"})


def _prepared(tmp_path, *, phrase="source reviewed"):
    root = resolve_conversation_root(tmp_path)
    store = ConversationStore(root)
    other = store.create(objective="Unrelated research remains unchanged")
    conv = store.create(
        objective="Summarize a verified workshop budget",
        completion_condition="A grounded working draft retains the verified amount",
    )
    cid = conv["conversation_id"]
    state = store.commit_operator_task_state(
        cid, expected_revision=0,
        outstanding_steps=["Calculate the verified amount", "Summarize the budget"],
        next_safe_action="Calculate the verified amount",
    )["conversation"]
    source_id, synth_id = [s["step_id"] for s in state["task_steps"]]
    state = store.bind_operator_step(
        cid, step_id=source_id, expected_revision=state["checkpoint_revision"],
        capability="calculator.labor",
        arguments={"hourly_rate_usd": "40.00", "painters": 1, "days": 1, "hours_per_day": 2},
    )["conversation"]
    state = store.execute_verified_bound_step(
        cid, step_id=source_id, expected_revision=state["checkpoint_revision"],
        authorize_calculator=True, authorize_record_completion=True,
    )["conversation"]
    state = store.bind_operator_step(
        cid, step_id=synth_id, expected_revision=state["checkpoint_revision"],
        capability="compose.synthesize",
        arguments={"evidence_step_ids": [source_id], "banner": "WORKING DRAFT",
                   "required_phrases": [phrase]},
    )["conversation"]
    return store, cid, source_id, synth_id, state, other


def _execute(store, cid, step_id, state, model, **kwargs):
    return store.execute_verified_bound_step(
        cid, step_id=step_id, expected_revision=state["checkpoint_revision"],
        authorize_compose_synthesize=True, authorize_record_completion=True,
        draft_model=model, **kwargs,
    )


def test_failed_synthesis_survives_restart_replan_review_and_recovery(tmp_path):
    # A colon is valid operator input, but cannot be fabricated by the fallback.
    # Both model drafts omit it, so production postchecks reject all three paths.
    phrase = "field notes: reviewed"
    store, cid, source_id, synth_id, before, other = _prepared(tmp_path, phrase=phrase)
    model = ScriptedModel('{"draft":"bad"}', '{"draft":"still bad"}')
    execution_id = "exec_0000000000000060"
    with pytest.raises(ContinuityError, match="synthesize rejected"):
        _execute(store, cid, synth_id, before, model, execution_id=execution_id)
    assert len(model.calls) == 2

    store = ConversationStore(resolve_conversation_root(tmp_path))
    failed = store.get(cid)
    step = next(s for s in failed["task_steps"] if s["step_id"] == synth_id)
    assert step["execution_status"] == "failed"
    assert step["verification_status"] == "failed"
    assert step["status"] == "pending"
    assert step["last_failure_category"] == "incorrect_result"
    assert step["result_reference"]["execution_id"] == execution_id
    assert step["execution_history"][-1]["verified"] is False
    assert failed["objective"] == before["objective"]
    assert failed["completion_condition"] == before["completion_condition"]
    assert failed["checkpoint_revision"] == before["checkpoint_revision"]
    assert failed["next_safe_action"] == before["next_safe_action"]
    assert failed["advancement_needs_review"] is True
    assert failed["task_steps"][0] == before["task_steps"][0]
    assert "estimate_draft" not in failed
    assert store.get(other["conversation_id"]) == other
    context = store.assemble_model_context(cid, "Resume the unfinished task", budget_tokens=8192)
    facing = next(s for s in context["checkpoint"]["task_steps"] if s["step_id"] == synth_id)
    assert facing["execution_status"] == "failed"
    assert context["operator_task_state"]["advancement_needs_review"] is True
    assert context["checkpoint"]["revision"] == before["checkpoint_revision"]
    assert context["checkpoint"]["authorization_state"] == "none"
    evaluation = store.evaluate_bound_step(cid, step_id=synth_id)["evaluation"]
    assert evaluation["met"] is False
    assert evaluation["replanning_recommended"] is True
    entries = store.outcome_store.export_store()["entries"]
    failure = next(e for e in entries if e["receipt_id"] == execution_id)
    assert failure["success"] is False
    assert failure["generation"]["model_attempts"] == 2
    replay_model = ScriptedModel(_valid_draft(phrase))
    with pytest.raises(ContinuityError, match="execution_id already failed"):
        _execute(store, cid, synth_id, failed, replay_model, execution_id=execution_id)
    assert not replay_model.calls
    assert store.get(cid) == failed

    validated = validate_replan_proposal(
        {"objective": "Model attempted to change the goal", "revision_reason": "Use a corrected draft",
         "steps": [{"capability": "compose.synthesize", "expected_outcome": "Produce corrected budget draft",
                    "notes": "Include the required phrase using the verified upstream amount"}]},
        original_objective=before["objective"],
        available_capabilities=list_composable_capabilities(), evaluation=evaluation,
        failed_capability="compose.synthesize",
    )
    applied = store.apply_validated_replan(
        cid, expected_revision=failed["checkpoint_revision"], validated_plan=validated,
        evaluation=evaluation, failed_step_id=synth_id,
    )
    assert applied["authorization_granted"] is False
    assert applied["authorization_inherited"] is False
    store = ConversationStore(resolve_conversation_root(tmp_path))
    replanned = store.get(cid)
    assert replanned["objective"] == before["objective"]
    assert replanned["advancement_needs_review"] is True
    assert replanned["task_steps"][0] == before["task_steps"][0]
    archive = replanned["adaptive_replan"]["failed_attempts"][-1]
    assert archive["result_reference"]["execution_id"] == execution_id
    assert archive["result_reference"]["generation"]["source"] == "host_fallback"
    new_id = next(s["step_id"] for s in replanned["task_steps"] if s["status"] == "pending")
    bound = store.bind_operator_step(
        cid, step_id=new_id, expected_revision=replanned["checkpoint_revision"],
        capability="compose.synthesize", arguments=before["task_steps"][1]["arguments"],
    )["conversation"]
    good = ScriptedModel(_valid_draft(phrase))
    with pytest.raises(ContinuityError, match="not authorized"):
        store.execute_verified_bound_step(
            cid, step_id=new_id, expected_revision=bound["checkpoint_revision"],
            authorize_record_completion=True, draft_model=good,
        )
    assert not good.calls
    done = _execute(store, cid, new_id, bound, good)
    assert done["verified"] is True
    assert done["conversation"]["objective"] == before["objective"]
    assert done["conversation"]["task_steps"][0] == before["task_steps"][0]
    assert done["conversation"]["estimate_draft"]["approved"] is False
    assert done["receipt"]["generation"]["source"] == "local_model"


@pytest.mark.parametrize("raises", [False, True])
def test_verified_fallback_survives_restart_without_model_success_credit(tmp_path, raises):
    store, cid, _, synth_id, before, _ = _prepared(tmp_path)
    response = RuntimeError("private model exception must not be retained") if raises else '{"draft":"bad"}'
    model = ScriptedModel(response, response)
    execution_id = "exec_0000000000000061"
    done = _execute(store, cid, synth_id, before, model, execution_id=execution_id)
    assert done["verified"] is True
    assert len(model.calls) == 2
    generation = done["receipt"]["generation"]
    assert generation == {"source": "host_fallback", "model_attempts": 2,
                          "model_failures": ["generation_failed" if raises else "output_rejected"] * 2}
    assert done["receipt"]["outcome"]["success"] is True
    assert done["receipt"]["outcome"]["recovery"] == "host_grounded_summary"

    store = ConversationStore(resolve_conversation_root(tmp_path))
    reopened = store.get(cid)
    step = next(s for s in reopened["task_steps"] if s["step_id"] == synth_id)
    assert step["status"] == "completed"
    assert step["result_reference"]["generation"] == generation
    assert step["execution_history"][-1]["generation"] == generation
    assert reopened["estimate_draft"]["generation"] == generation
    assert store.get_checkpoint(cid)["last_execution_receipt"]["generation"] == generation
    assert store.evaluate_bound_step(cid, step_id=synth_id)["evaluation"]["met"] is True
    entry = next(e for e in store.outcome_store.export_store()["entries"] if e["receipt_id"] == execution_id)
    assert entry["success"] is True
    assert entry["generation"] == generation
    assert entry["strategy_success"] is False
    assert entry["counts_toward_reliability"] is (not raises)
    stats = store.outcome_store.stats_for("compose.synthesize")
    assert stats["verified_success_count"] == 0
    assert stats["sample_size"] == (0 if raises else 1)
    assert stats["failure_count"] == (0 if raises else 1)
    assert stats["recovered_output_count"] == 1
    assert "private model exception" not in json.dumps(reopened) + json.dumps(entry)
    replay = _execute(store, cid, synth_id, before, model, execution_id=execution_id)
    assert replay["idempotent"] is True
    assert replay["receipt"]["generation"] == generation
    assert len(model.calls) == 2
    assert store.outcome_store.stats_for("compose.synthesize")["raw_entry_count"] == 1


@pytest.mark.parametrize("retry", [False, True])
def test_verified_model_and_retry_success_keep_attributed_learning(tmp_path, retry):
    store, cid, _, synth_id, state, _ = _prepared(tmp_path)
    model = ScriptedModel(*(['{"draft":"bad"}'] if retry else []), _valid_draft())
    done = _execute(store, cid, synth_id, state, model)
    assert done["receipt"]["generation"] == {
        "source": "local_model", "model_attempts": 2 if retry else 1,
        "model_failures": ["output_rejected"] if retry else [],
    }
    assert done["receipt"]["outcome"]["recovery"] is None
    stats = store.outcome_store.stats_for("compose.synthesize")
    assert stats["verified_success_count"] == 1
    assert stats["sample_size"] == 1
    assert stats["recovered_output_count"] == 0


def test_failure_persistence_error_never_claims_durable_recovery_or_feedback(tmp_path, monkeypatch):
    store, cid, _, synth_id, before, _ = _prepared(tmp_path, phrase="field notes: reviewed")
    saved_write = continuity._atomic_write_json

    def fail_conversation_write(path, payload):
        if path == store._conv_path(cid):
            raise OSError("simulated disk failure")
        return saved_write(path, payload)

    monkeypatch.setattr(continuity, "_atomic_write_json", fail_conversation_write)
    with pytest.raises(ContinuityError, match="failure state could not be durably recorded"):
        _execute(store, cid, synth_id, before, ScriptedModel('{"draft":"bad"}', '{"draft":"bad"}'))
    assert store.get(cid) == before
    assert store.outcome_store.stats_for("compose.synthesize")["raw_entry_count"] == 0


def test_failed_checkpoint_refresh_preserves_authoritative_failure_context(tmp_path, monkeypatch):
    store, cid, _, synth_id, before, _ = _prepared(tmp_path, phrase="field notes: reviewed")
    saved_write = continuity._atomic_write_json

    def fail_checkpoint_write(path, payload):
        if path == store._checkpoint_path(cid):
            raise OSError("simulated checkpoint disk failure")
        return saved_write(path, payload)

    monkeypatch.setattr(continuity, "_atomic_write_json", fail_checkpoint_write)
    with pytest.raises(ContinuityError, match="failure saved in conversation; recovery checkpoint"):
        _execute(store, cid, synth_id, before, ScriptedModel('{"draft":"bad"}', '{"draft":"bad"}'))
    store = ConversationStore(resolve_conversation_root(tmp_path))
    context = store.assemble_model_context(cid, "Resume safely", budget_tokens=8192)
    failed = next(s for s in context["checkpoint"]["task_steps"] if s["step_id"] == synth_id)
    assert failed["execution_status"] == "failed"
    assert failed["status"] == "pending"
    assert context["checkpoint"]["revision"] == before["checkpoint_revision"]
    assert context["objective"] == before["objective"]
    assert store.outcome_store.stats_for("compose.synthesize")["raw_entry_count"] == 0


def test_recovered_rejections_do_not_inflate_measured_strategy_success(tmp_path):
    # Independent conversations defeat the existing per-task observation cap.
    for valid in [True] * 2 + [False] * 10:
        store, cid, _, synth_id, state, _ = _prepared(tmp_path)
        responses = [_valid_draft()] if valid else ['{"draft":"bad"}'] * 2
        done = _execute(store, cid, synth_id, state, ScriptedModel(*responses))
        assert done["verified"] is True  # All twelve produce useful output.
    stats = store.outcome_store.stats_for(
        "compose.synthesize", strategy_context=build_strategy_context("compose.synthesize"),
    )
    assert stats["evidence_sufficient"] is True
    assert stats["observed_success_rate_numerator"] == 2
    assert stats["observed_success_rate_denominator"] == 12
    assert stats["recovered_output_count"] == 10


def test_mixed_rejection_and_outage_retains_negative_quality_evidence(tmp_path):
    store, cid, _, synth_id, before, _ = _prepared(tmp_path)
    done = _execute(store, cid, synth_id, before, ScriptedModel('{"draft":"bad"}', RuntimeError("offline")))
    entry = next(e for e in store.outcome_store.export_store()["entries"]
                 if e["receipt_id"] == done["receipt"]["execution_id"])
    assert entry["success"] is True
    assert entry["strategy_success"] is False
    assert entry["counts_toward_reliability"] is True
    assert entry["generation"]["model_failures"] == ["output_rejected", "generation_failed"]
    assert store.outcome_store.stats_for("compose.synthesize")["failure_count"] == 1


@pytest.mark.parametrize("had_rejected_output", [False, True])
def test_failed_fallback_keeps_task_failure_separate_from_model_quality(tmp_path, had_rejected_output):
    store, cid, _, synth_id, before, _ = _prepared(tmp_path, phrase="field notes: reviewed")
    first = '{"draft":"bad"}' if had_rejected_output else RuntimeError("offline")
    execution_id = "exec_0000000000000064"
    with pytest.raises(ContinuityError, match="synthesize rejected"):
        _execute(store, cid, synth_id, before, ScriptedModel(first, RuntimeError("offline")),
                 execution_id=execution_id)
    store = ConversationStore(resolve_conversation_root(tmp_path))
    entry = next(e for e in store.outcome_store.export_store()["entries"]
                 if e["receipt_id"] == execution_id)
    assert entry["success"] is False
    assert entry["strategy_success"] is False
    assert entry["counts_toward_reliability"] is had_rejected_output
    assert store.evaluate_bound_step(cid, step_id=synth_id)["evaluation"]["replanning_recommended"] is True
    stats = store.outcome_store.stats_for("compose.synthesize")
    assert stats["sample_size"] == int(had_rejected_output)
    assert stats["failure_count"] == int(had_rejected_output)


def test_legacy_synthesis_success_remains_readable_but_unattributed(tmp_path):
    store = OutcomeFeedbackStore(resolve_outcome_feedback_root(tmp_path))
    # Existing persisted history predates generation provenance. Do not rewrite it.
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    payload["entries"] = [{"entry_id": "old-entry", "receipt_id": "exec_0000000000000062",
                           "capability": "compose.synthesize", "success": True,
                           "counts_toward_reliability": True, "provenance": "host_verified_receipt"}]
    store.path.write_text(json.dumps(payload), encoding="utf-8")
    old_bytes = store.path.read_bytes()
    stats = store.stats_for("compose.synthesize")
    assert stats["raw_entry_count"] == 1
    assert stats["sample_size"] == 0
    assert stats["unattributed_success_count"] == 1
    assert store.export_store()["entries"] == payload["entries"]
    assert store.path.read_bytes() == old_bytes


def test_feedback_rejects_unbounded_or_raw_generation_metadata(tmp_path):
    store = OutcomeFeedbackStore(resolve_outcome_feedback_root(tmp_path))
    receipt = {"execution_id": "exec_0000000000000063", "capability": "compose.synthesize",
               "verified": True, "outcome": {"success": True}}
    for generation in (
        {"source": "local_model", "model_attempts": 200, "model_failures": []},
        {"source": "local_model", "model_attempts": 1, "model_failures": [], "raw": "private"},
        {"source": "host_fallback", "model_attempts": 2, "model_failures": ["private", "private"]},
        {"source": [], "model_attempts": 1, "model_failures": []},
        {"source": "host_fallback", "model_attempts": 2, "model_failures": [{}, []]},
    ):
        with pytest.raises(OutcomeFeedbackError, match="generation"):
            store.ingest_receipt({**receipt, "generation": generation})
    assert store.export_store()["entry_count"] == 0


@pytest.mark.parametrize("archive", [
    {"failed_attempts": None},
    {"failed_attempts": [{"result_reference": "damaged"}]},
    {"failed_attempts": [{"result_reference": ["damaged"]}]},
    {"failed_attempts": [None]},
    "damaged",
])
def test_malformed_prior_failure_archive_stops_before_execution_without_rewriting(tmp_path, archive):
    store, cid, _, synth_id, before, _ = _prepared(tmp_path)
    path = store._conv_path(cid)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["adaptive_replan"] = archive
    path.write_text(json.dumps(record), encoding="utf-8")
    original_bytes = path.read_bytes()
    model = ScriptedModel(_valid_draft())
    with pytest.raises(ContinuityError, match="malformed adaptive failure history"):
        _execute(store, cid, synth_id, before, model)
    assert not model.calls
    assert path.read_bytes() == original_bytes
    assert store.outcome_store.stats_for("compose.synthesize")["raw_entry_count"] == 0
