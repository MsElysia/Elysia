"""Synthetic authenticated normal Chat; no server bind or provider request."""
import json

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import local_memory_chat as chat


@pytest.fixture
def circuit(tmp_path, monkeypatch):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-constraints:1")
    monkeypatch.setenv("ELYSIA_CONTEXT_BUDGET_TOKENS", "8192")
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    captured = []

    def offline(model, method, route, payload=None):
        assert model.model == "fixture-constraints:1"
        if (method, route) == ("GET", "/api/tags"):
            return {"models": [{"name": model.model}]}
        if (method, route) == ("POST", "/api/show"):
            return {"model_info": {"general.architecture": "fixture"}}
        assert (method, route) == ("POST", "/api/chat")
        assert len(chat.canonical(payload["messages"]).encode()) <= chat.PROMPT_BYTE_CAP
        captured.append(json.loads(payload["messages"][1]["content"]))
        return {"done": True, "model": model.model,
                "message": {"content": json.dumps({"answer": "Synthetic reply."})}}

    monkeypatch.setattr(chat.LocalOllama, "_request", offline)

    def reopen():
        return _panel(_memory(path), config=config)
    return reopen, captured


def create(panel, constraints):
    response = panel.app.test_client().post("/api/conversations", headers=_auth(panel),
        json={"objective": "Review fictional sample", "constraints": constraints})
    assert response.status_code == 201, response.get_json()
    return response.get_json()["conversation_id"]


def ask(panel, cid=None, *, headers=None, **extra):
    data = {"message": "Describe the fictional sample.", "use_local_model": True, **extra}
    if cid is not None:
        data["conversation_id"] = cid
    return panel.app.test_client().post("/api/chat",
        headers=_auth(panel) if headers is None else headers, json=data)


def constraints_on_wire(captured, expected):
    assert captured[-1]["continuity"]["constraints"] == expected
    assert "memory_store" not in captured[-1]["context_bundle"]
    assert captured[-1]["continuity"]["authorization_state"] == "none"
    assert not any(row["authorized"] for row in captured[-1]["capabilities"]
                   if row["name"] in ("calculator.labor", "local.documents.search"))


def test_first_reopen_correct_clear_and_other_conversation(circuit):
    reopen, captured = circuit
    panel = reopen()
    old = ["Use the initial fictional marker cobalt."]
    new = ["Use the corrected fictional marker amber."]
    cid = create(panel, old)
    assert ask(panel, cid).status_code == 200
    constraints_on_wire(captured, old)
    assert panel.app.test_client().post(f"/api/conversations/{cid}/checkpoint",
        headers=_auth(panel)).status_code == 200
    panel = reopen()
    assert ask(panel, cid).status_code == 200
    constraints_on_wire(captured, old)
    patch = panel.app.test_client().patch(f"/api/conversations/{cid}", headers=_auth(panel),
                                        json={"constraints": new})
    assert patch.status_code == 200
    assert ask(panel, cid).status_code == 200
    constraints_on_wire(captured, new)
    assert panel._conversation_store().get(cid)["constraints"] == new
    other = create(panel, ["Only fictional lavender."])
    assert ask(panel, other).status_code == 200
    constraints_on_wire(captured, ["Only fictional lavender."])
    assert panel.app.test_client().patch(f"/api/conversations/{cid}", headers=_auth(panel),
        json={"constraints": []}).status_code == 200
    panel = reopen()
    assert ask(panel, cid).status_code == 200
    constraints_on_wire(captured, [])
    assert panel._conversation_store().get(cid)["constraints"] == []


def test_stale_chat_update_does_not_overwrite_durable_constraints(circuit):
    reopen, captured = circuit
    panel = reopen()
    cid = create(panel, ["CURRENT constraint"])
    original = panel._conversation_store().get(cid)
    response = ask(panel, cid, task_update={"constraints": ["STALE constraint"]})
    assert response.status_code == 409, response.get_json()
    assert not captured
    assert panel._conversation_store().get(cid) == original
    assert ask(panel, cid, task_update={"constraints": ["CURRENT constraint"]},
               constraints=["untrusted top-level value"]).status_code == 200
    constraints_on_wire(captured, ["CURRENT constraint"])


def test_initial_task_update_and_denial(circuit):
    reopen, captured = circuit
    panel = reopen()
    denied = ask(panel, headers={}, task_update={"constraints": ["No access"]})
    assert denied.status_code == 401
    assert not captured and not panel._conversation_store().list_conversations()
    result = ask(panel, task_update={"constraints": ["First send constraint"]})
    assert result.status_code == 200, result.get_json()
    constraints_on_wire(captured, ["First send constraint"])
    cid = result.get_json()["conversation_id"]
    assert panel._conversation_store().get(cid)["constraints"] == ["First send constraint"]
    assert ask(reopen(), cid).status_code == 200
    constraints_on_wire(captured, ["First send constraint"])


def test_all_twelve_constraints_or_explicit_budget_failure(circuit):
    reopen, captured = circuit
    panel = reopen()
    full = [str(i).zfill(2) + ": " + "x" * 396 for i in range(12)]
    cid = create(panel, full)
    assert ask(panel, cid).status_code == 200
    constraints_on_wire(captured, full)
    oversized = [str(i).zfill(2) + ": " + "日" * 396 for i in range(12)]
    cid = create(panel, oversized)
    count = len(captured)
    failed = ask(panel, cid)
    assert failed.status_code == 400, failed.get_json()
    assert failed.get_json()["success"] is False
    assert len(captured) == count
    record = panel._conversation_store().get(cid)
    assert record["constraints"] == oversized
    assert not any(m["role"] == "assistant" for m in record["messages"])


def test_denied_existing_conversation_never_reads_store(circuit, monkeypatch):
    reopen, captured = circuit
    panel = reopen()
    cid = create(panel, ["Private fictional constraint"])
    before = panel._conversation_store().get(cid)
    def denied_lookup(*args, **kwargs):
        pytest.fail("denied request reached protected source")
    with monkeypatch.context() as m:
        m.setattr(panel, "_conversation_store", denied_lookup)
        m.setattr(panel, "_restricted_adapter", denied_lookup)
        response = ask(panel, cid, headers={}, task_update={"constraints": ["stale"]})
        assert response.status_code == 401
    assert not captured
    assert panel._conversation_store().get(cid) == before


def test_stale_checkpoint_projection_does_not_edit_historical_record(circuit):
    reopen, _ = circuit
    panel = reopen()
    cid = create(panel, ["Old fictional constraint"])
    store = panel._conversation_store()
    before = store.write_checkpoint(cid, reason="operator")
    store.update_task_fields(cid, {"constraints": ["New fictional constraint"]})
    assembled = store.assemble_model_context(cid, "Describe sample", budget_tokens=8192)
    assert not assembled["rolled_over"]
    assert assembled["constraints"] == ["New fictional constraint"]
    assert assembled["checkpoint"]["constraints"] == assembled["constraints"]
    assert "even when empty" in assembled["continuity_note"]
    assert store.get_checkpoint(cid) == before
    store.update_task_fields(cid, {"constraints": []})
    assembled = store.assemble_model_context(cid, "Describe sample", budget_tokens=8192)
    assert assembled["constraints"] == assembled["checkpoint"]["constraints"] == []
    assert store.get_checkpoint(cid) == before
