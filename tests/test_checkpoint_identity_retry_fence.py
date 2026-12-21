"""Reject foreign decoded predecessor checkpoints before retry or mutation."""
import json
from pathlib import Path

import pytest

from project_guardian.conversation_continuity import (
    ContinuityError, StaleTaskEditError, SynthesisAttemptError,
)
from test_conversation_identity_gate import initialized
from test_conversation_store_containment import snapshot
from test_control_panel_restricted_runtime import _auth

STEPS = ["Shared synthetic step"]
MARKER = "Synthetic B private marker"
ARGS = {"hourly_rate_usd": "35", "painters": 1, "days": 1, "hours_per_day": 2}
PLAN = {"ok": True, "steps": [
    {"capability": "calculator.labor", "expected_outcome": "Calculate fictional cost"}]}
EVALUATION = {"met": False, "category": "insufficient_evidence"}


def seed(store, a, b, operation, fault):
    store.update_task_fields(b, {"objective": MARKER})
    saved = store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=STEPS)
    step = saved["conversation"]["task_steps"][0]["step_id"]
    store.commit_operator_task_state(b, expected_revision=0, outstanding_steps=STEPS)
    revision = 1
    if operation in ("execute", "execute-route"):
        bound = store.bind_operator_step(a, step_id=step, expected_revision=1,
                                         capability="calculator.labor", arguments=ARGS)
        revision = bound["checkpoint"]["revision"]
        bstep = store.get(b)["task_steps"][0]["step_id"]
        store.bind_operator_step(b, step_id=bstep, expected_revision=1,
                                 capability="calculator.labor", arguments=ARGS)
    if fault == "foreign-later":
        store.write_checkpoint(b, reason="operator", force=True)
    path = store._checkpoint_path(a)
    if fault.startswith("foreign"):
        path.write_bytes(store._checkpoint_path(b).read_bytes())
    else:
        previous = store.get_checkpoint(a)
        if fault == "missing-id":
            del previous["conversation_id"]
        elif fault == "schema":
            previous["schema"] = "synthetic.invalid"
        elif fault == "nonobject":
            previous = [previous]
        elif fault == "decoded-null":
            previous = None
        else:
            previous["conversation_id"] = {"null-id": None, "number-id": 42,
                                            "empty-id": "", "invalid-id": "synthetic-other"}[fault]
        path.write_text(json.dumps(previous), encoding="utf-8")
    return step, revision


def sentinel(monkeypatch):
    from project_guardian import local_memory_chat
    calls = []
    def forbidden(*args, **kwargs):
        calls.append("model or tool")
        raise AssertionError("predecessor admission must precede model or tool")
    monkeypatch.setattr(local_memory_chat, "LocalOllama", forbidden)
    monkeypatch.setattr(local_memory_chat, "calculate_local", forbidden)
    return calls


@pytest.mark.parametrize("operation", ["retry", "edit", "replan", "complete", "execute",
                                      "checkpoint", "force"])
@pytest.mark.parametrize("fault", ["foreign", "foreign-later", "missing-id", "null-id",
                                    "number-id", "empty-id", "invalid-id", "schema",
                                    "nonobject", "decoded-null"])
def test_direct_predecessor_gate(initialized, tmp_path, monkeypatch, operation, fault):
    _, store, a, b = initialized
    step, revision = seed(store, a, b, operation, fault)
    calls = sentinel(monkeypatch)
    before = snapshot(tmp_path)
    error = "malformed checkpoint" if fault in {"schema", "nonobject", "decoded-null"} else "checkpoint identity mismatch"
    actions = {
        "retry": lambda: store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=STEPS),
        "edit": lambda: store.commit_operator_task_state(a, expected_revision=revision, outstanding_steps=["New synthetic step"]),
        "replan": lambda: store.apply_validated_replan(a, expected_revision=revision, validated_plan=PLAN, evaluation=EVALUATION),
        "complete": lambda: store.complete_operator_step(a, expected_revision=revision, step_id=step),
        "execute": lambda: store.execute_verified_bound_step(a, expected_revision=revision, step_id=step,
                                                              authorize_calculator=True, authorize_record_completion=True),
        "checkpoint": lambda: store.write_checkpoint(a, reason="operator"),
        "force": lambda: store.write_checkpoint(a, reason="operator", force=True),
    }
    with pytest.raises(ContinuityError, match=f"^{error}$"):
        store.get_checkpoint(a)
    try:
        with pytest.raises(ContinuityError, match=f"^{error}$"):
            actions[operation]()
    finally:
        assert not calls
        assert snapshot(tmp_path) == before


