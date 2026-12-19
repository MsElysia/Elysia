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


@pytest.mark.parametrize("phase,change", [
    (phase, change) for phase in ("user", "assistant")
    for change in ("cited", "other", "none", "corrupt")
] + [("assistant", "concurrent")])
def test_history_only_commit_boundary(tmp_path, monkeypatch, phase, change):
    """A separate authenticated writer interleaves AFTER the last model guard."""
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-history:1")
    monkeypatch.setenv("ELYSIA_CONTEXT_BUDGET_TOKENS", "8192")
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    path = tmp_path / "memory.json"
    def reopen():
        return _panel(_memory(path), config=config)
    def post(host, route, body):
        return host.app.test_client().post(route, headers=_auth(host), json=body)
    host = reopen()
    old = "Harbor museum entry fee is $181."
    source = post(host, FACTS, {"statement": old}).get_json()["fact"]["fact_id"]
    other = post(host, FACTS, {"statement": "Lake rental price is $82."}).get_json()["fact"]["fact_id"]
    cid = post(host, "/api/conversations", {"constraints": ["Use current evidence."]}).get_json()["conversation_id"]
    def wire(model, method, route, payload=None):
        if route == "/api/tags": return {"models": [{"name": model.model}]}
        if route == "/api/show": return {"model_info": {"general.architecture": "fixture"}}
        assert route == "/api/chat"
        envelope = json.loads(payload["messages"][1]["content"])
        if envelope["question"] == LOOKUP:
            proposal = {"answer": old, "citations": [{"source_id": source, "revision": 1}]}
        else:
            assert not envelope["context_bundle"]["evidence"]
            assert old in [m["content"] for m in envelope["recent_conversation"]]
            proposal = {"answer": old}
        return {"done": True, "model": model.model, "message": {"content": json.dumps(proposal)}}
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    def ask(message):
        return post(host, "/api/chat", {"message": message, "use_local_model": True, "conversation_id": cid})
    assert ask(LOOKUP).status_code == 200
    original = host._conversation_store().get(cid)["messages"]
    writer = reopen()
    store_type = type(host._conversation_store())
    append = store_type.append_message
    calls = []
    def interleave(store, conversation_id, **kwargs):
        if kwargs["role"] == phase and not calls:
            calls.append(phase)
            if change == "corrupt":
                path.write_text("invalid synthetic primary", encoding="utf-8")
            elif change in ("cited", "other"):
                target = source if change == "cited" else other
                correction = post(writer, f"{FACTS}/{target}/corrections", {
                    "statement": "Harbor museum entry fee is $269." if change == "cited" else "Lake rental price is $91."})
                assert correction.status_code == 200, correction.get_json()
        return append(store, conversation_id, **kwargs)
    monkeypatch.setattr(store_type, "append_message", interleave)
    if change == "concurrent":
        import threading
        from contextlib import contextmanager
        from project_guardian import conversation_continuity as continuity
        from project_guardian.memory import MemoryCore

        attempted = threading.Event()
        acquired = threading.Event()
        correction_results = []
        def write_correction():
            correction_results.append(post(writer, f"{FACTS}/{source}/corrections",
                                           {"statement": "Harbor museum entry fee is $269."}))
        worker = threading.Thread(target=write_correction, daemon=True)
        lock = MemoryCore._primary_process_lock
        @contextmanager
        def observe_lock(memory):
            is_writer = threading.current_thread() is worker
            if is_writer:
                attempted.set()
            with lock(memory):
                if is_writer:
                    acquired.set()
                yield
        monkeypatch.setattr(MemoryCore, "_primary_process_lock", observe_lock)
        atomic_write = continuity._atomic_write_json
        def during_commit(filename, value):
            messages = value.get("messages") or []
            if len(messages) == len(original) + 2 and messages[-1]["role"] == "assistant":
                worker.start()
                assert attempted.wait(2), "writer never reached existing primary lock"
                assert not acquired.wait(0.1), "writer acquired primary during assistant commit"
                assert old in path.read_text(encoding="utf-8")
            return atomic_write(filename, value)
        monkeypatch.setattr(continuity, "_atomic_write_json", during_commit)
    response = ask("Hello again.")
    if change == "concurrent":
        worker.join(3)
        assert not worker.is_alive() and acquired.is_set()
        assert len(correction_results) == 1
        assert correction_results[0].status_code == 200, correction_results[0].get_json()
        assert "$269" in path.read_text(encoding="utf-8")
    assert calls == [phase]
    saved = host._conversation_store().get(cid)["messages"]
    assert saved[:len(original)] == original
    assert host._conversation_store().get(cid)["constraints"] == ["Use current evidence."]
    if change in ("cited", "corrupt"):
        assert response.status_code == 503, response.get_json()
        assert response.get_json()["reply"] is None
        assert [m["role"] for m in saved[len(original):]] == ["user"]
    else:
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["reply"] == old
        assert [m["role"] for m in saved[len(original):]] == ["user", "assistant"]
