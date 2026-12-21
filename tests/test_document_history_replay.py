"""Document citations in stored history are provenance, not fresh model evidence."""
import copy
import hashlib
import json

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.document_ingestion import DocumentLibrary
from test_control_panel_restricted_runtime import _auth, _memory, _panel

STATEMENT = "Harbor museum facade coating is vermilion."
QUESTION = "What Harbor museum facade coating?"
CHECKLIST = "Write a short checklist reminder."
ORDINARY = "Keep the checklist concise."
HELLO = "Hello again."


@pytest.mark.parametrize("source_state", ["intact", "tampered", "missing"])
@pytest.mark.parametrize("switch", [False, True])
def test_real_document_answer_reopened_without_history_replay(tmp_path, monkeypatch, source_state, switch):
    monkeypatch.setenv("ELYSIA_CONTEXT_BUDGET_TOKENS", "8192")
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    def reopen(model):
        monkeypatch.setenv("ELYSIA_LOCAL_MODEL", model)
        return _panel(_memory(path), config=config)
    captured = []
    calls = []
    def wire(model, method, endpoint, payload=None):
        calls.append((model.model, endpoint))
        if endpoint == "/api/tags":
            return {"models": [{"name": model.model}]}
        if endpoint == "/api/show":
            return {"model_info": {"general.architecture": "fixture"}}
        assert endpoint == "/api/chat"
        assert payload["model"] == model.model
        envelope = json.loads(payload["messages"][1]["content"])
        captured.append(envelope)
        rows = envelope["context_bundle"]["evidence"]
        if envelope["question"] == QUESTION and rows:
            row = rows[0]
            proposal = {"answer": row["highlights"][0]["text"], "citations": [{
                "source_id": row["source_id"], "revision": row["revision"], "chunk_id": row["chunk_id"]}]}
        elif envelope["question"] == CHECKLIST:
            proposal = {"answer": ORDINARY}
        elif any(m["role"] == "assistant" and STATEMENT in m["content"]
                 for m in envelope["recent_conversation"]):
            proposal = {"answer": STATEMENT}  # Deliberately replay only if leaked via history.
        else:
            proposal = {"answer": HELLO if envelope["question"] == HELLO else "No matching evidence."}
        return {"done": True, "model": model.model, "message": {"content": json.dumps(proposal)}}
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    host = reopen("fixture-a:1")
    library = DocumentLibrary(host._runtime_memory_core())
    receipt = library.import_bytes("facade.txt", STATEMENT.encode())
    assert receipt["status"] == "completed"
    source = receipt["source_id"]
    managed = library.root / receipt["managed_copy"]
    assert managed.read_bytes() == STATEMENT.encode()
    primary = path.read_bytes()
    def post(panel, route, data, *, headers=None):
        return panel.app.test_client().post(route, headers=_auth(panel) if headers is None else headers, json=data)
    created = post(host, "/api/conversations", {"objective": "Review facade"})
    assert created.status_code == 201
    cid = created.get_json()["conversation_id"]
    def ask(panel, question):
        count = len(captured)
        response = post(panel, "/api/chat", {"message": question, "use_local_model": True, "conversation_id": cid})
        assert response.status_code == 200, response.get_json()
        result = response.get_json()
        assert len(captured) == count + 1
        assert result["evidence_supplied"] == captured[-1]["context_bundle"]["evidence"]
        assert result["memory_written"] is False and result["tools_executed"] == []
        assert result["authorization_inherited"] is False
        return result
    initial = ask(host, QUESTION)
    assert initial["reply"] == STATEMENT
    evidence = initial["evidence_supplied"]
    assert len(evidence) == 1 and evidence[0]["source_id"] == source
    assert initial["answer_sources"][0]["chunk_id"] == evidence[0]["chunk_id"]
    assert ask(host, CHECKLIST)["reply"] == ORDINARY
    original = host._conversation_store().get(cid)["messages"]
    assert original[1]["source_references"] == [{
        "source_id": source, "revision": "1", "source_sha256": receipt["sha256"],
        "chunk_id": evidence[0]["chunk_id"], "filename": "facade.txt", "page": "1"}]
    if source_state == "tampered":
        managed.write_bytes(b"changed synthetic source")
    elif source_state == "missing":
        managed.unlink()
    host = reopen("fixture-b:2" if switch else "fixture-a:1")
    before = len(calls)
    denied = post(host, "/api/chat", {"message": HELLO, "use_local_model": True, "conversation_id": cid}, headers={})
    assert denied.status_code == 401 and len(calls) == before
    assert host._conversation_store().get(cid)["messages"] == original
    follow = ask(host, HELLO)
    assert not follow["evidence_supplied"] and not follow["answer_sources"]
    history = captured[-1]["recent_conversation"]
    assert STATEMENT not in [row["content"] for row in history]
    assert QUESTION in [row["content"] for row in history if row["role"] == "user"]
    assert ORDINARY in [row["content"] for row in history if row["role"] == "assistant"]
    assert follow["reply"] == HELLO
    refreshed = ask(host, QUESTION)
    assert STATEMENT not in [row["content"] for row in captured[-1]["recent_conversation"] if row["role"] == "assistant"]
    if source_state == "intact":
        assert refreshed["reply"] == STATEMENT
        assert refreshed["answer_sources"] == initial["answer_sources"]
        assert refreshed["evidence_supplied"] == evidence
    else:
        assert not refreshed["evidence_supplied"] and not refreshed["answer_sources"]
        assert refreshed["reply"] != STATEMENT
    saved = host.app.test_client().get("/api/conversations/" + cid, headers=_auth(host))
    assert saved.status_code == 200
    assert saved.get_json()["conversation"]["messages"][:len(original)] == original
    assert host._conversation_store().get(cid)["messages"][:len(original)] == original
    assert path.read_bytes() == primary
    assert len(captured) == 4 and sum(route == "/api/chat" for _, route in calls) == 4


