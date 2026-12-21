"""Ordinary contained chat must not publish a draft for a superseded goal."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.conversation_continuity import ConversationStore, ConstraintConflict
from test_chat_constraint_propagation import (
    REAL_LOCAL_REQUEST, ask, circuit, constraints_on_wire,
)
from test_control_panel_restricted_runtime import _auth
from test_conversation_store_containment import snapshot

OLD = "Compare synthetic blue samples"
NEW = "Compare synthetic green samples"
OTHER = "Synthetic unrelated goal"
CONSTRAINTS = ["Use synthetic inputs only"]
QUESTION = "Describe the fictional sample."


def seed(panel, goal=OLD):
    store = panel._conversation_store()
    a = store.create(objective=goal, constraints=CONSTRAINTS)["conversation_id"]
    b = store.create(objective=OTHER)["conversation_id"]
    return store, a, b


def patch_goal(panel, cid, goal=NEW, **changes):
    body = {"objective": goal, **changes}
    response = panel.app.test_client().patch(f"/api/conversations/{cid}",
                                            headers=_auth(panel), json=body)
    assert response.status_code == 200, response.get_json()


@pytest.mark.parametrize("goal", [OLD, ""])
@pytest.mark.parametrize("phase", ["show", "chat", "user_append", "assistant_append", "after_user", "failed_show"])
def test_actual_endpoint_objective_race(circuit, monkeypatch, goal, phase):
    reopen, captured = circuit
    panel = reopen()
    store, a, b = seed(panel, goal)
    b_before = snapshot(store._conv_dir(b))
    edits = []
    def edit():
        assert not edits
        # A separate cooperating request/store on a second thread, including
        # while model inference is already in progress.
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(patch_goal, panel, a).result(timeout=5)
        edits.append(True)
    original = chat.LocalOllama._request
    def interleave(model, method, route, payload=None):
        if route == "/api/show" and phase in {"show", "failed_show"}:
            edit()
            if phase == "failed_show":
                raise chat.ChatBoundaryError("synthetic local model unavailable")
        result = original(model, method, route, payload)
        if route == "/api/chat" and phase == "chat":
            edit()
        return result
    monkeypatch.setattr(chat.LocalOllama, "_request", interleave)
    append = ConversationStore.append_message
    def interleave_append(self, conversation_id, **kwargs):
        if (phase == "user_append" and kwargs["role"] == "user"
                or phase == "assistant_append" and kwargs["role"] == "assistant"):
            edit()
        result = append(self, conversation_id, **kwargs)
        if phase == "after_user" and kwargs["role"] == "user":
            edit()
        return result
    if phase in {"user_append", "assistant_append", "after_user"}:
        monkeypatch.setattr(ConversationStore, "append_message", interleave_append)
    response = ask(panel, a)
    assert edits == [True]
    assert response.status_code == 409, response.get_json()
    body = response.get_json()
    assert body["success"] is False and body["reply"] is None
    assert "objective" in body["error"].lower()
    assert OLD not in body["error"] and NEW not in body["error"]
    assert not body.get("tools_executed") and not body.get("answer_sources")
    assert not body.get("authorization_inherited")
    expected_calls = 0 if phase in {"show", "failed_show"} else 1
    assert len(captured) == expected_calls
    if captured:
        assert captured[0]["continuity"]["objective"] == goal
        constraints_on_wire(captured, CONSTRAINTS)
    persisted = reopen()._conversation_store().get(a)
    assert persisted["objective"] == NEW and persisted["constraints"] == CONSTRAINTS
    assert [m["role"] for m in persisted["messages"]] == (
        ["user"] if phase in {"assistant_append", "after_user"} else [])
    assert snapshot(store._conv_dir(b)) == b_before


def test_real_send_guard_after_connection_setup(circuit, monkeypatch):
    reopen, captured = circuit
    panel = reopen()
    _, a, _ = seed(panel)
    original = chat.LocalOllama._request
    sent = []
    class Response:
        status = 200
        def read(self, cap):
            return json.dumps({"done": True, "model": "fixture-constraints:1",
                               "message": {"content": json.dumps({"answer": "Stale draft"})}}).encode()
    class Connection:
        def __init__(self, *args, **kwargs):
            self.sock = self
        def connect(self):
            patch_goal(panel, a)
        def settimeout(self, _):
            pass
        def request(self, method, route, body, headers):
            sent.append(json.loads(body))
        def getresponse(self):
            return Response()
        def close(self):
            pass
    def transport(model, method, route, payload=None):
        if route == "/api/chat":
            return REAL_LOCAL_REQUEST(model, method, route, payload)
        return original(model, method, route, payload)
    monkeypatch.setattr(chat.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(chat.LocalOllama, "_request", transport)
    response = ask(panel, a)
    assert response.status_code == 409, response.get_json()
    assert not sent and not captured
    assert response.get_json()["reply"] is None
    record = reopen()._conversation_store().get(a)
    assert record["objective"] == NEW and not record["messages"]


@pytest.mark.parametrize("legacy", [False, True])
def test_empty_objective_initializes_from_guarded_user_append(circuit, legacy):
    reopen, captured = circuit
    panel = reopen()
    store, a, b = seed(panel, "")
    if legacy:
        record = store.get(a)
        del record["objective"]
        store._conv_path(a).write_text(json.dumps(record), encoding="utf-8")
    response = ask(panel, a)
    assert response.status_code == 200, response.get_json()
    assert captured[-1]["continuity"]["objective"] == ""
    record = reopen()._conversation_store().get(a)
    assert record["objective"] == QUESTION
    assert [m["role"] for m in record["messages"]] == ["user", "assistant"]
    assert store.get(b)["objective"] == OTHER


@pytest.mark.parametrize("mode", ["unchanged", "title", "other", "before_assembly", "task_update", "first_send", "rollover"])
def test_healthy_objective_controls(circuit, monkeypatch, mode):
    reopen, captured = circuit
    panel = reopen()
    store, a, b = seed(panel)
    original = chat.LocalOllama._request
    def interleave(model, method, route, payload=None):
        if route == "/api/chat":
            if mode == "title":
                response = panel.app.test_client().patch(f"/api/conversations/{a}",
                    headers=_auth(panel), json={"title": "Different synthetic title"})
                assert response.status_code == 200
            elif mode == "other":
                patch_goal(panel, b, NEW)
        return original(model, method, route, payload)
    monkeypatch.setattr(chat.LocalOllama, "_request", interleave)
    if mode == "before_assembly":
        assemble = ConversationStore.assemble_model_context
        def before(self, cid, *args, **kwargs):
            patch_goal(panel, cid)
            return assemble(self, cid, *args, **kwargs)
        monkeypatch.setattr(ConversationStore, "assemble_model_context", before)
    if mode == "rollover":
        monkeypatch.setenv("ELYSIA_CONTEXT_BUDGET_TOKENS", "1300")
        for _ in range(6):
            store.append_message(a, role="user", content="Synthetic note " + "x"*650)
    kwargs = {"task_update": {"objective": NEW, "constraints": CONSTRAINTS}} if mode == "task_update" else {}
    response = ask(panel, None if mode == "first_send" else a, **kwargs)
    assert response.status_code == 200, response.get_json()
    expected = NEW if mode in {"before_assembly", "task_update"} else QUESTION if mode == "first_send" else OLD
    assert captured[-1]["continuity"]["objective"] == expected
    if mode != "first_send":
        constraints_on_wire(captured, CONSTRAINTS)
    assert reopen()._conversation_store().get(response.get_json()["conversation_id"])["objective"] == expected
    if mode == "rollover":
        assert response.get_json()["rolled_over"] is True


@pytest.mark.parametrize("invalid", [None, False, 17, ["bad goal"], {"goal": "bad"}, "x"*801])
def test_invalid_live_objective_refused_without_transport(circuit, invalid):
    reopen, captured = circuit
    panel = reopen()
    store, a, _ = seed(panel)
    record = store.get(a)
    record["objective"] = invalid
    store._conv_path(a).write_text(json.dumps(record), encoding="utf-8")
    before = snapshot(store._conv_dir(a))
    response = ask(panel, a)
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["reply"] is None and not captured
    assert snapshot(store._conv_dir(a)) == before


def test_direct_guards_and_legacy_callers(circuit):
    reopen, _ = circuit
    panel = reopen()
    store, a, _ = seed(panel)
    with store.chat_constraint_guard(a, CONSTRAINTS, expected_objective=OLD):
        pass
    patch_goal(panel, a)
    before = snapshot(store._conv_dir(a))
    @contextmanager
    def never():
        pytest.fail("stale objective reached evidence commit guard")
        yield
    with pytest.raises(ConstraintConflict, match="objective"):
        with store.chat_constraint_guard(a, CONSTRAINTS, expected_objective=OLD):
            pytest.fail("stale objective admitted")
    for role in ("user", "assistant"):
        with pytest.raises(ConstraintConflict, match="objective"):
            store.append_message(a, role=role, content="Stale", expected_constraints=CONSTRAINTS,
                                 expected_objective=OLD, commit_guard=never)
    assert snapshot(store._conv_dir(a)) == before
    # Existing constraints-only and host callers do not gain an objective policy.
    with store.chat_constraint_guard(a, CONSTRAINTS):
        pass
    store.append_message(a, role="user", content="Host note")
    assert store.get(a)["objective"] == NEW
