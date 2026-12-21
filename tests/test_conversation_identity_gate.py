"""Existing record identity admission must precede all conversation mutations."""
import json
from contextlib import contextmanager

import pytest

from project_guardian.contained_startup import build_contained_startup_config
from project_guardian.conversation_continuity import (
    ConstraintConflict, ContinuityError, ConversationStore, StaleTaskEditError,
)
from test_control_panel_restricted_runtime import _auth, _memory, _panel
from test_conversation_store_containment import snapshot


@pytest.fixture
def initialized(tmp_path):
    config = build_contained_startup_config(tmp_path / "contained")
    panel = _panel(_memory(tmp_path / "contained" / "memory.json"), config=config)
    # Initialize companion metadata before inducing a record identity fault.
    panel._restricted_adapter()
    store = panel._conversation_store()
    a = store.create(objective="Synthetic A objective")["conversation_id"]
    b = store.create(objective="Synthetic B objective")["conversation_id"]
    return panel, store, a, b


def corrupt(store, a, b, fault="swap"):
    path = store._conv_path(a)
    if fault == "swap":
        path.write_bytes(store._conv_path(b).read_bytes())
    else:
        record = store.get(a)
        if fault == "missing":
            del record["conversation_id"]
        else:
            record["conversation_id"] = {
                "empty": "", "null": None, "number": 17, "boolean": True,
                "list": [a], "object": {"id": a}, "invalid": "private synthetic identity",
            }[fault]
        path.write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize("fault", ["swap", "missing", "empty", "null", "number",
                                  "boolean", "list", "object", "invalid"])
@pytest.mark.parametrize("operation", ["append", "edit", "task", "checkpoint"])
def test_direct_record_gate(initialized, tmp_path, fault, operation):
    _, store, a, b = initialized
    corrupt(store, a, b, fault)
    before = snapshot(tmp_path)
    with pytest.raises(ContinuityError, match="^conversation identity mismatch$"):
        store.get(a)
    actions = {
        "append": lambda: store.append_message(a, role="user", content="Synthetic A note"),
        "edit": lambda: store.update_task_fields(a, {"title": "Synthetic A update"}),
        "task": lambda: store.commit_operator_task_state(a, expected_revision=0,
                                                        outstanding_steps=["Synthetic A step"]),
        "checkpoint": lambda: store.write_checkpoint(a, reason="operator"),
    }
    # Assert the full storage footprint even on an unexpected successful mutation.
    try:
        with pytest.raises(ContinuityError, match="^conversation identity mismatch$"):
            actions[operation]()
    finally:
        assert snapshot(tmp_path) == before
    assert store.get(b)["objective"] == "Synthetic B objective"


@pytest.mark.parametrize("route", ["patch", "task-state", "checkpoint", "resume",
                                  "chat", "replan", "complete", "bind", "reopen", "execute"])
