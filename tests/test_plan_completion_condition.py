"""Real dashboard Apply payloads, authenticated Flask routes and synthetic disk state."""
import json
from pathlib import Path
import subprocess

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import local_memory_chat as chat
from project_guardian.conversation_continuity import ContinuityError
from test_chat_constraint_propagation import ask, circuit, constraints_on_wire
from test_conversation_store_containment import snapshot as storage_snapshot


def _plan_task(tmp_path, monkeypatch, initial=None):
    goal = "Compare fixture quotes"
    steps = [{"capability": "local.documents.search", "expected_outcome": "Find quotes"}]
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    monkeypatch.setattr(chat.LocalOllama, "generate", lambda *a, **kw: json.dumps({
        "objective": goal, "steps": steps}))
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    data = {"objective": goal}
    if initial is not None:
        data["completion_condition"] = initial
    created = client.post("/api/conversations", headers=headers, json=data)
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


@pytest.fixture
def task(tmp_path, monkeypatch):
    return _plan_task(tmp_path, monkeypatch)


def test_created_full_condition_binds_plan_and_retry(tmp_path, monkeypatch):
    first = "s" * 799 + "甲"
    second = "s" * 799 + "乙"
    change, propose, save = _plan_task(tmp_path, monkeypatch, initial=" " + first + " ")
    suggested = propose()
    assert suggested["plan_context"]["completion_condition"] == first
    saved = save(suggested)
    assert saved.status_code == 200
    assert saved.get_json()["checkpoint"]["completion_condition"] == first
    assert not saved.get_json()["authorization_inherited"]
    before = storage_snapshot(tmp_path)
    assert save(suggested).get_json()["idempotent"]
    assert storage_snapshot(tmp_path) == before
    change(second)
    before = storage_snapshot(tmp_path)
    assert save(suggested).status_code == 409
    assert storage_snapshot(tmp_path) == before


