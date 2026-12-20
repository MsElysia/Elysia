"""Real dashboard Apply payloads, authenticated Flask routes and synthetic disk state."""
import json
from pathlib import Path
import subprocess

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import local_memory_chat as chat


@pytest.fixture
def task(tmp_path, monkeypatch):
    goal = "Compare fixture quotes"
    steps = [{"capability": "local.documents.search", "expected_outcome": "Find quotes"}]
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    monkeypatch.setattr(chat.LocalOllama, "generate", lambda *a, **kw: json.dumps({
        "objective": goal, "steps": steps}))
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    created = client.post("/api/conversations", headers=headers, json={"objective": goal})
    assert created.status_code == 201
    url = "/api/conversations/" + created.get_json()["conversation_id"]

    def change(value):
        edited = client.patch(url, headers=headers, json={"completion_condition": value})
        assert edited.status_code == 200
        assert edited.get_json()["conversation"]["completion_condition"] == value

    def propose():
        detail = client.get(url, headers=headers).get_json()
        response = client.post("/api/composition/propose", headers=headers, json={
            "goal": goal, "conversation_id": detail["conversation"]["conversation_id"]})
        assert response.status_code == 200
        run = subprocess.run(["node", "tests/test_strategy_recommendation_ui.js", "--plan-bridge"],
                             cwd=Path(__file__).resolve().parents[1], text=True, check=True,
                             capture_output=True, input=json.dumps({
                                 "detail": detail, "proposal": response.get_json()}))
        sent = json.loads(run.stdout)
        assert sent["url"] == url + "/task-state"
        return sent["body"]

    def save(body):
        return client.post(url + "/task-state", headers=headers, json=body)

    return change, propose, save


@pytest.mark.parametrize("first,second", [
    ("", "Include both totals"), ("Check freight", "Check delivery"), ("Check freight", "")
])
def test_changed_completion_refuses_old_plan_and_retry(task, tmp_path, first, second):
    change, propose, save = task
    change(first)
    old = propose()
    change(second)

    def snapshot():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = snapshot()
    refused = save(old)
    assert refused.status_code == 409
    assert refused.get_json()["stale"] and not refused.get_json()["saved"]
    assert snapshot() == before

    current = propose()
    assert current["expected_revision"] == old["expected_revision"] == 0
    assert current["plan_context"].get("completion_condition", "") == second
    saved = save(current)
    assert saved.status_code == 200
    assert saved.get_json()["checkpoint"]["completion_condition"] == second
    assert not saved.get_json()["authorization_inherited"]
    assert save(current).get_json()["idempotent"]
    change("New condition after save")
    before = snapshot()
    assert save(current).status_code == 409
    assert snapshot() == before


def test_legacy_missing_condition_only_matches_empty_and_manual_save_still_works(task):
    change, propose, save = task
    change("Check both totals")
    body = propose()
    body["plan_context"].pop("completion_condition", None)
    assert save(body).status_code == 409
    for value in (None, 42, [], "x" * 801):
        body["plan_context"]["completion_condition"] = value
        assert save(body).status_code == 400
    manual = save({"expected_revision": 0, "next_safe_action": "Review the quotes"})
    assert manual.status_code == 200
    assert manual.get_json()["checkpoint"]["completion_condition"] == "Check both totals"


def test_legacy_empty_condition_accepts_and_idempotent_retry(task):
    change, propose, save = task
    body = propose()
    body["plan_context"].pop("completion_condition", None)
    response = save(body)
    assert response.status_code == 200
    assert response.get_json()["checkpoint"]["completion_condition"] == ""
    assert save(body).get_json()["idempotent"]
