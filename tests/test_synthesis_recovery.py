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


def _prepared(tmp_path, *, phrase="source reviewed", planned=False):
    root = resolve_conversation_root(tmp_path)
    store = ConversationStore(root)
    other = store.create(objective="Unrelated research remains unchanged")
    conv = store.create(
        objective="Summarize a verified workshop budget",
        completion_condition="A grounded working draft retains the verified amount",
    )
    cid = conv["conversation_id"]
    labels = ["Calculate the verified amount", "Summarize the budget"]
    plan_options = {}
    if planned:
        from project_guardian.capability_composition import map_validated_plan_to_outstanding_steps
        plan = [{"capability": "calculator.labor", "expected_outcome": labels[0], "depends_on": []},
                {"capability": "compose.synthesize", "expected_outcome": labels[1], "depends_on": [0]}]
        labels = map_validated_plan_to_outstanding_steps({"steps": plan})
        plan_options["validated_steps"] = plan
    state = store.commit_operator_task_state(
        cid, expected_revision=0,
        outstanding_steps=labels, next_safe_action=labels[0], **plan_options,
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


SYNTHESIS_ADMISSION_ID = "exec_000000000000d0a1"


def _synthesis_journal(store, cid, eid=SYNTHESIS_ADMISSION_ID):
    return store._conv_dir(cid) / (eid + ".pending.json")


def test_verified_journal_first_write_fault_restart_never_repeats_model(tmp_path, monkeypatch):
    from test_conversation_store_containment import snapshot
    store, cid, _, sid, before, _ = _prepared(tmp_path)
    journal = _synthesis_journal(store, cid)
    previous = snapshot(tmp_path)
    real = continuity._atomic_write_json
    model = ScriptedModel(_valid_draft(), _valid_draft())
    faults = []

    def fail_verified_receipt(path, payload):
        if path == journal and "receipt" in payload and not faults:
            faults.append(True)
            raise OSError("synthetic journal write failure before bytes")
        return real(path, payload)

    with monkeypatch.context() as m:
        m.setattr(continuity, "_atomic_write_json", fail_verified_receipt)
        with pytest.raises(ContinuityError, match="recoverable execution state"):
            _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert faults == [True] and len(model.calls) == 1
    restarted = ConversationStore(resolve_conversation_root(tmp_path))
    assert restarted.get(cid) == before
    stable = snapshot(tmp_path)
    # Run the actual retry even on BASE: no marker is left by the first failed
    # post-model receipt write, so BASE erroneously invokes the model again.
    try:
        replay = _execute(restarted, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    except ContinuityError as exc:
        assert "unresolved pending execution state" in str(exc)
    else:
        pytest.fail(f"same unresolved ID executed again: calls={len(model.calls)}, verified={replay['verified']}")
    assert len(model.calls) == 1
    assert journal.is_file()
    marker = json.loads(journal.read_text())
    assert marker["phase"] == "ADMITTED"
    assert marker["conversation_id"] == cid and marker["step_id"] == sid
    assert marker["execution_id"] == SYNTHESIS_ADMISSION_ID
    assert marker["expected_revision"] == before["checkpoint_revision"]
    assert "receipt" not in marker
    assert snapshot(tmp_path) == stable
    assert {k:v for k,v in stable.items() if not k.endswith(journal.name)} == previous


@pytest.mark.parametrize("fault", ["before-write", "temp-replace", "bad-readback"])
def test_synthesis_admission_failure_never_invokes_model(tmp_path, monkeypatch, fault):
    from test_conversation_store_containment import snapshot
    store, cid, _, sid, before, _ = _prepared(tmp_path)
    journal = _synthesis_journal(store, cid)
    temp = journal.with_suffix(".json.tmp")
    old = snapshot(tmp_path)
    real = continuity._atomic_write_json
    replace = continuity.os.replace
    model = ScriptedModel(_valid_draft())
    def write(path, payload):
        if path == journal and fault == "before-write":
            raise OSError("synthetic private path")
        real(path, payload)
        if path == journal and fault == "bad-readback":
            journal.write_text('{"schema":"elysia.execution-pending.v1","phase":"wrong"}')
    def replace_temp(src, dst):
        if Path(dst) == journal:
            raise OSError("synthetic private path")
        return replace(src, dst)
    with monkeypatch.context() as m:
        m.setattr(continuity, "_atomic_write_json", write)
        if fault == "temp-replace":
            m.setattr(continuity.os, "replace", replace_temp)
        with pytest.raises(ContinuityError, match="could not durably admit synthesis") as exc:
            _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
        assert "synthetic private path" not in str(exc.value)
    assert not model.calls
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    assert reopened.get(cid) == before
    stable = snapshot(tmp_path)
    if fault == "before-write":
        assert stable == old
        # No bytes and no invocation: the explicit same ID is safe to admit.
        done = _execute(reopened, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
        assert done["verified"] and len(model.calls) == 1 and not journal.exists()
    else:
        assert (temp if fault == "temp-replace" else journal).is_file()
        with pytest.raises(ContinuityError, match="unresolved pending"):
            _execute(reopened, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
        assert not model.calls and snapshot(tmp_path) == stable


@pytest.mark.parametrize("fault", ["upgrade-temp", "upgrade-readback", "checkpoint", "record", "index"])
def test_synthesis_verified_fault_keeps_admission_or_receipt(tmp_path, monkeypatch, fault):
    from test_conversation_store_containment import snapshot
    store, cid, _, sid, before, _ = _prepared(tmp_path)
    journal = _synthesis_journal(store, cid)
    temp = journal.with_suffix(".json.tmp")
    cp = store._checkpoint_path(cid)
    rec = store._conv_path(cid)
    index = store._index_path()
    initial = {p: p.read_bytes() for p in (cp, rec, index, store.outcome_store.path)}
    model = ScriptedModel(_valid_draft())
    real = continuity._atomic_write_json
    replace = continuity.os.replace
    def write(path, payload):
        if fault == "checkpoint" and path == cp or fault == "record" and path == rec or fault == "index" and path == index:
            raise OSError("synthetic persistence fault")
        real(path, payload)
        if fault == "upgrade-readback" and path == journal and "receipt" in payload:
            journal.write_text('{"schema":"elysia.execution-pending.v1","phase":"wrong"}')
    def replace_temp(src, dst):
        if Path(dst) == journal and json.loads(Path(src).read_text()).get("phase") == "VERIFIED_RECEIPT":
            raise OSError("synthetic upgrade fault")
        return replace(src, dst)
    with monkeypatch.context() as m:
        m.setattr(continuity, "_atomic_write_json", write)
        if fault == "upgrade-temp":
            m.setattr(continuity.os, "replace", replace_temp)
        with pytest.raises(ContinuityError):
            _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert len(model.calls) == 1
    marker = json.loads(journal.read_text())
    assert marker["phase"] == ("ADMITTED" if fault == "upgrade-temp" else
                               "wrong" if fault == "upgrade-readback" else "VERIFIED_RECEIPT")
    if fault == "upgrade-temp":
        assert json.loads(temp.read_text())["receipt"]["verified"] is True
    if fault in ("upgrade-temp", "upgrade-readback", "checkpoint"):
        assert all(p.read_bytes() == contents for p, contents in initial.items())
    elif fault == "record":
        assert cp.read_bytes() != initial[cp] and rec.read_bytes() == initial[rec]
    else:
        assert cp.read_bytes() != initial[cp] and rec.read_bytes() != initial[rec]
    assert index.read_bytes() == initial[index]
    assert store.outcome_store.path.read_bytes() == initial[store.outcome_store.path]
    restarted = ConversationStore(resolve_conversation_root(tmp_path))
    stable = snapshot(tmp_path)
    if fault == "index":
        # Durable record + exact checkpoint permit existing committed replay,
        # even with the retained journal; no new execution or feedback.
        replay = _execute(restarted, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
        assert replay["idempotent"] and not replay["executed"]
        assert replay["receipt"] == marker["receipt"]
    else:
        with pytest.raises(ContinuityError):
            _execute(restarted, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert len(model.calls) == 1 and snapshot(tmp_path) == stable


@pytest.mark.parametrize("fault", ["record", "checkpoint", "index", "feedback"])
def test_synthesis_failed_attempt_fault_retains_exact_id(tmp_path, monkeypatch, fault):
    from test_conversation_store_containment import snapshot
    store, cid, _, sid, before, _ = _prepared(tmp_path, phrase="field notes: reviewed")
    journal = _synthesis_journal(store, cid)
    cp, rec, index = store._checkpoint_path(cid), store._conv_path(cid), store._index_path()
    paths = {"checkpoint": cp, "record": rec, "index": index, "feedback": store.outcome_store.path}
    old = {p: p.read_bytes() for p in paths.values()}
    model = ScriptedModel('{"draft":"bad"}', '{"draft":"still bad"}')
    real = continuity._atomic_write_json
    replace = continuity.os.replace
    def write(path, payload):
        if fault != "feedback" and path == paths[fault]:
            raise OSError("synthetic failure write")
        return real(path, payload)
    def replace_feedback(src, dst):
        if Path(dst) == paths["feedback"]:
            raise OSError("synthetic feedback failure")
        return replace(src, dst)
    with monkeypatch.context() as m:
        m.setattr(continuity, "_atomic_write_json", write)
        if fault == "feedback":
            m.setattr(continuity.os, "replace", replace_feedback)
        with pytest.raises(continuity.SynthesisAttemptError) as caught:
            _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert len(model.calls) == 2
    assert caught.value.recorded is (fault != "record")
    assert caught.value.checkpoint_saved is (fault in ("index", "feedback"))
    assert caught.value.index_saved is (fault == "feedback")
    assert paths[fault].read_bytes() == old[paths[fault]]
    assert json.loads(journal.read_text())["phase"] == "ADMITTED"
    assert 'still bad' not in journal.read_text() and 'field notes' not in journal.read_text()
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    stable = snapshot(tmp_path)
    with pytest.raises(ContinuityError, match="unresolved pending"):
        _execute(reopened, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert len(model.calls) == 2 and snapshot(tmp_path) == stable


@pytest.mark.parametrize("planned", [False, True])
def test_synthesis_marker_present_during_model_and_retired_on_commit(tmp_path, planned):
    store, cid, _, sid, before, _ = _prepared(tmp_path, planned=planned)
    journal = _synthesis_journal(store, cid)
    assert not journal.exists()
    class ObservedModel(ScriptedModel):
        def generate(self, messages, *, json_mode=False):
            marker = json.loads(journal.read_text())
            assert marker == {
                "schema": "elysia.execution-pending.v1", "phase": "ADMITTED",
                "conversation_id": cid, "step_id": sid, "execution_id": SYNTHESIS_ADMISSION_ID,
                "expected_revision": before["checkpoint_revision"], "capability": "compose.synthesize",
                "binding_sha256": continuity.hashlib.sha256(
                    continuity._canonical(before["task_steps"][1]["arguments"]).encode()).hexdigest(),
                "authorization_state": "request_only_not_persisted",
            }
            return super().generate(messages, json_mode=json_mode)
    model = ObservedModel(_valid_draft())
    with pytest.raises(ContinuityError, match="not authorized"):
        store.execute_verified_bound_step(cid, step_id=sid, expected_revision=before["checkpoint_revision"],
            authorize_record_completion=True, draft_model=model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert not model.calls and not journal.exists()
    result = _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert len(model.calls) == 1 and result["verified"] and not journal.exists()
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    replay = _execute(reopened, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["idempotent"] and not replay["executed"] and replay["receipt"] == result["receipt"]
    assert len(model.calls) == 1


@pytest.mark.parametrize("suffix", [".pending.json", ".pending.json.tmp"])
def test_synthesis_pending_residue_survives_revision_change_and_explicit_fresh_id(tmp_path, suffix):
    from test_conversation_store_containment import snapshot
    store, cid, _, sid, before, _ = _prepared(tmp_path)
    journal = store._conv_dir(cid) / (SYNTHESIS_ADMISSION_ID + suffix)
    journal.write_bytes(b"synthetic malformed admission")
    model = ScriptedModel(_valid_draft())
    changed = store.commit_operator_task_state(cid, expected_revision=before["checkpoint_revision"],
        next_safe_action="Review the verified budget")["conversation"]
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    stable = snapshot(tmp_path)
    with pytest.raises(ContinuityError):
        _execute(reopened, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    with pytest.raises(ContinuityError, match="unresolved pending"):
        _execute(reopened, cid, sid, changed, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert not model.calls and snapshot(tmp_path) == stable
    done = _execute(reopened, cid, sid, changed, model, execution_id="exec_000000000000d0a2")
    assert done["verified"] and len(model.calls) == 1
    assert journal.read_bytes() == b"synthetic malformed admission"


def test_synthesis_success_outcome_write_fault_keeps_verified_marker_and_replays(tmp_path, monkeypatch):
    from test_conversation_store_containment import snapshot
    store, cid, _, sid, before, _ = _prepared(tmp_path)
    journal = _synthesis_journal(store, cid)
    outcome = store.outcome_store.path
    old = outcome.read_bytes()
    replace = continuity.os.replace
    model = ScriptedModel(_valid_draft())
    def replace_feedback(src, dst):
        if Path(dst) == outcome:
            raise OSError("synthetic feedback failure")
        return replace(src, dst)
    with monkeypatch.context() as m:
        m.setattr(continuity.os, "replace", replace_feedback)
        done = _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert done["verified"] and len(model.calls) == 1
    assert outcome.read_bytes() == old
    marker = json.loads(journal.read_text())
    assert marker["phase"] == "VERIFIED_RECEIPT" and marker["receipt"] == done["receipt"]
    reboot = ConversationStore(resolve_conversation_root(tmp_path))
    stable = snapshot(tmp_path)
    replay = _execute(reboot, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["idempotent"] and not replay["executed"] and replay["receipt"] == done["receipt"]
    assert replay["outcome_feedback_status"] == "recorded" and not journal.exists()
    assert len(model.calls) == 1
    assert {k:v for k,v in snapshot(tmp_path).items() if k.startswith("conversations/")}
    stable_after = snapshot(tmp_path)
    excluded = {str(journal.relative_to(tmp_path)), *(str(p.relative_to(tmp_path)) for p in
                (outcome, outcome.with_suffix(".json.bak"), outcome.with_suffix(".json.tmp")))}
    assert {k:v for k,v in stable_after.items() if k not in excluded} == {
        k:v for k,v in stable.items() if k not in excluded}
    assert _execute(ConversationStore(resolve_conversation_root(tmp_path)), cid, sid, before,
                    None, execution_id=SYNTHESIS_ADMISSION_ID)["outcome_feedback_status"] == "recorded"
    assert snapshot(tmp_path) == stable_after


def test_synthesis_complete_recorded_failure_retires_marker_and_allows_fresh_id(tmp_path):
    store, cid, _, sid, before, _ = _prepared(tmp_path, phrase="field notes: reviewed")
    journal = _synthesis_journal(store, cid)
    model = ScriptedModel('{"draft":"bad"}', '{"draft":"bad"}', _valid_draft("field notes: reviewed"))
    with pytest.raises(continuity.SynthesisAttemptError) as err:
        _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert err.value.recorded and err.value.checkpoint_saved and err.value.index_saved
    assert not journal.exists() and len(model.calls) == 2
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    failed = reopened.get(cid)
    with pytest.raises(ContinuityError, match="already failed"):
        _execute(reopened, cid, sid, failed, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert len(model.calls) == 2
    done = _execute(reopened, cid, sid, failed, model, execution_id="exec_000000000000d0a2")
    assert done["verified"] and len(model.calls) == 3


@pytest.mark.parametrize("fault", ["before-write", "replace"])
def test_synthesis_committed_feedback_recovery_exact_id(tmp_path, monkeypatch, fault):
    from project_guardian import composition_outcome_feedback as feedback
    from test_conversation_store_containment import snapshot
    store, cid, _, sid, before, _ = _prepared(tmp_path, planned=True)
    journal = _synthesis_journal(store, cid)
    outcome = store.outcome_store.path
    old = outcome.read_bytes()
    original_write = feedback._atomic_write_json
    replace = continuity.os.replace
    model = ScriptedModel(_valid_draft())
    def fail_write(path, value):
        if Path(path) == outcome:
            raise OSError("synthetic feedback before write")
        return original_write(path, value)
    def fail_replace(src, dst):
        if Path(dst) == outcome:
            raise OSError("synthetic feedback replace")
        return replace(src, dst)
    with monkeypatch.context() as m:
        if fault == "before-write":
            m.setattr(feedback, "_atomic_write_json", fail_write)
        else:
            m.setattr(continuity.os, "replace", fail_replace)
        done = _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert done["verified"] and len(model.calls) == 1
    assert outcome.read_bytes() == old
    marker = json.loads(journal.read_text())
    assert marker["phase"] == "VERIFIED_RECEIPT" and marker["receipt"] == done["receipt"]
    paths = (store._conv_path(cid), store._checkpoint_path(cid), store._index_path())
    stable = {p: p.read_bytes() for p in paths}
    reboot = ConversationStore(resolve_conversation_root(tmp_path))
    replay = _execute(reboot, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["idempotent"] and not replay["executed"] and not replay["advanced"]
    assert replay["receipt"] == done["receipt"] and len(model.calls) == 1
    assert all(p.read_bytes() == value for p, value in stable.items())
    entries = reboot.outcome_store.read_receipt_entries(SYNTHESIS_ADMISSION_ID)
    assert len(entries) == 1, f"credit count after committed replay={len(entries)}, model calls={len(model.calls)}"
    assert replay["outcome_feedback_status"] == "recorded"
    assert not journal.exists()
    assert not outcome.with_suffix(".json.tmp").exists()
    assert entries[0]["generation"] == done["receipt"]["generation"]
    assert entries[0]["strategy_success"] is True and entries[0]["counts_toward_reliability"] is True
    assert json.loads(outcome.read_text())["entries"][:-1] == json.loads(old)["entries"]
    final = snapshot(tmp_path)
    for host in (reboot, ConversationStore(resolve_conversation_root(tmp_path))):
        again = _execute(host, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
        assert again["outcome_feedback_status"] == "recorded" and again["receipt"] == done["receipt"]
        assert not again["executed"] and not again["advanced"]
        assert snapshot(tmp_path) == final and len(model.calls) == 1



def _interrupted_feedback(tmp_path, monkeypatch, *, planned=False, replies=None, replace_fault=True):
    from project_guardian import composition_outcome_feedback as feedback
    store, cid, _, sid, before, other = _prepared(tmp_path, planned=planned)
    outcome = store.outcome_store.path
    original = outcome.read_bytes()
    model = ScriptedModel(*(replies or [_valid_draft()]))
    write = feedback._atomic_write_json
    replace = continuity.os.replace
    def fail_write(path, value):
        if Path(path) == outcome:
            raise OSError("synthetic before write")
        return write(path, value)
    def fail_replace(src, dst):
        if Path(dst) == outcome:
            raise OSError("synthetic replace fault")
        return replace(src, dst)
    with monkeypatch.context() as m:
        if replace_fault:
            m.setattr(continuity.os, "replace", fail_replace)
        else:
            m.setattr(feedback, "_atomic_write_json", fail_write)
        done = _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert done["verified"] and done["outcome_feedback_status"] == "pending"
    assert outcome.read_bytes() == original
    assert _synthesis_journal(store, cid).is_file()
    return store, cid, sid, before, model, done, other


@pytest.mark.parametrize("kind", ["model", "retry", "fallback-rejected", "fallback-outage"])
@pytest.mark.parametrize("planned", [False, True])
def test_committed_synthesis_recovery_preserves_strategy_context(tmp_path, monkeypatch, kind, planned):
    from test_conversation_store_containment import snapshot
    responses = {
        "model": [_valid_draft()],
        "retry": ['{"draft":"bad"}', _valid_draft()],
        "fallback-rejected": ['{"draft":"bad"}'] * 2,
        "fallback-outage": [RuntimeError("synthetic outage")] * 2,
    }[kind]
    store, cid, sid, before, model, done, other = _interrupted_feedback(
        tmp_path, monkeypatch, planned=planned, replies=responses)
    outcome = store.outcome_store.path
    pending = json.loads(outcome.with_suffix(".json.tmp").read_text())
    original_entry = pending["entries"][-1]
    stable = {p: p.read_bytes() for p in (store._conv_path(cid), store._checkpoint_path(cid),
                                          store._index_path(), store._conv_path(other["conversation_id"]))}
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    replay = _execute(reopened, cid, sid, before, None, execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["outcome_feedback_status"] == "recorded" and replay["receipt"] == done["receipt"]
    assert not replay["executed"] and not replay["advanced"] and len(model.calls) == len(responses)
    assert all(p.read_bytes() == value for p, value in stable.items())
    assert json.loads(outcome.read_text()) == pending
    entries = reopened.outcome_store.read_receipt_entries(SYNTHESIS_ADMISSION_ID)
    assert entries == [original_entry]
    assert original_entry["strategy_success"] is (kind in {"model", "retry"})
    assert original_entry["counts_toward_reliability"] is (kind != "fallback-outage")
    assert original_entry["strategy_context"]["completion_condition"] == before["completion_condition"]
    assert original_entry["comparison_key"] == build_strategy_context(
        "compose.synthesize", step=replay["conversation"]["task_steps"][-1],
        conversation=replay["conversation"], completion_condition_met=True)["comparison_key"]
    final = snapshot(tmp_path)
    assert _execute(ConversationStore(resolve_conversation_root(tmp_path)), cid, sid, before,
                    None, execution_id=SYNTHESIS_ADMISSION_ID)["outcome_feedback_status"] == "recorded"
    assert snapshot(tmp_path) == final


@pytest.mark.parametrize("damage", [
    "missing-journal", "legacy-journal", "binding", "journal-temp", "journal-receipt",
    "index-temp", "index-row", "record-temp", "checkpoint-temp", "context",
    "bad-primary", "duplicate-key", "identity-gap", "bad-temp", "foreign-temp",
    "foreign-scope", "wrong-generation", "wrong-context", "wrong-comparison",
    "wrong-strategy", "wrong-recovery", "wrong-success", "duplicate-credit",
])
def test_committed_synthesis_feedback_damaged_proof_never_writes(tmp_path, monkeypatch, damage):
    from project_guardian import composition_outcome_feedback as feedback
    from test_conversation_store_containment import snapshot
    store, cid, sid, before, model, done, other = _interrupted_feedback(tmp_path, monkeypatch)
    journal = _synthesis_journal(store, cid)
    outcome = store.outcome_store.path
    temp = outcome.with_suffix(".json.tmp")
    if damage == "missing-journal":
        journal.unlink()
    elif damage == "legacy-journal":
        journal.write_text(json.dumps({"schema": "elysia.execution-pending.v1",
                                       "receipt": done["receipt"], "step_id": sid}))
    elif damage in {"binding", "journal-receipt"}:
        marker = json.loads(journal.read_text())
        if damage == "binding":
            marker["binding_sha256"] = "0" * 64
        else:
            marker["receipt"]["generation"]["model_attempts"] = 2
        journal.write_text(continuity._json_write_text(marker))
    elif damage in {"journal-temp", "index-temp", "record-temp", "checkpoint-temp"}:
        path = {"journal-temp": journal, "index-temp": store._index_path(),
                "record-temp": store._conv_path(cid), "checkpoint-temp": store._checkpoint_path(cid)}[damage]
        path.with_suffix(".json.tmp").write_text("uncertain residue")
    elif damage == "index-row":
        index = json.loads(store._index_path().read_text())
        index["conversations"][0]["checkpoint_revision"] -= 1
        store._index_path().write_text(continuity._json_write_text(index))
    elif damage == "context":
        path = store._conv_path(cid)
        rec = json.loads(path.read_text())
        rec["completion_condition"] = "Changed comparison context"
        path.write_text(continuity._json_write_text(rec))
    elif damage == "bad-primary":
        outcome.write_text("corrupt")
    elif damage == "duplicate-key":
        outcome.write_text(outcome.read_text().replace('"entries":', '"entries": [], "entries":', 1))
    elif damage == "identity-gap":
        raw = json.loads(outcome.read_text())
        raw["recovery_note"] = "missing identities"
        outcome.write_text(continuity._json_write_text(raw))
    elif damage == "bad-temp":
        temp.write_text("unreadable pending data")
    elif damage == "foreign-temp":
        raw = json.loads(temp.read_text())
        raw["entries"][0]["duration_ms"] = 555
        temp.write_text(continuity._json_write_text(raw))
    else:
        raw = json.loads(temp.read_text())
        entry = raw["entries"][-1]
        if damage == "foreign-scope":
            entry["task_instance_id"] = other["conversation_id"]
        elif damage == "wrong-generation":
            entry["generation"] = {"source": "local_model", "model_attempts": 2,
                                   "model_failures": ["output_rejected"]}
        elif damage == "wrong-context":
            entry["strategy_context"]["completion_condition"] = "Other criterion"
        elif damage == "wrong-comparison":
            entry["task_class"] = "other_class"
            entry["comparison_key"] = "ck_other"
            entry["entry_id"] = feedback._entry_id(entry["receipt_id"], entry["capability"],
                                                    entry["task_class"], True, entry["comparison_key"])
        elif damage == "wrong-strategy":
            entry["strategy_success"] = False
        elif damage == "wrong-recovery":
            entry["recovery"] = "host_grounded_summary"
        elif damage == "wrong-success":
            entry["success"] = False
            entry["entry_id"] = feedback._entry_id(entry["receipt_id"], entry["capability"],
                                                    entry["task_class"], False, entry["comparison_key"])
        elif damage == "duplicate-credit":
            raw["entries"].append(copy.deepcopy(entry))
        outcome.write_text(continuity._json_write_text(raw))
        temp.unlink()
    stable = snapshot(tmp_path)
    reboot = ConversationStore(resolve_conversation_root(tmp_path))
    replay = _execute(reboot, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["idempotent"] and not replay["executed"] and not replay["advanced"]
    assert replay["outcome_feedback_status"] == "unavailable"
    assert snapshot(tmp_path) == stable and len(model.calls) == 1


def test_committed_synthesis_feedback_repeated_failure_and_fresh_grants(tmp_path, monkeypatch):
    from project_guardian import composition_outcome_feedback as feedback
    from test_conversation_store_containment import snapshot
    store, cid, sid, before, model, done, _ = _interrupted_feedback(
        tmp_path, monkeypatch, replace_fault=False, planned=True)
    journal = _synthesis_journal(store, cid)
    stable = snapshot(tmp_path)
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    for synth, record in ((False, True), (True, False)):
        with pytest.raises(ContinuityError, match="not authorized"):
            reopened.execute_verified_bound_step(
                cid, step_id=sid, expected_revision=before["checkpoint_revision"],
                execution_id=SYNTHESIS_ADMISSION_ID, draft_model=model,
                authorize_compose_synthesize=synth, authorize_record_completion=record)
        assert snapshot(tmp_path) == stable
    original = feedback._atomic_write_json
    def repeat_failure(path, value):
        if Path(path) == store.outcome_store.path:
            raise OSError("synthetic repeated write fault")
        return original(path, value)
    with monkeypatch.context() as m:
        m.setattr(feedback, "_atomic_write_json", repeat_failure)
        retry = _execute(reopened, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert retry["outcome_feedback_status"] == "pending" and snapshot(tmp_path) == stable
    assert journal.is_file() and len(model.calls) == 1
    final = _execute(ConversationStore(resolve_conversation_root(tmp_path)), cid, sid, before,
                     None, execution_id=SYNTHESIS_ADMISSION_ID)
    assert final["outcome_feedback_status"] == "recorded" and not journal.exists()


def test_committed_synthesis_feedback_readback_mismatch_retains_journal(tmp_path, monkeypatch):
    from project_guardian import composition_outcome_feedback as feedback
    from test_conversation_store_containment import snapshot
    store, cid, sid, before, model, done, _ = _interrupted_feedback(
        tmp_path, monkeypatch, replace_fault=False)
    original = feedback._atomic_write_json
    def corrupt_readback(path, value):
        original(path, value)
        if Path(path) == store.outcome_store.path:
            raw = json.loads(path.read_text())
            raw["entries"][-1]["strategy_success"] = False
            path.write_text(continuity._json_write_text(raw))
    with monkeypatch.context() as m:
        m.setattr(feedback, "_atomic_write_json", corrupt_readback)
        replay = _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["outcome_feedback_status"] == "unavailable"
    assert _synthesis_journal(store, cid).is_file()
    stable = snapshot(tmp_path)
    retry = _execute(ConversationStore(resolve_conversation_root(tmp_path)), cid, sid, before,
                     None, execution_id=SYNTHESIS_ADMISSION_ID)
    assert retry["outcome_feedback_status"] == "unavailable"
    assert snapshot(tmp_path) == stable and len(model.calls) == 1



@pytest.mark.parametrize("damage", [
    "ref-type", "history-result", "amount", "args", "char-count", "bool-attempts",
    "outcome-chronology", "step-binding", "history-order", "draft-approved",
    "index-duplicate", "index-temp", "record-duplicate", "nonfinite-record",
    "backup-corrupt", "backup-foreign", "missing-backup", "temp-nan", "temp-duplicate",
    "journal-admitted", "journal-case-alias",
])
def test_rehashed_matching_contradictions_refuse_credit(tmp_path, monkeypatch, damage):
    from test_pending_execution_identity_fence import manifest
    from project_guardian import composition_outcome_feedback as feedback
    store, cid, sid, before, model, done, other = _interrupted_feedback(
        tmp_path, monkeypatch, planned=True)
    record_path, checkpoint_path, index_path = store._conv_path(cid), store._checkpoint_path(cid), store._index_path()
    journal = _synthesis_journal(store, cid)
    outcome = store.outcome_store.path
    temp, backup = outcome.with_suffix(".json.tmp"), outcome.with_suffix(".json.bak")
    record, checkpoint, marker = (json.loads(p.read_text()) for p in (record_path, checkpoint_path, journal))
    step, source = record["task_steps"][-1], record["task_steps"][0]
    receipt = checkpoint["last_execution_receipt"]
    if damage == "ref-type":
        step["result_reference"]["result_type"] = "usd_total"
    elif damage == "history-result":
        step["execution_history"][-1]["result"] = "not_synthesis"
    elif damage == "amount":
        source["result_reference"]["result"] = source["result_reference"]["amount_usd"] = "999"
        source["execution_history"][-1]["result"] = "999"
    elif damage == "args":
        step["arguments"]["required_phrases"] = ["not in the draft"]
    elif damage == "char-count":
        receipt["char_count"] += 1
    elif damage == "bool-attempts":
        gen = {**receipt["generation"], "model_attempts": True}
        for obj in (receipt, record["estimate_draft"], step["result_reference"], step["execution_history"][-1]):
            obj["generation"] = gen
    elif damage == "outcome-chronology":
        receipt["outcome"]["created_utc"] = "2000-01-01T00:00:00Z"
    elif damage == "step-binding":
        step["expected_result_type"] = "usd_total"
    elif damage == "history-order":
        step["execution_history"].append({"event": "reopened"})
    elif damage == "draft-approved":
        record["estimate_draft"]["approved"] = True
    elif damage == "index-duplicate":
        raw = json.loads(index_path.read_text())
        raw["conversations"].append(copy.deepcopy(raw["conversations"][-1]))
        index_path.write_text(continuity._json_write_text(raw))
    elif damage == "index-temp":
        index_path.with_suffix(".json.tmp").write_text("uncertain")
    elif damage == "record-duplicate":
        record_path.write_text(record_path.read_text().replace('"title":', '"title": "wrong", "title":', 1))
    elif damage == "nonfinite-record":
        record["opaque_test"] = float("nan")
    elif damage == "backup-corrupt":
        backup.write_text("damaged")
    elif damage == "backup-foreign":
        raw = json.loads(backup.read_text())
        raw["created_utc"] = "2000-01-01T00:00:00Z"
        backup.write_text(continuity._json_write_text(raw))
    elif damage == "missing-backup":
        backup.unlink()
    elif damage == "temp-nan":
        raw = json.loads(temp.read_text())
        raw["entries"][-1]["duration_ms"] = float("nan")
        temp.write_text(continuity._json_write_text(raw))
    elif damage == "temp-duplicate":
        temp.write_text(temp.read_text().replace('"strategy_success":', '"strategy_success": false, "strategy_success":', 1))
    elif damage == "journal-admitted":
        marker["phase"] = "ADMITTED"
        marker.pop("receipt")
        journal.write_text(continuity._json_write_text(marker))
    elif damage == "journal-case-alias":
        alias = journal.with_name(journal.name.upper())
        hop = journal.with_suffix(".hop")
        journal.rename(hop)
        hop.rename(alias)
    if damage in {"ref-type", "history-result", "amount", "args", "char-count", "bool-attempts",
                  "outcome-chronology", "step-binding", "history-order", "draft-approved", "nonfinite-record"}:
        checkpoint["task_steps"] = copy.deepcopy(record["task_steps"])
        checkpoint["content_sha256"] = continuity._checkpoint_content_sha256(checkpoint)
        marker["receipt"] = receipt
        marker["binding_sha256"] = continuity.hashlib.sha256(
            continuity._canonical(step["arguments"]).encode()).hexdigest()
        for path, value in ((record_path, record), (checkpoint_path, checkpoint), (journal, marker)):
            path.write_text(continuity._json_write_text(value))
    stable = manifest(tmp_path)
    try:
        reply = _execute(ConversationStore(store.root), cid, sid, before, None,
                         execution_id=SYNTHESIS_ADMISSION_ID)
    except ContinuityError:
        pass
    else:
        assert reply["outcome_feedback_status"] == "unavailable" and not reply["executed"]
    assert manifest(tmp_path) == stable and len(model.calls) == 1


def test_capacity_never_evicts_unrelated_credit_on_recovery(tmp_path, monkeypatch):
    from test_pending_execution_identity_fence import manifest
    from project_guardian import composition_outcome_feedback as feedback
    store, cid, sid, before, model, done, _ = _interrupted_feedback(
        tmp_path, monkeypatch, planned=True, replace_fault=False)
    raw = json.loads(store.outcome_store.path.read_text())
    monkeypatch.setattr(feedback, "MAX_ENTRIES", len(raw["entries"]))
    stable = manifest(tmp_path)
    result = _execute(ConversationStore(store.root), cid, sid, before, None,
                      execution_id=SYNTHESIS_ADMISSION_ID)
    assert result["outcome_feedback_status"] == "unavailable" and not result["executed"]
    assert manifest(tmp_path) == stable and len(model.calls) == 1


def test_concurrent_same_id_and_unrelated_writer_preserve_credit(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from project_guardian import composition_outcome_feedback as feedback
    from test_pending_execution_identity_fence import manifest
    store, cid, sid, before, model, done, sibling = _interrupted_feedback(
        tmp_path, monkeypatch, planned=True, replace_fault=False)
    old = json.loads(store.outcome_store.path.read_text())
    # Competing independent feedback store uses ordinary ingest on a synthetic
    # distinct receipt, deliberately not the interrupted receipt.
    unrelated = {"execution_id": "exec_000000000000abcd", "capability": "calculator.labor",
                 "verified": True, "outcome": {"success": True}}
    barrier = Barrier(7)
    def attempt(i):
        if i == 6:
            other_store = OutcomeFeedbackStore(store.outcome_store.root)
            barrier.wait()
            return other_store.ingest_receipt(unrelated, conversation_id=sibling["conversation_id"],
                evaluation={"met": True, "category": "verified_success"})
        reopened = ConversationStore(store.root)
        barrier.wait()
        return _execute(reopened, cid, sid, before, None, execution_id=SYNTHESIS_ADMISSION_ID)
    before_manifest = manifest(tmp_path)
    with ThreadPoolExecutor(max_workers=7) as pool:
        replies = list(pool.map(attempt, range(7)))
    assert all(r["outcome_feedback_status"] == "recorded" and not r["executed"] for r in replies[:6])
    assert replies[6]["ingested"]
    actual = json.loads(store.outcome_store.path.read_text())["entries"]
    assert actual[:len(old["entries"])] == old["entries"]
    assert len(actual) == len(old["entries"]) + 2
    assert sum(e["receipt_id"] == SYNTHESIS_ADMISSION_ID for e in actual) == 1
    assert sum(e["receipt_id"] == unrelated["execution_id"] for e in actual) == 1
    assert not _synthesis_journal(store,cid).exists() and len(model.calls) == 1
    after = manifest(tmp_path)
    allowed = {str(p.relative_to(tmp_path)) for p in (store.outcome_store.path,
        store.outcome_store.path.with_suffix(".json.bak"), store.outcome_store.root,
        _synthesis_journal(store,cid), store.root/cid)}
    assert {k:v for k,v in before_manifest.items() if k not in allowed} == {
        k:v for k,v in after.items() if k not in allowed}


def test_recorded_replay_with_retained_journal_and_no_journal_is_read_only(tmp_path, monkeypatch):
    from test_pending_execution_identity_fence import manifest
    store, cid, sid, before, model, done, _ = _interrupted_feedback(
        tmp_path, monkeypatch, planned=True, replace_fault=False)
    journal = _synthesis_journal(store,cid)
    contents = journal.read_bytes()
    result = _execute(ConversationStore(store.root), cid, sid, before, None,
                      execution_id=SYNTHESIS_ADMISSION_ID)
    assert result["outcome_feedback_status"] == "recorded"
    for retained in (True, False):
        if retained:
            journal.write_bytes(contents)
        else:
            journal.unlink()
        stable = manifest(tmp_path)
        result = _execute(ConversationStore(store.root), cid, sid, before, None,
                          execution_id=SYNTHESIS_ADMISSION_ID)
        assert result["outcome_feedback_status"] == "recorded" and not result["executed"]
        assert manifest(tmp_path) == stable


def test_unbound_injected_feedback_destination_cannot_receive_recovered_credit(tmp_path, monkeypatch):
    from test_pending_execution_identity_fence import manifest
    store, cid, sid, before, model, _, _ = _interrupted_feedback(
        tmp_path / "original", monkeypatch, planned=True, replace_fault=False)
    injected = OutcomeFeedbackStore(tmp_path / "injected")
    reopened = ConversationStore(store.root, outcome_store=injected)
    stable = manifest(tmp_path)
    result = _execute(reopened, cid, sid, before, None, execution_id=SYNTHESIS_ADMISSION_ID)
    assert result["outcome_feedback_status"] == "unavailable" and not result["executed"]
    assert manifest(tmp_path) == stable and len(model.calls) == 1


def _mutate_original_feedback_proof(root, outcome, record_path, checkpoint_path, journal, damage):
    """Mutate writer-generated evidence without touching the original receipt."""
    if damage == "completion":
        for path in (record_path, checkpoint_path):
            obj = json.loads(path.read_text())
            obj["completion_condition"] = "A different fictional completion criterion"
            if path == checkpoint_path:
                obj["content_sha256"] = continuity._checkpoint_content_sha256(obj)
            path.write_text(continuity._json_write_text(obj))
    elif damage == "foreign":
        foreign, *_ = _prepared(root / "foreign", planned=True)
        for suffix in ("", ".bak"):
            dest = outcome.with_suffix(".json" + suffix)
            dest.write_bytes(foreign.outcome_store.path.with_suffix(".json" + suffix).read_bytes())
    elif damage == "missing-proof":
        marker = json.loads(journal.read_text())
        marker.pop("feedback_proof", None)
        journal.write_text(continuity._json_write_text(marker))
    else:
        raw = json.loads(outcome.read_text())
        row = raw["entries"][0]
        row["strategy_context"]["context_complete"] = False
        if damage == "owner":
            row["task_instance_id"] = "not-a-conversation"
        elif damage == "credit":
            row["counts_toward_reliability"] = False
        elif damage == "generation":
            row["generation"] = {"source": "not-valid"}
        outcome.write_text(continuity._json_write_text(raw))


@pytest.mark.parametrize("damage", ["completion", "foreign", "owner", "credit", "generation", "missing-proof"])
def test_original_before_write_feedback_proof(tmp_path, monkeypatch, damage):
    from test_pending_execution_identity_fence import manifest
    store, cid, sid, before, model, done, _ = _interrupted_feedback(
        tmp_path / "target", monkeypatch, planned=True, replace_fault=False)
    journal = _synthesis_journal(store, cid)
    _mutate_original_feedback_proof(tmp_path, store.outcome_store.path,
        store._conv_path(cid), store._checkpoint_path(cid), journal, damage)
    stable = manifest(tmp_path)
    replay = _execute(ConversationStore(store.root), cid, sid, before, None,
                      execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["outcome_feedback_status"] == "unavailable"
    assert replay["receipt"] == done["receipt"] and not replay["executed"] and not replay["advanced"]
    assert journal.exists() and manifest(tmp_path) == stable and len(model.calls) == 1


@pytest.mark.parametrize("damage", ["owner", "credit", "generation", None])
def test_competing_incomplete_writer_row_validation(tmp_path, monkeypatch, damage):
    from test_pending_execution_identity_fence import manifest
    store, cid, sid, before, model, done, sibling = _interrupted_feedback(
        tmp_path, monkeypatch, planned=True, replace_fault=False)
    # Unknown capability has a genuine incomplete context even with valid host credit.
    outcome = store.outcome_store
    outcome.ingest_receipt({"execution_id": "exec_000000000000abcd",
        "capability": "custom.synthetic", "verified": True},
        conversation_id=sibling["conversation_id"],
        evaluation={"met": True, "category": "verified_success"})
    raw = json.loads(outcome.path.read_text())
    row = raw["entries"][-1]
    assert row["strategy_context"]["context_complete"] is False
    if damage == "owner":
        row["task_instance_id"] = "not-a-conversation"
    elif damage == "credit":
        row["counts_toward_reliability"] = False
    elif damage == "generation":
        row["generation"] = {"source": "not-valid"}
    if damage:
        outcome.path.write_text(continuity._json_write_text(raw))
    stable = manifest(tmp_path)
    replay = _execute(ConversationStore(store.root), cid, sid, before, None,
                      execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["outcome_feedback_status"] == ("unavailable" if damage else "recorded")
    assert replay["receipt"] == done["receipt"] and not replay["executed"] and len(model.calls) == 1
    if damage:
        assert manifest(tmp_path) == stable
    else:
        assert json.loads(outcome.path.read_text())["entries"][:-1] == raw["entries"]