@pytest.mark.parametrize("first,second", [
    ("", "Include both totals"), ("Check freight", "Check delivery"), ("Check freight", ""),
    ("s" * 799 + "甲", "s" * 799 + "乙"),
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


# Exercise the same admission contract at every user-visible mutation boundary.
# The shared fixture uses real stores/Flask handlers and an offline model transport.
ENTRY_POINTS = ("direct-create", "direct-edit", "post", "patch", "first-chat", "existing-chat")


@pytest.mark.parametrize("entry", ENTRY_POINTS)
@pytest.mark.parametrize("length", [0, 1, 399, 400, 401, 799, 800])
def test_completion_condition_roundtrip(circuit, tmp_path, entry, length):
    reopen, captured = circuit
    panel = reopen()
    client = panel.app.test_client()
    headers = _auth(panel)
    condition = ("s" * (length - 1) + "界") if length else ""
    supplied = " \t" + condition + "\n "
    update = {"completion_condition": supplied}
    cid = None
    if entry in ("direct-create", "direct-edit"):
        store = panel._conversation_store()
        if entry == "direct-create":
            cid = store.create(objective="Synthetic goal", **update)["conversation_id"]
        else:
            cid = store.create(objective="Synthetic goal")["conversation_id"]
            assert store.update_task_fields(cid, update)["completion_condition"] == condition
    elif entry == "post":
        response = client.post("/api/conversations", headers=headers,
                               json={"objective": "Synthetic goal", **update})
        assert response.status_code == 201, response.get_json()
        cid = response.get_json()["conversation_id"]
        assert response.get_json()["conversation"]["completion_condition"] == condition
    elif entry == "patch":
        cid = panel._conversation_store().create(objective="Synthetic goal")["conversation_id"]
        response = client.patch("/api/conversations/" + cid, headers=headers, json=update)
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["conversation"]["completion_condition"] == condition
    else:
        if entry == "existing-chat":
            cid = panel._conversation_store().create(objective="Synthetic goal")["conversation_id"]
        response = ask(panel, cid, task_update=update)
        assert response.status_code == 200, response.get_json()
        cid = response.get_json()["conversation_id"]
        assert response.get_json()["authorization_inherited"] is False
        constraints_on_wire(captured, [])
    store = reopen()._conversation_store()
    assert store.get(cid)["completion_condition"] == condition
    assert store.write_checkpoint(cid, reason="operator")["completion_condition"] == condition
    path = store._conv_path(cid)
    checkpoint = store._checkpoint_path(cid)
    before = storage_snapshot(tmp_path)
    for p in (path, checkpoint):
        assert json.loads(p.read_bytes())["completion_condition"] == condition
    other_store = reopen()._conversation_store()
    assert other_store.get(cid)["completion_condition"] == condition
    assert other_store.get_checkpoint(cid)["completion_condition"] == condition
    assert storage_snapshot(tmp_path) == before


@pytest.mark.parametrize("entry", ENTRY_POINTS)
@pytest.mark.parametrize("bad", ["z" * 801, "界" * 801, None, False, True, 0, 17, 1.25, [], {}])
def test_invalid_completion_condition_leaves_no_writes(circuit, tmp_path, monkeypatch, entry, bad):
    reopen, captured = circuit
    panel = reopen()
    client = panel.app.test_client()
    headers = _auth(panel)
    update = {"completion_condition": bad, "objective": "Changed synthetic goal",
              "title": "Changed title", "constraints": ["Synthetic constraint"]}
    # A fresh POST/first Chat must not even initialize conversation storage.
    # Other paths exercise populated index, checkpoint, messages and a second record.
    if entry not in ("post", "first-chat"):
        store = panel._conversation_store()
        cid = store.create(objective="Original", constraints=["Synthetic constraint"],
                           completion_condition="Prior condition")["conversation_id"]
        other = store.create(objective="Unrelated")["conversation_id"]
        for current in (cid, other):
            store.append_message(current, role="user", content="Synthetic message")
            store.write_checkpoint(current, reason="operator")
    before = storage_snapshot(tmp_path)
    requests = []
    offline = chat.LocalOllama._request
    def track_request(model, method, route, payload=None):
        requests.append((method, route))
        return offline(model, method, route, payload)
    monkeypatch.setattr(chat.LocalOllama, "_request", track_request)
    if entry == "direct-create":
        with pytest.raises(ContinuityError, match="completion_condition"):
            store.create(**update)
    elif entry == "direct-edit":
        with pytest.raises(ContinuityError, match="completion_condition"):
            store.update_task_fields(cid, update)
    else:
        if entry == "post":
            response = client.post("/api/conversations", headers=headers, json=update)
        elif entry == "patch":
            response = client.patch("/api/conversations/" + cid, headers=headers, json=update)
        else:
            response = ask(panel, cid if entry == "existing-chat" else None,
                           task_update=update)
        body = response.get_json()
        assert response.status_code == 400, body
        assert body["success"] is False and "completion_condition" in body["error"]
        assert not body.get("authorization_inherited")
        assert not body.get("tools_executed")
        assert not body.get("memory_written")
    assert not captured and not requests
    assert storage_snapshot(tmp_path) == before
    if entry not in ("post", "first-chat"):
        assert reopen()._conversation_store().get(cid)["completion_condition"] == "Prior condition"
        assert storage_snapshot(tmp_path) == before


def test_completion_condition_denied_before_store(circuit, tmp_path, monkeypatch):
    reopen, captured = circuit
    panel = reopen()
    client = panel.app.test_client()
    before = storage_snapshot(tmp_path)
    update = {"objective": "Synthetic", "completion_condition": None}
    def forbidden(*args, **kwargs):
        pytest.fail("Unauthorized request reached the store")
    monkeypatch.setattr(panel, "_conversation_store", forbidden)
    assert client.post("/api/conversations", json=update).status_code == 401
    assert client.patch("/api/conversations/conv_0123456789abcdef", json=update).status_code == 401
    assert ask(panel, headers={}, task_update=update).status_code == 401
    assert not captured
    assert storage_snapshot(tmp_path) == before


@pytest.mark.parametrize("entry", ["populated-post", "populated-first-chat", "fresh-patch"])
@pytest.mark.parametrize("bad", [None, "z" * 801])
def test_invalid_condition_other_storage_states(circuit, tmp_path, entry, bad):
    reopen, captured = circuit
    panel = reopen()
    client = panel.app.test_client()
    headers = _auth(panel)
    if entry != "fresh-patch":
        store = panel._conversation_store()
        cid = store.create(objective="Unrelated", completion_condition="Keep")["conversation_id"]
        store.append_message(cid, role="user", content="Keep")
        store.write_checkpoint(cid, reason="operator")
    before = storage_snapshot(tmp_path)
    data = {"completion_condition": bad, "objective": "New synthetic task"}
    if entry == "populated-post":
        response = client.post("/api/conversations", headers=headers, json=data)
    elif entry == "populated-first-chat":
        response = ask(panel, task_update=data)
    else:
        response = client.patch("/api/conversations/conv_0123456789abcdef", headers=headers, json=data)
    assert response.status_code == 400 and "completion_condition" in response.get_json()["error"]
    assert not captured and storage_snapshot(tmp_path) == before


def test_created_full_condition_survives_calculator_receipt_recovery(circuit, tmp_path, monkeypatch):
    import os

    reopen, captured = circuit
    panel = reopen()
    client = panel.app.test_client()
    headers = _auth(panel)
    condition = "x" * 799 + "界"
    created = client.post("/api/conversations", headers=headers, json={
        "objective": "Calculate fictional labor", "completion_condition": condition})
    assert created.status_code == 201
    cid = created.get_json()["conversation_id"]
    store = panel._conversation_store()
    plan = store.commit_operator_task_state(cid, expected_revision=0,
        outstanding_steps=["Calculate labor", "Review receipt"], next_safe_action="Calculate labor")
    step = plan["conversation"]["task_steps"][0]["step_id"]
    bound = store.bind_operator_step(cid, step_id=step, expected_revision=1,
        capability="calculator.labor", arguments={
            "hourly_rate_usd": "35", "painters": 2, "days": 3, "hours_per_day": 8})
    url = f"/api/conversations/{cid}/task-steps/{step}/execute"
    body = {"expected_revision": bound["checkpoint"]["revision"],
            "execution_id": "exec_1234567890abcdef", "authorize_calculator": True,
            "authorize_record_completion": True}
    target = store.outcome_store.path
    replace = os.replace
    def fail_feedback(source, destination):
        if Path(destination) == target:
            raise OSError("synthetic outcome interruption")
        return replace(source, destination)
    with monkeypatch.context() as m:
        m.setattr(os, "replace", fail_feedback)
        result = client.post(url, headers=headers, json=body)
    assert result.status_code == 200, result.get_json()
    receipt = result.get_json()["receipt"]
    assert receipt["result"] == "1680"
    assert result.get_json()["outcome_feedback_status"] == "pending"
    panel = reopen()
    store = panel._conversation_store()
    record, checkpoint = store.get(cid), store.get_checkpoint(cid)
    assert record["completion_condition"] == checkpoint["completion_condition"] == condition
    for state in (record, checkpoint):
        proof = state["task_steps"][0]["execution_history"][0]["calculator_recovery"]
        assert proof["context"]["completion_condition"] == condition
        assert proof["receipt"] == receipt
    # The old proof remains bound to the original full condition after a
    # suffix-only edit and a later committed checkpoint.
    current = "x" * 799 + "語"
    store.update_task_fields(cid, {"completion_condition": current})
    store.commit_operator_task_state(cid, expected_revision=checkpoint["revision"],
                                     next_safe_action="Review receipt")
    panel = reopen()
    store = panel._conversation_store()
    checkpoint = store.get_checkpoint(cid)
    assert checkpoint["completion_condition"] == current
    assert checkpoint["task_steps"][0]["execution_history"][0]["calculator_recovery"]["context"]["completion_condition"] == condition
    paths = (store._conv_path(cid), store._checkpoint_path(cid))
    before = tuple(p.read_bytes() for p in paths)
    body.update(expected_revision=checkpoint["revision"], recover_calculator_feedback_only=True)
    def replay_forbidden(*args, **kwargs):
        pytest.fail("Durable receipt recovery re-executed the calculator")
    monkeypatch.setattr(chat, "calculate_local", replay_forbidden)
    client, headers = panel.app.test_client(), _auth(panel)
    denied = client.post(url, headers=headers, json={**body, "authorize_calculator": False})
    assert denied.status_code >= 400
    result = client.post(url, headers=headers, json=body)
    assert result.status_code == 200, result.get_json()
    assert result.get_json()["outcome_feedback_status"] == "recorded"
    assert result.get_json()["executed"] is False and result.get_json()["receipt"] == receipt
    assert tuple(p.read_bytes() for p in paths) == before
    assert not captured
