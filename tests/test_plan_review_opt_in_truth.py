"""Actual authenticated proposal route; inert Ollama transport, disposable data."""
import json

import pytest

from project_guardian import local_memory_chat as chat
from test_control_panel_restricted_runtime import _auth, _memory, _panel

ROUTE = "/api/composition/propose"
GOAL = "Compare fictional flooring quotes"
CONSTRAINTS = ["Exclude freight."]


@pytest.fixture
def circuit(tmp_path, monkeypatch):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    created = client.post("/api/conversations", headers=headers, json={
        "objective": GOAL, "constraints": CONSTRAINTS})
    assert created.status_code == 201
    cid = created.get_json()["conversation_id"]
    calls = []
    def inert(model, method, path, payload=None):
        calls.append((model.model, method, path, payload))
        assert model.model == "fixture-planner:1"
        if path == "/api/tags":
            return {"models": [{"name": model.model}]}
        if path == "/api/show":
            return {"model_info": {"general.architecture": "fixture"}}
        assert path == "/api/chat"
        return {"done": True, "model": model.model, "message": {"content": json.dumps({
            "objective": GOAL, "steps": [{"capability": "local.documents.search",
                                           "expected_outcome": "Find quotes"}]})}}
    monkeypatch.setattr(chat.LocalOllama, "_request", inert)
    body = {"goal": GOAL, "constraints": CONSTRAINTS, "conversation_id": cid}
    original = panel._conversation_store().get(cid)
    def ask(extra=None, auth=True):
        response = client.post(ROUTE, headers=headers if auth else {}, json={**body, **(extra or {})})
        assert panel._conversation_store().get(cid) == original
        assert not (tmp_path / "memory.json").exists()
        return response
    return ask, calls


@pytest.mark.parametrize("extra", [
    {"run_local_reviews": True},
    {"preview_review_prompts": True},
    {"checker_model": "fixture-checker:2"},
    {"run_local_reviews": True, "preview_review_prompts": True, "checker_model": "fixture-checker:2"},
])
def test_review_requests_are_explicitly_unsupported(circuit, extra):
    ask, calls = circuit
    result = ask(extra)
    assert result.status_code == 400, result.get_json()
    body = result.get_json()
    assert body["success"] is False
    assert body["error"] == "local_plan_review_unsupported"
    assert body["review_status"] == "unsupported"
    assert body["review_calls"] == 0
    assert body["authorization_granted"] is False
    assert "validated" not in body
    assert not calls, "unsupported opt-in must not invoke even the ordinary planner"


@pytest.mark.parametrize("extra", [
    {"run_local_reviews": "false"}, {"run_local_reviews": 1}, {"run_local_reviews": None},
    {"preview_review_prompts": []}, {"preview_review_prompts": "true"},
    {"checker_model": True}, {"checker_model": {"name": "fixture"}},
])
def test_malformed_review_options_fail_without_inference(circuit, extra):
    ask, calls = circuit
    result = ask(extra)
    assert result.status_code == 400
    assert result.get_json()["error"] == "invalid_plan_review_options"
    assert result.get_json()["authorization_granted"] is False
    assert not calls


def test_ordinary_and_explicit_opt_out_are_same_single_call(circuit):
    ask, calls = circuit
    normal = ask()
    assert normal.status_code == 200, normal.get_json()
    expected = normal.get_json()
    assert expected["validated"]["objective"] == GOAL
    assert expected["validated"]["constraints"] == CONSTRAINTS
    assert expected["authorization_granted"] is False
    assert len([c for c in calls if c[2] == "/api/chat"]) == 1
    first_messages = calls[-1][3]["messages"]
    calls.clear()
    opt_out = ask({"run_local_reviews": False, "preview_review_prompts": False, "checker_model": None})
    assert opt_out.status_code == 200, opt_out.get_json()
    assert opt_out.get_json() == expected
    assert len([c for c in calls if c[2] == "/api/chat"]) == 1
    assert calls[-1][3]["messages"] == first_messages


def test_review_options_do_not_override_auth_or_conversation_constraints(circuit):
    ask, calls = circuit
    denied = ask({"run_local_reviews": True}, auth=False)
    assert denied.status_code in (401, 403)
    conflict = ask({"run_local_reviews": True, "constraints": ["Use freight."]})
    assert conflict.status_code == 400
    assert "constraints" in conflict.get_json()["error"].casefold()
    assert not calls
