"""An ordinary chat draft must not repeat superseded durable task progress."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.conversation_continuity import ConversationStore, ConstraintConflict
from test_chat_constraint_propagation import REAL_LOCAL_REQUEST, ask, circuit, constraints_on_wire
from test_chat_objective_freshness import seed, OLD, CONSTRAINTS, patch_goal
from test_control_panel_restricted_runtime import _auth
from test_conversation_store_containment import snapshot

STEPS = ["Inspect synthetic blue sample", "Record synthetic finding"]
NEW = "Review synthetic green sample"


def save_state(panel, cid, *, revision, **fields):
    response = panel.app.test_client().post(f"/api/conversations/{cid}/task-state",
        headers=_auth(panel), json={"expected_revision": revision, **fields})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["conversation"]


def setup(panel, kind):
    store, a, b = seed(panel)
    if kind in ("host_next", "host_steps", "lock"):
        initial = store.update_task_fields(a, {
            "outstanding_steps": STEPS, "next_safe_action": STEPS[0]})
    else:
        initial = save_state(panel, a, revision=0, outstanding_steps=STEPS,
                             next_safe_action=STEPS[0])
    return store, a, b, initial


def change(panel, cid, initial, kind):
    store = panel._conversation_store()
    rev = initial["checkpoint_revision"]
    if kind == "complete":
        step_id = initial["task_steps"][0]["step_id"]
        response = panel.app.test_client().post(
            f"/api/conversations/{cid}/task-steps/{step_id}/complete",
            headers=_auth(panel), json={"expected_revision": rev})
        assert response.status_code == 200, response.get_json()
        record = response.get_json()["conversation"]
        assert record["task_steps"][0]["status"] == "completed"
        assert record["outstanding_steps"] == STEPS[1:]
    elif kind == "next":
        record = save_state(panel, cid, revision=rev, next_safe_action=NEW)
    elif kind == "steps":
        record = save_state(panel, cid, revision=rev, outstanding_steps=[NEW])
    elif kind == "lock":
        record = save_state(panel, cid, revision=rev, next_safe_action=STEPS[0])
        assert record["operator_task_state"]["locked"]
    else:
        fields = {"next_safe_action": NEW} if kind == "host_next" else {"outstanding_steps": [NEW]}
        record = store.update_task_fields(cid, fields)
        assert record["checkpoint_revision"] == rev
    assert record["objective"] == OLD and record["constraints"] == CONSTRAINTS
    return record


@pytest.mark.parametrize("kind", ["complete", "next", "steps", "host_next", "host_steps", "lock"])
@pytest.mark.parametrize("phase", ["show", "chat", "user_append", "assistant_append", "after_user", "failed_show"])
def test_task_progress_races(circuit, monkeypatch, kind, phase):
    reopen, captured = circuit
    panel = reopen()
    store, a, b, initial = setup(panel, kind)
    b_before = snapshot(store._conv_dir(b))
    edited = []
    def edit():
        assert not edited
        with ThreadPoolExecutor(max_workers=1) as pool:
            edited.append(pool.submit(change, reopen(), a, initial, kind).result(timeout=5))
    original = chat.LocalOllama._request
    def interleave(model, method, route, payload=None):
        if route == "/api/show" and phase in ("show", "failed_show"):
            edit()
            if phase == "failed_show":
                raise chat.ChatBoundaryError("synthetic unavailable")
        result = original(model, method, route, payload)
        if route == "/api/chat" and phase == "chat":
            edit()
        return result
    monkeypatch.setattr(chat.LocalOllama, "_request", interleave)
    append = ConversationStore.append_message
    def interleave_append(self, cid, **kwargs):
        if (phase == "user_append" and kwargs["role"] == "user"
                or phase == "assistant_append" and kwargs["role"] == "assistant"):
            edit()
        result = append(self, cid, **kwargs)
        if phase == "after_user" and kwargs["role"] == "user":
            edit()
        return result
    if phase in ("user_append", "assistant_append", "after_user"):
        monkeypatch.setattr(ConversationStore, "append_message", interleave_append)
    response = ask(panel, a)
    assert len(edited) == 1
    assert response.status_code == 409, response.get_json()
    body = response.get_json()
    assert body["success"] is False and body["reply"] is None
    assert "progress" in body["error"].lower()
    assert not any(value in body["error"] for value in [*STEPS, NEW])
    assert not body.get("tools_executed") and not body.get("answer_sources")
    assert not body.get("authorization_inherited")
    assert len(captured) == (0 if phase in ("show", "failed_show") else 1)
    if captured:
        assert captured[0]["continuity"]["outstanding_steps"] == STEPS
        constraints_on_wire(captured, CONSTRAINTS)
    persisted = reopen()._conversation_store().get(a)
    assert persisted == edited[0]
    assert [m["role"] for m in persisted["messages"]] == (
        ["user"] if phase in ("assistant_append", "after_user") else [])
    assert snapshot(store._conv_dir(b)) == b_before


def test_connection_setup_does_not_send(circuit, monkeypatch):
    reopen, captured = circuit
    panel = reopen()
    store, a, b, initial = setup(panel, "complete")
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
            change(panel, a, initial, "complete")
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
    response = ask(panel, a, allow_calculator=True)
    assert response.status_code == 409, response.get_json()
    assert not sent and not captured
    assert response.get_json()["reply"] is None
    record = reopen()._conversation_store().get(a)
    assert record["outstanding_steps"] == STEPS[1:] and not record["messages"]


@pytest.mark.parametrize("mode", ["unchanged", "title", "other", "checkpoint", "message", "before_assembly", "task_update", "empty", "withhold"])
def test_healthy_controls(circuit, monkeypatch, mode):
    reopen, captured = circuit
    panel = reopen()
    store, a, b, initial = setup(panel, "host_next" if mode == "task_update" else "complete")
    if mode == "empty":
        a = store.create(objective="", constraints=CONSTRAINTS)["conversation_id"]
    original = chat.LocalOllama._request
    def interleave(model, method, route, payload=None):
        if route == "/api/chat":
            if mode == "title":
                store.update_task_fields(a, {"title": "Synthetic title"})
            elif mode == "other":
                store.update_task_fields(b, {"next_safe_action": NEW})
            elif mode == "checkpoint":
                store.write_checkpoint(a, reason="rollover", force=True)
            elif mode == "message":
                store.append_message(a, role="user", content="Synthetic note")
        return original(model, method, route, payload)
    monkeypatch.setattr(chat.LocalOllama, "_request", interleave)
    if mode == "before_assembly":
        assemble = ConversationStore.assemble_model_context
        def before(self, cid, *args, **kwargs):
            change(panel, a, initial, "complete")
            return assemble(self, cid, *args, **kwargs)
        monkeypatch.setattr(ConversationStore, "assemble_model_context", before)
    if mode == "withhold":
        summaries = ConversationStore.chat_summaries
        def withheld(self, *args, **kwargs):
            return {**summaries(self, *args, **kwargs), "withhold_recent": True}
        monkeypatch.setattr(ConversationStore, "chat_summaries", withheld)
    kwargs = {"task_update": {"next_safe_action": NEW}} if mode == "task_update" else {}
    response = ask(panel, a, **kwargs)
    assert response.status_code == 200, response.get_json()
    assert len(captured) == 1
    wire = captured[0]["continuity"]
    expected = STEPS[1:] if mode == "before_assembly" else [] if mode == "empty" else STEPS
    assert wire["outstanding_steps"] == expected
    if mode == "task_update":
        assert wire["next_safe_action"] == NEW
    if mode == "withhold":
        assert wire["next_safe_action"].startswith("Recheck the source evidence")
    assert not any("expected_task_progress" in key for key in wire)
    assert reopen()._conversation_store().get(a)["messages"][-1]["role"] == "assistant"
    if mode == "checkpoint":
        assert store.get(a)["checkpoint_revision"] == initial["checkpoint_revision"] + 1


def test_direct_guard_cannot_reach_evidence_commit(circuit):
    reopen, _ = circuit
    panel = reopen()
    store, a, _, initial = setup(panel, "complete")
    assembled = store.assemble_model_context(a, "Synthetic question")
    expected = assembled["_expected_task_progress"]
    with store.chat_constraint_guard(a, CONSTRAINTS, expected_task_progress=expected):
        pass
    change(panel, a, initial, "complete")
    before = snapshot(store._conv_dir(a))
    @contextmanager
    def never():
        pytest.fail("stale progress admitted to evidence commit")
        yield
    with pytest.raises(ConstraintConflict, match="progress"):
        with store.chat_constraint_guard(a, CONSTRAINTS, expected_task_progress=expected):
            pytest.fail("stale progress admitted")
    with pytest.raises(ConstraintConflict, match="progress"):
        store.append_message(a, role="assistant", content="Stale advice",
                             expected_task_progress=expected, commit_guard=never)
    assert snapshot(store._conv_dir(a)) == before
    store.append_message(a, role="user", content="Host note")


@pytest.mark.parametrize("stale", [False, True])
def test_authorized_real_calculator_proposal(circuit, monkeypatch, stale):
    reopen, captured = circuit
    panel = reopen()
    store, a, _, initial = setup(panel, "complete")
    fact = panel.app.test_client().post("/api/restricted/v1/facts", headers=_auth(panel),
        json={"statement": "Fictional labor rate is USD 35 per hour."})
    assert fact.status_code == 201, fact.get_json()
    source = fact.get_json()["fact"]["fact_id"]
    original = chat.LocalOllama._request
    def propose(model, method, route, payload=None):
        response = original(model, method, route, payload)
        if route == "/api/chat":
            envelope = captured[-1]
            assert any(row["source_id"] == source for row in envelope["context_bundle"]["evidence"])
            assert any(c["name"] == "calculator.labor" and c["authorized"]
                       for c in envelope["capabilities"])
            if stale:
                change(panel, a, initial, "complete")
            response["message"]["content"] = json.dumps({"tool": "calculator.labor",
                "arguments": {"rate_source_id": source, "painters": 2, "days": 3,
                              "hours_per_day": 8}})
        return response
    monkeypatch.setattr(chat.LocalOllama, "_request", propose)
    calculate = chat.calculate_local
    executed = []
    def trace(expression):
        executed.append(expression)
        return calculate(expression)
    monkeypatch.setattr(chat, "calculate_local", trace)
    response = ask(panel, a, message="Calculate fictional labor rate for 2 painters for 3 days, 8 hours per day",
                   allow_calculator=True)
    assert len(captured) == 1
    persisted = reopen()._conversation_store().get(a)
    if stale:
        assert response.status_code == 409, response.get_json()
        assert not executed and response.get_json()["reply"] is None
        assert persisted["outstanding_steps"] == STEPS[1:] and not persisted["messages"]
    else:
        assert response.status_code == 200, response.get_json()
        assert len(executed) == 1 and response.get_json()["calculation_verified"]
        assert response.get_json()["tools_executed"][0]["result"] == "1680"
        assert persisted["messages"][-1]["role"] == "assistant"
