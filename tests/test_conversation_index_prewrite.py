"""Prospective index preparation before ordinary writes; execution evidence is different."""
import json
from pathlib import Path

import pytest

from project_guardian.conversation_continuity import (
    ConversationStore, ContinuityError, MAX_MESSAGES_RETAINED, SynthesisAttemptError,
)
from test_conversation_identity_gate import initialized
from test_conversation_store_containment import snapshot
from test_control_panel_restricted_runtime import _auth
from test_chat_constraint_propagation import ask, circuit
from test_chat_task_update_checkpoint_admission import forbid_transport

ERROR = "conversation index unavailable for update"
ARGS = {"painters": 1, "days": 1, "hours_per_day": 2, "hourly_rate_usd": "35"}


def damage(store, monkeypatch, fault):
    path = store._index_path()
    healthy = path.read_bytes()
    if fault == "read":
        original = Path.read_text
        def read(self, *args, **kwargs):
            if self == path:
                raise OSError("private synthetic path marker")
            return original(self, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", read)
    else:
        path.write_bytes({"json": b"{private synthetic marker", "unicode": b"\xff",
                          "nonobject": b"[]", "rows": b'{"conversations":42}'}[fault])
    return healthy


@pytest.mark.parametrize("fault", ["json", "unicode", "nonobject", "rows", "read"])
@pytest.mark.parametrize("operation", ["create", "patch", "task", "checkpoint", "append"])
def test_normal_direct_refusal(initialized, tmp_path, monkeypatch, fault, operation):
    _, store, a, b = initialized
    actions = {
        "create": lambda: store.create(title="Synthetic C"),
        "patch": lambda: store.update_task_fields(a, {"title": "Changed"}),
        "task": lambda: store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=["Step"]),
        "checkpoint": lambda: store.write_checkpoint(a, reason="operator"),
        "append": lambda: store.append_message(a, role="user", content="Synthetic note"),
    }
    damage(store, monkeypatch, fault)
    before = snapshot(tmp_path)
    try:
        with pytest.raises(ContinuityError, match=ERROR):
            actions[operation]()
    finally:
        assert snapshot(tmp_path) == before


@pytest.mark.parametrize("route", ["create", "patch", "task-state", "checkpoint", "chat-update", "chat"])
def test_authenticated_refusal(initialized, tmp_path, monkeypatch, route):
    panel, store, a, _ = initialized
    calls = forbid_transport(monkeypatch)
    damage(store, monkeypatch, "json")
    before = snapshot(tmp_path)
    client, headers = panel.app.test_client(), _auth(panel)
    base = f"/api/conversations/{a}"
    try:
        if route == "create":
            response = client.post("/api/conversations", headers=headers, json={"title": "C"})
        elif route == "patch":
            response = client.patch(base, headers=headers, json={"title": "Changed"})
        elif route.startswith("chat"):
            response = ask(panel, a, **({"task_update": {"title": "Changed"}} if route == "chat-update" else {}))
        else:
            response = client.post(base + "/" + route, headers=headers, json={
                "expected_revision": 0, "outstanding_steps": ["Step"]} if route == "task-state" else {})
        assert response.status_code in (400, 404), response.get_data(as_text=True)
        body = response.get_json()
        assert body["success"] is False and not body.get("saved") and not body.get("reply")
        assert "private synthetic" not in response.get_data(as_text=True)
    finally:
        assert snapshot(tmp_path) == before
        assert not calls


def test_retention_refusal_retry(initialized, tmp_path, monkeypatch):
    _, store, a, _ = initialized
    for i in range(MAX_MESSAGES_RETAINED):
        store.append_message(a, role="user", content=f"Synthetic {i}")
    first = store.get(a)["messages"][0]
    healthy = damage(store, monkeypatch, "json")
    before = snapshot(tmp_path)
    for _ in range(2):
        try:
            with pytest.raises(ContinuityError, match=ERROR):
                store.append_message(a, role="user", content="New note")
        finally:
            assert snapshot(tmp_path) == before
    store._index_path().write_bytes(healthy)
    reopened = ConversationStore(store.root)
    reopened.append_message(a, role="user", content="New note")
    rows = (reopened._conv_dir(a) / "messages_archive.jsonl").read_text().splitlines()
    assert [json.loads(row) for row in rows] == [first]
    assert len(reopened.get(a)["messages"]) == MAX_MESSAGES_RETAINED
    assert reopened.get(a)["messages"][-1]["content"] == "New note"


