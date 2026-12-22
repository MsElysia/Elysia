"""Persisted step semantics are independent of the checkpoint content hash."""
import copy
import json

import pytest

from project_guardian import conversation_continuity as cc
from project_guardian import local_memory_chat
from test_conversation_identity_gate import initialized
from test_conversation_store_containment import snapshot
from test_control_panel_restricted_runtime import _auth

GOAL = "Synthetic A objective"


def malformed(rows, fault):
    rows = copy.deepcopy(rows)
    first = rows[0]
    if fault == "null-row":
        return [None]
    if fault == "number-row":
        return [42]
    if fault == "non-list":
        return {"step": first}
    if fault == "null-list":
        return None
    if fault == "id":
        first["step_id"] = "bad"
    elif fault == "duplicate-id":
        rows.append(copy.deepcopy(first))
        rows[-1]["order"] = len(rows) - 1
    elif fault == "description":
        first["description"] = " "
    elif fault == "status":
        first["status"] = "unknown"
    elif fault == "order":
        first["order"] = False
    elif fault == "wrong-order":
        first["order"] = 3
    elif fault == "revision":
        first.update(status="completed", completed_at_revision=True,
                     completion_source="operator", completed_utc="2026-01-01T00:00:00Z")
    elif fault == "completion":
        first["completed_utc"] = "2026-01-01T00:00:00Z"
    elif fault == "execution":
        first["execution_status"] = 0
    elif fault == "verification":
        first["verification_status"] = []
    elif fault == "arguments":
        first["arguments"] = []
    elif fault == "reference":
        first["result_reference"] = True
    elif fault == "history":
        first["execution_history"] = [None]
    elif fault == "history-limit":
        first["execution_history"] = [{}] * 13
    elif fault == "capability":
        first["capability"] = "unknown"
    elif fault == "unknown-row-field":
        first["unrecognized_semantics"] = True
    elif fault == "dangling":
        first.update(planned_capability="calculator.labor",
                     prerequisite_step_ids=["step_999999999999"])
    elif fault == "self":
        first.update(planned_capability="calculator.labor", prerequisite_step_ids=[first["step_id"]])
    elif fault == "duplicate-dependency":
        first.update(planned_capability="calculator.labor",
                     prerequisite_step_ids=[rows[1]["step_id"]] * 2)
    elif fault == "cycle":
        first.update(planned_capability="calculator.labor", prerequisite_step_ids=[rows[1]["step_id"]])
        rows[1].update(planned_capability="calculator.labor", prerequisite_step_ids=[first["step_id"]])
    elif fault == "mismatch-capability":
        first.update(capability="local.documents.search", planned_capability="calculator.labor",
                     prerequisite_step_ids=[])
    elif fault == "half-plan":
        first["planned_capability"] = "calculator.labor"
    elif fault == "limit":
        return [{**first, "step_id": "step_%012x" % i, "order": i} for i in range(41)]
    return rows


FAULTS = ["null-row", "number-row", "non-list", "null-list", "id", "duplicate-id",
          "description", "status", "order", "wrong-order", "revision", "completion",
          "execution", "verification", "arguments", "reference", "history", "history-limit",
          "capability", "unknown-row-field", "dangling", "self", "duplicate-dependency", "cycle",
          "mismatch-capability", "half-plan", "limit"]


def seed(store, cid):
    return store.commit_operator_task_state(cid, expected_revision=0,
                                            outstanding_steps=["Inspect synthetic quote", "Record result"])


def rewrite(store, cid, record=None, checkpoint=None):
    if record is not None:
        store._conv_path(cid).write_text(json.dumps(record), encoding="utf-8")
    if checkpoint is not None:
        checkpoint["content_sha256"] = cc._checkpoint_content_sha256(checkpoint)
        store._checkpoint_path(cid).write_text(json.dumps(checkpoint), encoding="utf-8")


@pytest.mark.parametrize("fault", FAULTS)
def test_committed_checkpoint_refusal(initialized, tmp_path, fault):
    _, store, cid, _ = initialized
    saved = seed(store, cid)
    cp = saved["checkpoint"]
    cp["task_steps"] = malformed(cp["task_steps"], fault)
    rewrite(store, cid, checkpoint=cp)
    before = snapshot(tmp_path)
    try:
        with pytest.raises(cc.ContinuityError):
            store.get_checkpoint(cid)
        with pytest.raises(cc.ContinuityError):
            store.write_checkpoint(cid, reason="operator", force=True)
    finally:
        assert snapshot(tmp_path) == before


@pytest.mark.parametrize("fault", ["null-row", "number-row", "id", "dangling", "order", "history"])
@pytest.mark.parametrize("revision", [0, 1])
def test_actual_review_refuses_invalid_record(initialized, tmp_path, monkeypatch, fault, revision):
    panel, store, cid, _ = initialized
    saved = seed(store, cid)
    rows = malformed(saved["checkpoint"]["task_steps"], fault)
    if revision == 0:
        # A genuine revision-zero record, with only its structured step field damaged.
        cid = store.create(objective=GOAL)["conversation_id"]
    record = store.get(cid)
    record["task_steps"] = rows
    cp = saved["checkpoint"] if revision else None
    if cp is not None:
        cp["task_steps"] = rows
    rewrite(store, cid, record, cp)
    calls = []
    def inert(model, method, route, payload=None):
        calls.append(route)
        if route == "/api/tags":
            return {"models": [{"name":model.model}]}
        if route == "/api/show":
            return {"model_info":{"general.architecture":"fixture"}}
        return {"done":True, "model":model.model, "message":{"content":json.dumps({
            "objective":GOAL,"steps":[{"capability":"calculator.labor","expected_outcome":"Calculate"}]})}}
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    monkeypatch.setattr(local_memory_chat.LocalOllama, "_request", inert)
    before = snapshot(tmp_path)
    response = panel.app.test_client().post("/api/composition/propose", headers=_auth(panel),
        json={"conversation_id":cid,"goal":GOAL,"constraints":[],"completion_condition":"",
              "expected_revision":revision,"preview_review_prompts":True})
    assert snapshot(tmp_path) == before
    assert response.status_code == 409 and not calls