DOC = "doc_" + "a" * 64
FACT = "fact_" + "b" * 16
DOC_REF = {"source_id": DOC, "chunk_id": DOC + ":document-v1:0", "revision": "1", "source_sha256": "a" * 64}
FACT_ROW = {"fact_id": FACT, "revision": 2, "current": True, "statement": "Current fact $81."}
FACT_REF = {"source_id": FACT, "chunk_id": FACT, "revision": "2", "source_sha256": hashlib.sha256(FACT_ROW["statement"].encode()).hexdigest()}


def assistant(content, refs=None):
    return {"role": "assistant", "content": content, **({"source_references": refs} if refs is not None else {})}


@pytest.mark.parametrize("refs", [
    [DOC_REF], [FACT_REF, DOC_REF], [DOC_REF, FACT_REF],
    [DOC_REF, {**DOC_REF, "chunk_id": DOC + ":document-v1:1"}],
    [DOC_REF, DOC_REF], [{**DOC_REF, "revision": "garbled"}],
    [{**DOC_REF, "chunk_id": "other"}], [{"source_id": DOC}], {"source_id": DOC},
])
@pytest.mark.parametrize("bundle", [{}, {"project_ambiguity": {"status": "ambiguous"}}, {"evidence_budget": {"status": "incomplete"}}])
def test_cited_history_and_bounded_echo_filter(refs, bundle):
    original = assistant("Facade coating estimate $193, vermilion.", refs)
    exact = assistant("Earlier answer: Facade coating estimate $193, vermilion.")
    numeric = assistant("It costs 193 dollars.")
    irrelevant = assistant("Meet in room 193.")
    human = {"role": "user", "content": original["content"], "source_references": [DOC_REF]}
    ordinary = assistant("Keep the checklist concise.", [])
    active = assistant(FACT_ROW["statement"], [FACT_REF])
    stale = assistant("Old fact $45.", [{**FACT_REF, "revision": "1"}])
    messages = [original, exact, numeric, irrelevant, human, ordinary, active, stale]
    snapshot = copy.deepcopy(messages)
    result = chat.review_fact_history(messages, lambda: [FACT_ROW], window=8, bundle=bundle)
    expected = [irrelevant, human, ordinary] + ([] if bundle else [active])
    assert [m for m, _ in result] == expected
    if not bundle:
        assert result[-1][1] == {FACT: (2, FACT_REF["source_sha256"])}
    assert messages == snapshot


def test_replay_window_does_not_refill_or_unboundedly_censor():
    old = assistant("Coating estimate $193.", [DOC_REF])
    echo = assistant("It costs $193.")
    unrelated = assistant("Hello.")
    user = {"role": "user", "content": "Next question"}
    messages = [unrelated, old, user, echo]
    assert [m for m, _ in chat.review_fact_history(messages, None, window=2)] == [user]
    # Outside the bounded review window: not a semantic or indefinite censor.
    assert [m for m, _ in chat.review_fact_history([old, unrelated, user, unrelated, echo], None, window=2)] == [unrelated, echo]