@pytest.mark.parametrize("operation", ["bind", "complete", "reopen", "replan", "rollover", "shutdown"])
def test_other_normal_writers(initialized, tmp_path, monkeypatch, operation):
    _, store, a, _ = initialized
    state = store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=["Step"])["conversation"]
    sid = state["task_steps"][0]["step_id"]
    if operation == "reopen":
        state = store.complete_operator_step(a, step_id=sid, expected_revision=1)["conversation"]
    if operation in ("rollover", "shutdown"):
        store.append_message(a, role="user", content="New note")
    rev = state["checkpoint_revision"]
    actions = {
        "bind": lambda: store.bind_operator_step(a, step_id=sid, expected_revision=rev, capability="calculator.labor", arguments=ARGS),
        "complete": lambda: store.complete_operator_step(a, step_id=sid, expected_revision=rev),
        "reopen": lambda: store.reopen_operator_step(a, step_id=sid, expected_revision=rev),
        "replan": lambda: store.apply_validated_replan(a, expected_revision=rev, evaluation={"met": False}, validated_plan={
            "ok": True, "steps": [{"capability": "calculator.labor", "expected_outcome": "Calculate sample"}]}),
        "rollover": lambda: store.write_checkpoint(a, reason="rollover"),
        "shutdown": lambda: store.shutdown_checkpoint_if_dirty(a),
    }
    damage(store, monkeypatch, "json")
    before = snapshot(tmp_path)
    try:
        with pytest.raises(ContinuityError, match=ERROR):
            actions[operation]()
    finally:
        assert snapshot(tmp_path) == before


def test_legacy_and_idempotent(initialized, tmp_path, monkeypatch):
    _, store, a, b = initialized
    index = {"legacy_metadata": {"flag": 3}, "conversations": [
        {"conversation_id": b, "foreign_field": "kept"}, {"conversation_id": a, "other": "keep"},
        None, *[{"conversation_id": f"legacy-{i}", "unknown": i} for i in range(110)]]}
    store._index_path().write_text(json.dumps(index))
    result = store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=["Step"])
    current = json.loads(store._index_path().read_text())
    assert len(current["conversations"]) == 100 and current["legacy_metadata"] == index["legacy_metadata"]
    assert current["conversations"][0]["other"] == "keep"
    assert current["conversations"][0]["checkpoint_revision"] == 1
    assert current["conversations"][1] == index["conversations"][0]
    checkpoint = store.write_checkpoint(a, reason="operator")
    damage(store, monkeypatch, "json")
    before = snapshot(tmp_path)
    assert store.write_checkpoint(a, reason="operator") == checkpoint
    assert store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=["Step"])["idempotent"]
    assert snapshot(tmp_path) == before


def test_post_execution_calculator_receipt_retained(initialized, tmp_path, monkeypatch):
    _, store, a, b = initialized
    state = store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=["Step"])["conversation"]
    sid = state["task_steps"][0]["step_id"]
    store.bind_operator_step(a, step_id=sid, expected_revision=1, capability="calculator.labor", arguments=ARGS)
    other = snapshot(store._conv_dir(b))
    damage(store, monkeypatch, "json")
    index = store._index_path().read_bytes()
    with pytest.raises(ContinuityError, match="recoverable execution_id="):
        store.execute_verified_bound_step(a, step_id=sid, expected_revision=2,
            authorize_calculator=True, authorize_record_completion=True, execution_id="exec_0000000000000101")
    reopened = ConversationStore(store.root)
    step = reopened.get(a)["task_steps"][0]
    assert step["status"] == "completed" and step["verification_status"] == "verified"
    checkpoint = reopened.get_checkpoint(a)
    assert checkpoint["last_execution_receipt"]["execution_id"] == "exec_0000000000000101"
    assert (reopened._conv_dir(a) / "exec_0000000000000101.pending.json").is_file()
    assert snapshot(store._conv_dir(b)) == other and store._index_path().read_bytes() == index