def test_matching_writer_roundtrips_and_legacy_absence(initialized):
    _, store, cid, _ = initialized
    legacy = store.get(cid)
    legacy.pop("task_steps")
    rewrite(store, cid, record=legacy)
    assert "task_steps" not in store.get(cid)
    checkpoint = store.write_checkpoint(cid, reason="operator")
    assert checkpoint["task_steps"] == []
    saved = store.commit_operator_task_state(cid, expected_revision=1,
                                            outstanding_steps=["Check", "Calculate"])
    sid = saved["conversation"]["task_steps"][0]["step_id"]
    completed = store.complete_operator_step(cid, step_id=sid, expected_revision=2)
    assert completed["checkpoint"]["task_steps"] == store.get(cid)["task_steps"]
    assert store.get_checkpoint(cid)["task_steps"][0]["status"] == "completed"
    reopened = store.reopen_operator_step(cid, step_id=sid, expected_revision=3)
    assert reopened["checkpoint"]["task_steps"] == store.get(cid)["task_steps"]


@pytest.mark.parametrize("location", ["record", "checkpoint"])
def test_refusal_before_authorized_worker(initialized, tmp_path, monkeypatch, location):
    _, store, cid, _ = initialized
    saved = seed(store, cid)
    sid = saved["conversation"]["task_steps"][0]["step_id"]
    bound = store.bind_operator_step(cid, step_id=sid, expected_revision=1,
        capability="calculator.labor", arguments={"painters":1,"days":1,"hours_per_day":2,
                                                  "hourly_rate_usd":"35"})
    document = copy.deepcopy(bound["conversation" if location == "record" else "checkpoint"])
    document["task_steps"].append(None)
    rewrite(store, cid, **{location:document})
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("invalid step state reached a worker")
    monkeypatch.setattr(local_memory_chat, "calculate_local", forbidden)
    before = snapshot(tmp_path)
    try:
        with pytest.raises(cc.ContinuityError):
            store.execute_verified_bound_step(cid, step_id=sid, expected_revision=2,
                authorize_calculator=True, authorize_record_completion=True)
    finally:
        assert snapshot(tmp_path) == before and not calls


def test_readback_semantic_refusal_preserves_predecessor(initialized, tmp_path, monkeypatch):
    _, store, cid, _ = initialized
    seed(store, cid)
    path = store._checkpoint_path(cid)
    before = snapshot(tmp_path)
    atomic = cc._atomic_write_json
    written = []
    def corrupt_once(destination, payload):
        if destination == path and not written:
            written.append(True)
            payload = copy.deepcopy(payload)
            payload["task_steps"] = [None]
            payload["content_sha256"] = cc._checkpoint_content_sha256(payload)
            assert payload["content_sha256"] == cc._checkpoint_content_sha256(payload)
        return atomic(destination, payload)
    monkeypatch.setattr(cc, "_atomic_write_json", corrupt_once)
    with pytest.raises(cc.ContinuityError, match="checkpoint readback mismatch"):
        store.write_checkpoint(cid, reason="operator", force=True)
    assert written and snapshot(tmp_path) == before


def test_valid_but_different_steps_reject_review(initialized, tmp_path, monkeypatch):
    panel, store, cid, _ = initialized
    saved = seed(store, cid)
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    calls = []
    def inert(model, method, route, payload=None):
        calls.append(route)
        if route == "/api/tags":
            return {"models":[{"name":model.model}]}
        if route == "/api/show":
            return {"model_info":{"general.architecture":"fixture"}}
        return {"done":True,"model":model.model,"message":{"content":json.dumps({
            "objective":GOAL,"steps":[{"capability":"calculator.labor","expected_outcome":"Calculate"}]})}}
    monkeypatch.setattr(local_memory_chat.LocalOllama, "_request", inert)
    def ask():
        return panel.app.test_client().post("/api/composition/propose", headers=_auth(panel),
            json={"conversation_id":cid,"goal":GOAL,"constraints":[],"completion_condition":"",
                  "expected_revision":1,"preview_review_prompts":True})
    assert ask().status_code == 200 and calls.count("/api/chat") == 1
    calls.clear()
    cp = copy.deepcopy(saved["checkpoint"])
    cp["task_steps"][0]["description"] = "Different valid task"
    rewrite(store, cid, checkpoint=cp)
    before = snapshot(tmp_path)
    assert ask().status_code == 409 and not calls
    assert snapshot(tmp_path) == before


def test_committed_checkpoint_missing_steps_is_not_legacy_record_absence(initialized, tmp_path):
    _, store, cid, _ = initialized
    cp = seed(store, cid)["checkpoint"]
    cp.pop("task_steps")
    rewrite(store, cid, checkpoint=cp)
    before = snapshot(tmp_path)
    with pytest.raises(cc.ContinuityError):
        store.get_checkpoint(cid)
    with pytest.raises(cc.ContinuityError):
        store.write_checkpoint(cid, reason="rollover", force=True)
    assert snapshot(tmp_path) == before
