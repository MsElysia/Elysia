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


@pytest.mark.parametrize("case", ["pending", "failed", "normal"])
def test_manual_dashboard_dispatch_uses_only_loaded_conversation(tmp_path, case):
    def reopen():
        return _panel(_memory(tmp_path / "memory.json"), config={
            "contained_startup": True, "disposable_root": str(tmp_path)})
    panel = reopen()
    client = panel.app.test_client()
    headers = _auth(panel)
    ids = [client.post("/api/conversations", headers=headers, json={"objective": name})
           .get_json()["conversation_id"] for name in ("Synthetic A", "Synthetic B")]
    a, b = ids
    store = panel._conversation_store()
    # Preserve unrelated messages alongside the task records.
    store.append_message(a, role="user", content="A conversation message")
    store.append_message(b, role="user", content="B conversation message")
    before_a, before_b = store.get(a), store.get(b)
    root = Path(__file__).resolve().parents[1]
    source = (root / "tests/test_plan_refresh_ui.js").read_text()
    harness = source.split("test('a pending or failed refresh", 1)[0]
    invocation = f"manualSaveMatrix({json.dumps(a)}, {json.dumps(b)})"
    script = harness + invocation + ".then(x=>console.log(JSON.stringify(x))).catch(e=>{console.error(e);process.exitCode=1;});"
    run = subprocess.run(["node", "-e", script], cwd=root, text=True, check=True, capture_output=True)
    matrix = json.loads(run.stdout)
    packet = matrix[case]["request"]
    response = None
    if packet is not None:
        assert packet["url"] == f"/api/conversations/{b}/task-state"
        response = client.post(packet["url"], headers=headers, json=packet["body"])
    after = reopen()._conversation_store()
    assert after.get(a) == before_a
    if case != "normal":
        # On prior HEAD the captured unsafe request really writes B. No POST at
        # all is the required fix, not merely a handler rejecting the response.
        assert packet is None, (
            response.status_code, after.get(b)["checkpoint_revision"],
            after.get(b)["next_safe_action"])
        assert after.get(b) == before_b
    else:
        assert response.status_code == 200 and after.get(b)["checkpoint_revision"] == 1
        assert after.get(b)["next_safe_action"] == "Synthetic B-only next action"
        assert after.get(b)["messages"] == before_b["messages"]
        retry = matrix["retry"]["request"]
        assert retry == packet
        assert client.post(retry["url"], headers=headers, json=retry["body"]).get_json()["idempotent"]
        assert reopen()._conversation_store().get(b)["next_safe_action"] == "Synthetic B-only next action"