def test_post_execution_failure_record_retained(tmp_path, monkeypatch):
    from test_synthesis_recovery import _prepared, _execute, ScriptedModel
    store, cid, _, sid, state, other = _prepared(tmp_path, phrase="field notes: reviewed")
    damage(store, monkeypatch, "json")
    model = ScriptedModel('{"draft":"bad"}', '{"draft":"still bad"}')
    with pytest.raises(SynthesisAttemptError) as caught:
        _execute(store, cid, sid, state, model, execution_id="exec_0000000000000102")
    error = caught.value
    assert error.recorded and error.checkpoint_saved and not error.index_saved and len(model.calls) == 2
    reopened = ConversationStore(store.root)
    step = next(s for s in reopened.get(cid)["task_steps"] if s["step_id"] == sid)
    assert step["status"] == "pending" and step["execution_status"] == "failed"
    assert reopened.get_checkpoint(cid)["task_steps"] == reopened.get(cid)["task_steps"]


def test_record_serialization_refusal_before_archive(initialized, tmp_path, monkeypatch):
    _, store, a, _ = initialized
    for i in range(MAX_MESSAGES_RETAINED):
        store.append_message(a, role="user", content=f"Note {i}")
    # Message admission now rejects non-string kind before serialization.
    # Preserve this independent preparation-boundary regression by injecting
    # a deterministic encoder refusal for the otherwise valid record.
    original = json.dumps
    def dumps(value, *args, **kwargs):
        if isinstance(value, dict) and value.get("schema") == "elysia.conversation.v1":
            raise TypeError("synthetic record encoding fault")
        return original(value, *args, **kwargs)
    monkeypatch.setattr(json, "dumps", dumps)
    before = snapshot(tmp_path)
    try:
        with pytest.raises(ContinuityError, match="conversation payload could not be prepared"):
            store.append_message(a, role="assistant", content="Valid message")
    finally:
        assert snapshot(tmp_path) == before


@pytest.mark.parametrize("operation", ["create", "patch", "task", "checkpoint", "append"])
def test_index_serialization_refusal(initialized, tmp_path, monkeypatch, operation):
    _, store, a, _ = initialized
    original = json.dumps
    def dumps(value, *args, **kwargs):
        if isinstance(value, dict) and value.get("schema") == "elysia.conversation-index.v1":
            raise TypeError("synthetic private encoding fault")
        return original(value, *args, **kwargs)
    monkeypatch.setattr(json, "dumps", dumps)
    before = snapshot(tmp_path)
    actions = {
        "create": lambda: store.create(),
        "patch": lambda: store.update_task_fields(a, {"title": "Changed"}),
        "task": lambda: store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=["Step"]),
        "checkpoint": lambda: store.write_checkpoint(a, reason="operator"),
        "append": lambda: store.append_message(a, role="user", content="Note"),
    }
    try:
        with pytest.raises(ContinuityError, match=ERROR):
            actions[operation]()
    finally:
        assert snapshot(tmp_path) == before


def test_index_read_once_before_writes(initialized, monkeypatch):
    _, store, a, _ = initialized
    from project_guardian import conversation_continuity as continuity
    real_read, real_write = Path.read_text, continuity._atomic_write_json
    path = store._index_path()
    events = []
    def read(self, *args, **kwargs):
        if self == path:
            events.append("read-index")
        return real_read(self, *args, **kwargs)
    def write(destination, value):
        events.append(destination.name)
        return real_write(destination, value)
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(continuity, "_atomic_write_json", write)
    result = store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=["Step"])
    assert events == ["read-index", "checkpoint.json", "conversation.json", "index.json", "read-index"]
    index = json.loads(path.read_text())
    row = index["conversations"][0]
    assert row["updated_utc"] == result["conversation"]["updated_utc"]
    assert row["checkpoint_revision"] == result["checkpoint"]["revision"]


def test_chat_index_corrupted_after_inference(tmp_path, monkeypatch, circuit):
    from project_guardian import local_memory_chat as chat
    reopen, captured = circuit
    panel = reopen()
    store = panel._conversation_store()
    a = store.create(objective="Synthetic question")["conversation_id"]
    store.create(objective="Synthetic other")
    original = chat.LocalOllama._request
    before = []
    def send(self, method, route, payload=None):
        result = original(self, method, route, payload)
        if route == "/api/chat":
            damage(store, monkeypatch, "json")
            before.append(snapshot(tmp_path))
        return result
    monkeypatch.setattr(chat.LocalOllama, "_request", send)
    response = ask(panel, a)
    assert len(before) == 1 and len(captured) == 1
    assert response.status_code == 503 and response.get_json()["success"] is False
    assert not response.get_json()["reply"] and not response.get_json()["conversation_saved"]
    assert snapshot(tmp_path) == before[0]
