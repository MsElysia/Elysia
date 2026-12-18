"""Exercise shared outcome scoring via the contained recommendation callback."""
import json

import pytest

from tests import test_synthesis_recovery as synthesis
from tests import test_verified_calculator_outcome_recovery as calculator
from project_guardian.composition_outcome_feedback import build_strategy_context


SYNTH = "compose.synthesize"
CALC = "calculator.labor"
BAD = '{"draft":"invalid"}'


@pytest.fixture(scope="module")
def panel_type():
    # Reuse the production callback loader and synthetic offline request harness.
    calculator.CalculatorRecovery.setUpClass()
    return calculator.CalculatorRecovery


@pytest.fixture
def panel(panel_type):
    case = panel_type()
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def _recommend(panel, cid, step_id, cap):
    panel.body = {"conversation_id": cid, "step_id": step_id,
                  "expected_revision": panel.store.get(cid)["checkpoint_revision"]}
    result = panel.scope["api_composition_rank_capabilities"]()
    assert result["context_source"] == "selected_bound_step"
    assert result["authorization_granted"] is False
    return next(row for row in result["alternatives"] if row["capability"] == cap)


def _run(panel, replies, *, fail=False):
    phrase = "field notes: reviewed" if fail else "source reviewed"
    store, cid, source, step, state, _ = synthesis._prepared(panel.root, phrase=phrase)
    model = synthesis.ScriptedModel(*replies)
    if fail:
        with pytest.raises(synthesis.ContinuityError, match="synthesize rejected"):
            synthesis._execute(store, cid, step, state, model)
    else:
        assert synthesis._execute(store, cid, step, state, model)["verified"] is True
    panel.reopen()
    return cid, source, step


def test_selected_history_distinguishes_outages_from_damage_and_model_quality(panel):
    offline = RuntimeError("synthetic outage")
    cases = [
        ([synthesis._valid_draft()], False),
        ([offline, synthesis._valid_draft()], False),
        ([BAD, synthesis._valid_draft()], False),
        *[([BAD, BAD], False)] * 3,
        ([BAD, offline], False), ([offline, BAD], False),
        ([BAD, offline], True), ([offline, BAD], True),
        ([offline, offline], False), ([offline, offline], True),
    ]
    for replies, fail in cases:
        cid, source, step = _run(panel, replies, fail=fail)
    store = panel.store.outcome_store
    store.min_attempts, store.min_task_instances = 10, 3
    before = store.path.read_bytes()
    selected = _recommend(panel, cid, step, SYNTH)
    ordinary = store.rank_capabilities([SYNTH], strategy_context=build_strategy_context(SYNTH))[0]
    assert selected["stats"]["excluded_damaged_entries"] == 0
    assert "damaged" not in selected["rationale"]
    for row in (ordinary, selected):
        stats = row["stats"]
        assert row["recommendation_basis"] == "measured_history"
        assert stats["raw_entry_count"] == 12
        assert stats["recovered_output_count"] == 6
        assert stats["failure_count"] == 7
        assert stats["observed_success_rate_numerator"] == 3
        assert stats["observed_success_rate_denominator"] == 10
        assert "3/10" in row["rationale"]
    assert _recommend(panel, cid, source, CALC)["stats"]["verified_success_count"] == 12
    assert store.path.read_bytes() == before


def test_recovered_calculator_credit_preserves_original_schema_and_scoring(panel):
    task = panel.seed()
    with panel.fail_outcome_replace():
        result, status = panel.execute(task)
    assert status == 200 and result["outcome_feedback_status"] == "pending"
    panel.reopen()
    result, status = panel.execute(task, recovery=True)
    assert status == 200 and result["outcome_feedback_status"] == "recorded"
    assert result["executed"] is False
    path = panel.store.outcome_store.path
    raw = json.loads(path.read_bytes())
    entry, = raw["entries"]
    assert "strategy_success" not in entry and "generation" not in entry
    # An unrelated field in an older store must not change a calculator result.
    entry["strategy_success"] = False
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()
    panel.reopen()
    cid, step, _ = task
    assert panel.detail(cid)["calculator_learning_feedback"][step]["status"] == "recorded"
    assert _recommend(panel, cid, step, CALC)["stats"]["verified_success_count"] == 1
    assert panel.store.outcome_store.stats_for(CALC)["verified_success_count"] == 1
    assert path.read_bytes() == before


@pytest.mark.parametrize("fail,damage", [
    (False, {"strategy_success": True}),
    (False, {"generation": {"source": "local_model", "model_attempts": 1, "model_failures": []}}),
    (False, {"counts_toward_reliability": 1}),
    (True, {"strategy_success": True}),
    (True, {"generation": {"source": "host_fallback", "model_attempts": 2, "model_failures": []}}),
    (True, {"generation": {"source": "host_fallback", "model_attempts": 2,
                           "model_failures": ["generation_failed", "generation_failed"]}}),
])
def test_contradictory_synthesis_observations_supply_no_credit(panel, fail, damage):
    cid, _, step = _run(panel, [BAD, BAD], fail=fail)
    path = panel.store.outcome_store.path
    raw = json.loads(path.read_bytes())
    raw["entries"][-1].update(damage)
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()
    panel.reopen()
    selected = _recommend(panel, cid, step, SYNTH)
    assert selected["stats"]["excluded_damaged_entries"] == 1
    assert selected["stats"]["sample_size"] == 0
    assert panel.store.outcome_store.stats_for(SYNTH)["sample_size"] == 0
    assert path.read_bytes() == before


def test_legacy_synthesis_and_new_unattributed_receipts_neither_score_nor_imply_damage(panel):
    cid, _, step = _run(panel, [synthesis._valid_draft()])
    store = panel.store.outcome_store
    raw = json.loads(store.path.read_bytes())
    for field in ("generation", "strategy_success"):
        del raw["entries"][-1][field]
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    store.ingest_receipt({"execution_id": "exec_1111222233334444", "verified": True,
                          "capability": SYNTH}, conversation_id=cid)
    before = store.path.read_bytes()
    panel.reopen()
    stats = _recommend(panel, cid, step, SYNTH)["stats"]
    assert stats["sample_size"] == 0
    assert stats["unattributed_success_count"] == 2
    assert stats["excluded_damaged_entries"] == 0
    assert store.path.read_bytes() == before


def test_duplicate_receipt_cannot_promote_synthesis_to_measured_history(panel):
    for i in range(9):
        cid, _, step = _run(panel, [BAD, BAD] if i else [synthesis._valid_draft()])
    store = panel.store.outcome_store
    store.min_attempts, store.min_task_instances = 10, 3
    raw = json.loads(store.path.read_bytes())
    raw["entries"].append(next(e for e in raw["entries"] if e["capability"] == SYNTH))
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    before = store.path.read_bytes()
    for row in (_recommend(panel, cid, step, SYNTH),
                store.rank_capabilities([SYNTH], strategy_context=build_strategy_context(SYNTH))[0]):
        assert row["recommendation_basis"] == "current_suitability"
        assert row["stats"]["sample_size"] == 8
        assert row["stats"]["verified_success_count"] == 0
    assert store.path.read_bytes() == before