@pytest.mark.parametrize("operation", ["retry", "edit", "checkpoint", "replan", "complete", "execute-route", "resume", "chat"])
def test_contained_routes_refuse_transplanted_checkpoint(initialized, tmp_path, monkeypatch, operation):
    panel, store, a, b = initialized
    step, revision = seed(store, a, b, operation, "foreign")
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-a:1")
    calls = sentinel(monkeypatch) if operation != "chat" else []
    # Chat constructs a model wrapper before reading continuity, but must
    # not invoke generation; use its inert transport failure sentinel.
    if operation == "chat":
        from project_guardian import local_memory_chat
        def forbidden(*args, **kwargs):
            calls.append("transport")
            raise AssertionError("unexpected transport")
        monkeypatch.setattr(local_memory_chat.LocalOllama, "_request", forbidden, raising=False)
    client, headers = panel.app.test_client(), _auth(panel)
    path = f"/api/conversations/{a}"
    routes = {
        "retry": (path + "/task-state", {"expected_revision": 0, "outstanding_steps": STEPS}),
        "edit": (path + "/task-state", {"expected_revision": revision, "outstanding_steps": ["New synthetic step"]}),
        "checkpoint": (path + "/checkpoint", {}),
        "replan": ("/api/composition/apply-replan", {"conversation_id": a, "expected_revision": revision,
                                                    "validated": PLAN, "evaluation": EVALUATION}),
        "complete": (f"{path}/task-steps/{step}/complete", {"expected_revision": revision}),
        "execute-route": (f"{path}/task-steps/{step}/execute", {"expected_revision": revision,
                          "authorize_calculator": True, "authorize_record_completion": True}),
        "resume": (path + "/resume", {}),
        "chat": ("/api/chat", {"conversation_id": a, "message": "Synthetic question", "use_local_model": True}),
    }
    url, data = routes[operation]
    before = snapshot(tmp_path)
    response = client.post(url, headers=headers, json=data)
    try:
        assert response.status_code in (400, 404), response.get_json()
        body = response.get_json()
        assert body["success"] is False and body["error"] == "checkpoint identity mismatch"
        assert MARKER not in response.get_data(as_text=True)
        assert not body.get("reply") and not body.get("tools_executed")
    finally:
        assert not calls
        assert snapshot(tmp_path) == before


@pytest.mark.parametrize("fault", ["absent", "bad-json", "unreadable"])
@pytest.mark.parametrize("operation", ["edit", "checkpoint"])
def test_historical_unavailable_predecessor_recovery(initialized, monkeypatch, fault, operation):
    _, store, a, _ = initialized
    store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=STEPS)
    path = store._checkpoint_path(a)
    if fault == "absent":
        path.unlink()
    elif fault == "bad-json":
        path.write_text("{broken", encoding="utf-8")
    original = Path.read_text
    attempts = []
    def unreadable_once(self, *args, **kwargs):
        if self == path and not attempts:
            attempts.append(True)
            raise OSError("synthetic predecessor read error")
        return original(self, *args, **kwargs)
    if fault == "unreadable":
        monkeypatch.setattr(Path, "read_text", unreadable_once)
    if operation == "edit":
        result = store.commit_operator_task_state(a, expected_revision=1, outstanding_steps=["New synthetic step"])
        assert result["saved"] and result["checkpoint"]["revision"] == 2
    else:
        assert store.write_checkpoint(a, reason="operator", force=True)["revision"] == 2
    assert store.get_checkpoint(a)["conversation_id"] == a


def test_healthy_retry_and_new_edit(initialized, tmp_path):
    _, store, a, b = initialized
    for cid in (a, b):
        store.commit_operator_task_state(cid, expected_revision=0, outstanding_steps=STEPS)
    before = snapshot(tmp_path)
    retry = store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=STEPS)
    assert retry["saved"] and retry["idempotent"] and retry["checkpoint"]["conversation_id"] == a
    assert snapshot(tmp_path) == before
    with pytest.raises(StaleTaskEditError):
        store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=["Different"])
    assert snapshot(tmp_path) == before
    result = store.commit_operator_task_state(a, expected_revision=1, outstanding_steps=["New"])
    assert result["saved"] and not result["idempotent"]
    assert store.get_checkpoint(a)["conversation_id"] == a
    cp = store.write_checkpoint(a, reason="operator")
    assert store.write_checkpoint(a, reason="operator") == cp
    assert store.get_checkpoint(b)["revision"] == 1


def test_failure_preparation_does_not_merge_midflight_foreign_checkpoint(initialized):
    _, store, a, b = initialized
    seed(store, a, b, "edit", "foreign")
    path = store._checkpoint_path(a)
    foreign = path.read_bytes()
    # Simulate the existing post-execution failure recording path after an
    # out-of-band replacement. Keep its record-first failure semantics.
    with store._lock:
        record = store._load_unlocked(a)
        record["title"] = "Synthetic failed attempt"
        with pytest.raises(SynthesisAttemptError) as result:
            store._persist_step_failure_unlocked(record, execution_id="exec_" + "a" * 16,
                                                  generation={"model_attempts": 1})
    assert result.value.recorded and not result.value.checkpoint_saved
    assert path.read_bytes() == foreign
    assert store.get(a)["title"] == "Synthetic failed attempt"
