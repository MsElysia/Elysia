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
    body = {"goal": GOAL, "constraints": CONSTRAINTS, "conversation_id": cid,
            "expected_revision": 0, "completion_condition": ""}
    original = panel._conversation_store().get(cid)
    def ask(extra=None, auth=True):
        response = client.post(ROUTE, headers=headers if auth else {}, json={**body, **(extra or {})})
        assert panel._conversation_store().get(cid) == original
        assert not (tmp_path / "memory.json").exists()
        return response
    return ask, calls


@pytest.mark.parametrize("extra,count", [
    ({"run_local_reviews": True}, 3),
    ({"preview_review_prompts": True}, 1),
])
def test_explicit_review_request_is_advisory(circuit, extra, count):
    ask, calls = circuit
    result = ask(extra)
    assert result.status_code == 200, result.get_json()
    body = result.get_json()
    assert body["success"] and body["review_previews"]
    assert body["review_calls"] == count - 1
    assert body["authorization_granted"] is False
    assert len([c for c in calls if c[2] == "/api/chat"]) == count

@pytest.mark.parametrize("extra", [
    {"run_local_reviews": "false"}, {"run_local_reviews": 1}, {"run_local_reviews": None},
    {"preview_review_prompts": []}, {"preview_review_prompts": "true"},
    {"checker_model": True}, {"checker_model": {"name": "fixture"}},
    {"checker_model": "fixture-checker:2"},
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


@pytest.mark.parametrize("phase,expected", [
    ("normal", 3), ("preview", 1), ("stale_revision", 0),
    ("first_reply", 2), ("second_reply", 3), ("second_show", 2),
    ("second_connect", 2), ("send_error", 3), ("length", 3),
])
def test_strict_http_and_durable_task_fence(tmp_path, monkeypatch, phase, expected):
    from unittest.mock import MagicMock
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    cid = client.post("/api/conversations", headers=headers, json={
        "objective": GOAL, "constraints": CONSTRAINTS, "completion_condition": "Show sources."
    }).get_json()["conversation_id"]
    store = panel._conversation_store()
    original = store.get(cid)
    sent = []
    def edit():
        store.update_task_fields(cid, {"completion_condition": "New condition."})
    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11434)
            self.sock = self
        def connect(self): pass
        def settimeout(self, seconds): pass
        def close(self): pass
        def request(self, method, path, body=None, headers=None):
            payload = json.loads(body) if body else {}
            self.path = path
            if path == "/api/tags":
                value = {"models": [{"name": "fixture-planner:1"}]}
            elif path == "/api/show":
                value = {"model_info": {"general.architecture": "fixture"}}
            else:
                assert path == "/api/chat"
                sent.append(payload)
                n = len(sent)
                assert payload["options"]["num_predict"] == 512
                if n == 1:
                    answer = {"objective": GOAL, "steps": [
                        {"capability": "local.documents.search", "expected_outcome": "Private fixture"}]}
                elif n == 2:
                    answer = {"decision": "check", "step": 1, "reason": "missing_input"}
                else:
                    answer = {"decision": "check", "operation": "find evidence", "check": "source_match"}
                self.n = n
                if phase == "send_error" and n == 2:
                    raise OSError("synthetic send failure")
                value = {"model": payload["model"], "done": True,
                         "done_reason": "length" if phase == "length" and n == 2 else "stop",
                         "message": {"content": json.dumps(answer)}}
            self.response = MagicMock()
            self.response.status = 200
            self.response.read.return_value = json.dumps(value).encode()
        def getresponse(self):
            if ((phase == "first_reply" and getattr(self, "n", 0) == 2)
                    or (phase == "second_reply" and getattr(self, "n", 0) == 3)
                    or (phase == "second_show" and self.path == "/api/show" and len(sent) == 2)):
                edit()
            if phase == "second_connect" and self.path == "/api/show" and len(sent) == 2:
                Connections.change_next = True
            return self.response
    class Connections(Connection):
        change_next = False
        def connect(self):
            if type(self).change_next:
                type(self).change_next = False
                edit()
    monkeypatch.setattr(chat.http.client, "HTTPConnection", Connections)
    response = client.post(ROUTE, headers=headers, json={
        "goal": GOAL, "constraints": CONSTRAINTS, "conversation_id": cid,
        "expected_revision": 1 if phase == "stale_revision" else 0,
        "completion_condition": "Show sources.", "run_local_reviews": phase != "preview",
        "preview_review_prompts": True})
    data = response.get_json()
    assert len(sent) == expected
    assert data["review_calls"] == max(0, expected - 1)
    assert data["authorization_granted"] is False
    if phase in ("stale_revision", "first_reply", "second_reply", "second_show", "second_connect"):
        assert response.status_code == 409, data
        assert not ({"validated", "proposed", "review_previews", "local_review"} & data.keys())
    else:
        assert response.status_code == 200, data
        assert store.get(cid) == original
        if phase != "preview":
            assert data["local_review"]["same_model_name"] is True
            assert data["local_review"]["sequencing"]["status"] == (
                "unavailable" if phase in ("send_error", "length") else "check")
    for payload in sent[1:]:
        assert GOAL not in json.dumps(payload)
        assert "Private fixture" not in json.dumps(payload)
        assert CONSTRAINTS[0] not in json.dumps(payload)
    assert not (tmp_path / "memory.json").exists()


def test_rendered_dashboard_review_handlers(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for rendered dashboard test")
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    for marker in ('onclick="proposeCapabilityPlan(false, true)"',
                   'onclick="proposeCapabilityPlan(true, true)"',
                   'id="plan-review-preview" hidden'):
        assert marker in html
    target = tmp_path / "rendered.html"
    target.write_text(html, encoding="utf-8")
    run = subprocess.run([node, "--test", "tests/test_plan_review_preview_ui.js"],
                         cwd=Path(__file__).resolve().parents[1],
                         env=dict(os.environ, ELYSIA_TEST_RENDERED_DASHBOARD=str(target)),
                         capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stdout + run.stderr