def test_actual_routes_refuse_swapped_identity(initialized, tmp_path, monkeypatch, route):
    panel, store, a, b = initialized
    from project_guardian import local_memory_chat
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-a:1")
    calls = []
    def unexpected(*args, **kwargs):
        calls.append("unexpected model or calculator")
        raise AssertionError("identity refusal must precede model or tool execution")
    monkeypatch.setattr(local_memory_chat, "LocalOllama", unexpected)
    monkeypatch.setattr(local_memory_chat, "calculate_local", unexpected)
    # Give B a real bound step for the structured mutation cases.
    step = None
    revision = 0
    args = {"painters": 1, "days": 1, "hours_per_day": 2, "hourly_rate_usd": "35"}
    if route in {"complete", "bind", "reopen", "execute"}:
        task = store.commit_operator_task_state(b, expected_revision=0,
                                                outstanding_steps=["Synthetic B step"])
        step = task["conversation"]["task_steps"][0]["step_id"]
        revision = 1
        if route == "execute":
            bound = store.bind_operator_step(b, step_id=step, expected_revision=revision,
                                             capability="calculator.labor", arguments=args)
            revision = bound["checkpoint"]["revision"]
        if route == "reopen":
            completed = store.complete_operator_step(b, step_id=step, expected_revision=revision)
            revision = completed["checkpoint"]["revision"]
    corrupt(store, a, b)
    client, headers = panel.app.test_client(), _auth(panel)
    path = f"/api/conversations/{a}"
    before = snapshot(tmp_path)
    if route == "patch":
        response = client.patch(path, headers=headers, json={"title": "Synthetic A update"})
    elif route == "chat":
        response = client.post("/api/chat", headers=headers, json={
            "conversation_id": a, "message": "Synthetic A note", "use_local_model": True})
    elif route == "replan":
        response = client.post("/api/composition/apply-replan", headers=headers, json={
            "conversation_id": a, "expected_revision": 0, "evaluation": {"met": False},
            "validated": {"ok": True, "steps": [
                {"capability": "calculator.labor", "expected_outcome": "Calculate fictional cost"}]}})
    elif step:
        response = client.post(f"{path}/task-steps/{step}/{route}", headers=headers, json={
            "expected_revision": revision, "capability": "calculator.labor", "arguments": args,
            "authorize_calculator": True, "authorize_record_completion": True,
        })
    else:
        body = {"expected_revision": 0, "outstanding_steps": ["Synthetic A step"]} if route == "task-state" else {}
        response = client.post(f"{path}/{route}", headers=headers, json=body)
    try:
        assert response.status_code in (400, 404), response.get_json()
        body = response.get_json()
        assert body["success"] is False
        assert body["error"] == "conversation identity mismatch"
        assert not body.get("reply") and not body.get("tools_executed")
        assert not calls
    finally:
        assert snapshot(tmp_path) == before


def test_constraint_race_and_commit_guard(initialized, tmp_path):
    _, store, a, b = initialized
    expected = store.get(a)["constraints"]
    corrupt(store, a, b)
    before = snapshot(tmp_path)

    @contextmanager
    def never():
        pytest.fail("commit guard entered for wrong identity")
        yield

    with pytest.raises(ConstraintConflict):
        with store.chat_constraint_guard(a, expected):
            pytest.fail("generation guard admitted wrong identity")
    with pytest.raises(ConstraintConflict):
        store.append_message(a, role="assistant", content="Synthetic response",
                             expected_constraints=expected, commit_guard=never)
    with pytest.raises(ContinuityError, match="^conversation identity mismatch$"):
        store.append_message(a, role="assistant", content="Synthetic response", commit_guard=never)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("fault,error", [("missing", "conversation not found"),
    ("schema", "malformed conversation record"), ("path", "invalid conversation id")])
def test_existing_path_schema_errors(initialized, tmp_path, fault, error):
    _, store, a, _ = initialized
    if fault == "missing":
        store._conv_path(a).unlink()
    elif fault == "schema":
        record = store.get(a)
        record["schema"] = "synthetic.invalid"
        store._conv_path(a).write_text(json.dumps(record), encoding="utf-8")
    else:
        a = "../synthetic"
    before = snapshot(tmp_path)
    for operation in (store.get, lambda cid: store.append_message(cid, role="user", content="Note")):
        with pytest.raises(ContinuityError, match=f"^{error}$"):
            operation(a)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("legacy", [False, True])
def test_healthy_two_conversations_and_reopen(initialized, legacy):
    _, store, a, b = initialized
    original_b = store._conv_path(b).read_bytes()
    if legacy:
        record = store.get(a)
        for key in ("operator_task_state", "task_steps", "last_rollover_utc"):
            record.pop(key)
        store._conv_path(a).write_text(json.dumps(record), encoding="utf-8")
    assert store.get(a)["conversation_id"] == a
    store.append_message(a, role="user", content="Synthetic note")
    store.update_task_fields(a, {"title": "Synthetic title"})
    committed = store.commit_operator_task_state(a, expected_revision=0,
                                                 outstanding_steps=["Synthetic next"])
    assert committed["checkpoint"]["revision"] == 1
    with pytest.raises(StaleTaskEditError):
        store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=["Different"])
    checkpoint = store.write_checkpoint(a, reason="operator", force=True)
    reopened = ConversationStore(store.root)
    assert reopened.get(a)["title"] == "Synthetic title"
    assert reopened.get(a)["messages"][-1]["content"] == "Synthetic note"
    assert reopened.get_checkpoint(a) == checkpoint
    assert reopened._conv_path(b).read_bytes() == original_b
    assert reopened.get(b)["conversation_id"] == b
