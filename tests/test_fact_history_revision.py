"""Authenticated route circuit with disposable primaries and inert model transport."""
import hashlib
import json

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import local_memory_chat as chat

FACTS = "/api/restricted/v1/facts"
LOOKUP = "What is the current saved fact for Harbor museum entry fee?"


@pytest.mark.parametrize("old,new", [("$193", "$247"), ("amber", "silver")])
def test_corrected_reopened_transcript(tmp_path, monkeypatch, old, new):
    monkeypatch.setenv("ELYSIA_CONTEXT_BUDGET_TOKENS", "8192")
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    def reopen(model):
        monkeypatch.setenv("ELYSIA_LOCAL_MODEL", model)
        return _panel(_memory(tmp_path / "memory.json"), config=config)
    captured = []
    def wire(model, method, path, payload=None):
        if path == "/api/tags": return {"models": [{"name": model.model}]}
        if path == "/api/show": return {"model_info": {"general.architecture": "fixture"}}
        assert path == "/api/chat"
        envelope = json.loads(payload["messages"][1]["content"])
        captured.append(envelope)
        recent = envelope["recent_conversation"]
        evidence = envelope["context_bundle"]["evidence"]
        if envelope["question"] == LOOKUP:
            answer = evidence[0]["highlights"][0]["text"]
            proposal = {"answer": answer, "citations": [
                {"source_id": evidence[0]["source_id"], "revision": evidence[0]["revision"]}]}
        elif envelope["question"] == "Write a short checklist reminder.":
            proposal = {"answer": "Keep the checklist concise."}
        else:
            proposal = {"answer": old_statement if any(
                m["role"] == "assistant" and old_statement in m["content"] for m in recent
            ) else "Hello again."}
        return {"done": True, "model": model.model, "message": {"content": json.dumps(proposal)}}
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    panel = reopen("fixture-a:1")
    old_statement = f"Harbor museum entry fee is {old}."
    new_statement = f"Harbor museum entry fee is {new}."
    def post(host, path, data):
        return host.app.test_client().post(path, headers=_auth(host), json=data)
    def ask(host, cid, message):
        response = post(host, "/api/chat", {"message": message, "use_local_model": True,
                                           "conversation_id": cid})
        assert response.status_code == 200, response.get_json()
        result = response.get_json()
        assert result["memory_written"] is False and result["tools_executed"] == []
        assert result["authorization_inherited"] is False
        return result
    response = post(panel, FACTS, {"statement": old_statement})
    assert response.status_code == 201, response.get_json()
    source = response.get_json()["fact"]["fact_id"]
    constraints = ["Use the verified current fee only."]
    response = post(panel, "/api/conversations", {"constraints": constraints, "objective": "Review fee"})
    assert response.status_code == 201
    cid = response.get_json()["conversation_id"]
    assert ask(panel, cid, LOOKUP)["reply"] == old_statement
    ask(panel, cid, "Write a short checklist reminder.")
    original = panel._conversation_store().get(cid)["messages"]
    assert original[1]["source_references"][0]["revision"] == "1"
    response = post(panel, f"{FACTS}/{source}/corrections", {"statement": new_statement})
    assert response.status_code == 200, response.get_json()
    assert post(panel, f"/api/conversations/{cid}/checkpoint", {}).status_code == 200
    panel = reopen("fixture-b:2")
    assert ask(panel, cid, LOOKUP)["reply"] == new_statement
    assert captured[-1]["context_bundle"]["evidence"][0]["revision"] == 2
    assert captured[-1]["continuity"]["constraints"] == constraints
    assert old_statement not in [m["content"] for m in captured[-1]["recent_conversation"]]
    assert "Keep the checklist concise." in [m["content"] for m in captured[-1]["recent_conversation"]]
    panel = reopen("fixture-a:1")
    assert ask(panel, cid, "Hello again.")["reply"] == "Hello again."
    assert captured[-1]["context_bundle"]["evidence"] == []
    assert old_statement not in [m["content"] for m in captured[-1]["recent_conversation"]]
    assert panel._conversation_store().get(cid)["messages"][:len(original)] == original


def test_history_revision_classifier_and_echoes():
    source = "fact_" + "1" * 16
    other = "fact_" + "2" * 16
    def fact(source, revision, statement):
        return {"fact_id": source, "revision": revision, "statement": statement, "current": True}
    def cited(row):
        return {"role": "assistant", "content": row["statement"], "source_references": [{
            "source_id": row["fact_id"], "chunk_id": row["fact_id"], "revision": str(row["revision"]),
            "source_sha256": hashlib.sha256(row["statement"].encode()).hexdigest()}]}
    old = fact(source, 1, "Harbor fee $193.")
    new = fact(source, 2, "Harbor fee $247.")
    independent = fact(other, 1, "Lake fee $193.")
    ordinary = {"role": "assistant", "content": "Meet in room 193."}
    echo = {"role": "assistant", "content": "The fee is 193 dollars."}
    bad = {**cited(new), "source_references": [{"source_id": source}]}
    rows = [cited(old), echo, ordinary, cited(independent), cited(new), bad]
    view = chat.review_fact_history(rows, lambda: [new, independent], window=8)
    assert [message for message, _ in view] == [ordinary, cited(independent), cited(new)]
    assert [m for m, _ in chat.review_fact_history([cited(new)], lambda: [new,new], window=8)] == []
    assert chat.review_fact_history([cited(new)], None, window=8) == []
    assert chat.review_fact_history([cited(new)], lambda: [new], window=8,
                                    bundle={"evidence_budget": {"status":"incomplete"}}) == []
    with pytest.raises(chat.ChatBoundaryError):
        chat.verify_history_fact_refs(lambda: [new], {source: (1, "0"*64)})
