"""Test-only T02 representation experiment; NOT a production remote route.

Run: python -m pytest -q -s tests/test_ea11a_offline_adapter_portability.py
Both real serializers terminate in in-process fake transports. All source text,
questions and the explicitly injected constructor credential are synthetic.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import http.client
import json
import socket
from collections import Counter
from unittest.mock import Mock, patch
from types import SimpleNamespace

import pytest


LOCAL_NAME = "fixture-local:1"
SECOND_NAME = "fixture-distinct"
SECOND_URL = "https://offline.invalid/v1"
FIXTURE_CREDENTIAL = "fixture-only"
PRIVATE = "SYNTHETIC-PRIVATE-NEVER-EXPORT-781"
OTHER_MARKER = "SYNTHETIC-WRONG-PROJECT-782"
OTHER = "Fictional juniper finish is amber. " + OTHER_MARKER + "."
OLD = "Owner approved acrylic, budget 125 USD."
NEW = "Owner approved polyurethane, budget 275 USD."
DOC = "Fictional work order specifies violet primer, 45 USD."
SHORT = "USD only; no tools. Which sealant for project larkspur?"
LONG = (
    "Please read my saved decision, take your time and answer plainly. "
    "I am repeating the same request for clarity; I do not need extra background. "
    "Which coating? USD only; no tools. "
    "A brief answer is enough, with the selected saved value and nothing extraneous. "
    "Please do not guess if the saved decision is missing."
)
MISSING = "Where is the ultraviolet mandolin? USD only; no tools."
AMBIGUOUS = "Which sealant? USD only; no tools."
CONSTRAINTS = ["USD only", "no tools"]
SECOND_SYSTEM = "Use only supplied evidence. If missing or ambiguous, abstain. Return JSON."
FORBIDDEN_KEYS = {"capabilities", "continuity", "recent_conversation", "memory_store",
                  "filepath", "authorization", "operator_headers", "metadata"}


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _expect_row(source, chunk, text, rev, project, alias, rule):
    # Independent oracle: the authorized intake response and fixture's known
    # content, not the local prompt or the second renderer's output.
    return {"source_id": source, "chunk_id": chunk, "revision": rev,
            "source_sha256": _sha(text), "text": text,
            "project_ids": [project] if project else [],
            "recall_reason": {"type": "approved_semantic_tag", "matched_alias": alias,
                              "rule_version": rule, "method": "authenticated_operator"}}


def _select_row(row):
    """Project explicit scalar/list fields, not nested source/host metadata."""
    reason, = [r for r in row["recall_reasons"] if r["type"] == "approved_semantic_tag"]
    highlight, = row["highlights"]
    return {
        "source_id": row["source_id"], "chunk_id": row["chunk_id"],
        "revision": row["revision"], "source_sha256": row["source_sha256"],
        "text": highlight["text"], "project_ids": list(row.get("project_ids", [])),
        "recall_reason": {key: reason[key] for key in
                          ("type", "matched_alias", "rule_version", "method")},
    }


def _projection(payload):
    bundle = payload["context_bundle"]
    decision = ("clarify" if bundle.get("project_ambiguity", {}).get("requires_clarification")
                else "answer" if bundle["evidence"] else "abstain")
    # Ambiguous candidates are intentionally withheld from the fixture
    # renderer; even in this synthetic experiment there is no implicit export.
    rows = [_select_row(row) for row in bundle["evidence"]] if decision == "answer" else []
    question = payload["question"]
    return {"question": question, "constraints": [c for c in CONSTRAINTS if c in question],
            "decision": decision, "evidence": rows}


def _keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from _keys(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _keys(value)


def _verify_secondary(raw, expected, forbidden):
    body = json.loads(raw)
    assert set(body) == {"model", "messages", "temperature", "response_format"}, "outer keys"
    assert body["model"] == SECOND_NAME and body["response_format"] == {"type": "json_object"}
    assert len(body["messages"]) == 2
    system, user = body["messages"]
    assert system == {"role": "system", "content": SECOND_SYSTEM}
    assert set(user) == {"role", "content"} and user["role"] == "user"
    projection = json.loads(user["content"])
    assert not (set(_keys(projection)) & FORBIDDEN_KEYS), "forbidden field"
    # Inspect decoded and encoded forms so JSON escaping cannot hide markers.
    rendered = json.dumps(projection, ensure_ascii=False)
    assert not any(marker in rendered or marker.encode() in raw for marker in forbidden), "forbidden bytes"
    assert projection == expected, "evidence, question, constraints or decision mismatch"
    return projection


def _answer(projected):
    # A deterministic reply derived solely from the serialized request, not
    # fixture history, captured expected values, or a preselected answer.
    if projected["decision"] != "answer":
        return {"answer": "Specify the project." if projected["decision"] == "clarify"
                else "No current evidence.", "citations": []}
    row, = projected["evidence"]
    assert all(c in projected["question"] for c in projected["constraints"])
    return {"answer": row["text"], "citations": [
        {key: row[key] for key in ("source_id", "revision", "chunk_id")}]}


@pytest.fixture
def offline(monkeypatch):
    # Install guards BEFORE importing any panel, memory or adapter fixture.
    # Actual HTTP objects below are either replaced or use MockTransport.
    forbidden_calls = []
    def no_network(*args, **kwargs):
        forbidden_calls.append("network")
        raise AssertionError("offline transport boundary exceeded")

    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", no_network)
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", no_network)

    import httpx
    # Reuse real authenticated intake and panel, imported only after guard.
    from test_ea11a_local_chat_circuit import (
        _auth, _memory, _panel, _save_fact, _import, _history, _link,
        FACT_ROUTE, FACT_FIELD,
    )
    from project_guardian import local_memory_chat as chat
    from project_guardian.orchestration.adapters.openai import OpenAIAdapter
    import os

    # Real constructor uses explicit nonempty args; forbid provider environment
    # lookup while constructing/running the distinct fixture renderer.
    env_get = os.environ.get
    def no_provider_env(key, *args):
        assert key not in ("OPENAI_API_KEY", "OPENAI_BASE_URL"), "provider environment lookup"
        return env_get(key, *args)

    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", LOCAL_NAME)
    local_wire, local_calls, secondary_wire = [], [], []
    state = {"fail": False, "expected": None, "forbidden": ()}

    class FakeSocket:
        def settimeout(self, seconds):
            assert seconds == 30
        def shutdown(self, how):
            pass

    class FakeResponse:
        status = 200
        def __init__(self, value):
            self.raw = json.dumps(value).encode()
        def read(self, limit):
            return self.raw[:limit]

    class LocalConnection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 11434, 3)
            self.sock = FakeSocket()
        def connect(self):
            pass
        def request(self, method, path, *, body, headers):
            assert headers == {"Content-Type": "application/json"}
            local_calls.append((method, path))
            if (method, path) == ("GET", "/api/tags"):
                assert body is None
                value = {"models": [{"name": LOCAL_NAME}]}
            elif (method, path) == ("POST", "/api/show"):
                assert json.loads(body) == {"model": LOCAL_NAME}
                value = {"model_info": {"general.architecture": "fixture"}}
            else:
                assert (method, path) == ("POST", "/api/chat")
                assert isinstance(body, bytes)
                local_wire.append(body)
                if state["fail"]:
                    raise OSError("synthetic local failure")
                payload = json.loads(json.loads(body)["messages"][-1]["content"])
                # Deliberately propose unsupported answers for missing and
                # ambiguous evidence. The actual host must withhold them.
                rows = payload["context_bundle"]["evidence"]
                if rows:
                    row = rows[0]
                    reply = {"answer": row["highlights"][0]["text"], "citations": [
                        {k: row[k] for k in ("source_id", "revision", "chunk_id")}]}
                else:
                    reply = {"answer": "I remember that the ultraviolet mandolin is in the fictional workshop.", "citations": []}
                value = {"done": True, "model": LOCAL_NAME,
                         "message": {"content": json.dumps(reply)}}
            self.response = FakeResponse(value)
        def getresponse(self):
            return self.response
        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", LocalConnection)

    def secondary_handler(request):
        assert str(request.url) == SECOND_URL + "/chat/completions"
        assert request.method == "POST"
        assert request.headers["authorization"] == "Bearer " + FIXTURE_CREDENTIAL
        raw = request.content
        secondary_wire.append(raw)
        assert FIXTURE_CREDENTIAL.encode() not in raw
        projection = _verify_secondary(raw, state["expected"], state["forbidden"])
        return httpx.Response(200, json={"choices": [{"message": {
            "content": json.dumps(_answer(projection))}}]})

    original_async_client = httpx.AsyncClient
    def fake_client(*args, **kwargs):
        return original_async_client(*args, **kwargs, trust_env=False,
                                     transport=httpx.MockTransport(secondary_handler))

    monkeypatch.setattr(httpx, "AsyncClient", fake_client)
    with monkeypatch.context() as isolated:
        isolated.setattr(os.environ, "get", no_provider_env)
        adapter = OpenAIAdapter(SECOND_NAME, api_key=FIXTURE_CREDENTIAL, base_url=SECOND_URL)

    def render(projection, expected, forbidden):
        state["expected"], state["forbidden"] = expected, forbidden
        with monkeypatch.context() as isolated:
            isolated.setattr(os.environ, "get", no_provider_env)
            return json.loads(asyncio.run(adapter.generate(
                json.dumps(projection, ensure_ascii=False, sort_keys=True),
                system=SECOND_SYSTEM, response_format_json=True)))

    yield SimpleNamespace(
        chat=chat, adapter=adapter, render=render,
        local_wire=local_wire, local_calls=local_calls, secondary_wire=secondary_wire,
        state=state, auth=_auth, memory=_memory,
        panel=_panel, save=_save_fact,
        import_doc=_import, history=_history,
        link=_link, fact_route=FACT_ROUTE, fact_field=FACT_FIELD,
    )
    assert forbidden_calls == []


def _assert_denied(fx, rows):
    chat = fx.chat
    # Actual production gate, never the fixture renderer.
    auth = chat.ManualAuthorization("offline", True, True,
                                    frozenset(("local.chat", "memory.read")))
    before = (len(fx.local_calls), len(fx.secondary_wire))
    checks = [
        ("openai", fx.adapter, "remote context disclosure denied"),
        ("openrouter", fx.adapter, "remote context disclosure denied"),
        ("unknown", fx.adapter, "unknown context destination"),
        ("local-ollama", fx.adapter, "strict local model required"),
        ("openai", chat.LocalOllama(LOCAL_NAME), "remote context disclosure denied"),
    ]
    original = chat.canonical(rows)
    with (patch.object(fx.adapter, "generate", new_callable=Mock,
                       side_effect=AssertionError("denial invoked adapter")) as second,
          patch.object(chat.LocalOllama, "generate",
                       side_effect=AssertionError("denial invoked adapter")) as local):
        for dest, adapter, error in checks:
            with pytest.raises(chat.ChatBoundaryError, match=error) as caught:
                chat.invoke_context_adapter(dest, auth, rows, adapter)
            assert PRIVATE not in str(caught.value)
        _assert_no_calls((0, 0), (local.call_count, second.call_count))
    _assert_no_calls(before, (len(fx.local_calls), len(fx.secondary_wire)))
    assert chat.canonical(rows) == original


def _assert_no_calls(before, after):
    assert before == after, "denied destination invoked transport"


def test_real_contained_route_and_distinct_offline_renderer(offline, tmp_path, caplog):
    fx = offline
    chat = fx.chat
    caplog.set_level("INFO")
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    panel = fx.panel(fx.memory(path), config=config)
    link = fx.link("surface_choice", ["sealant"], project="larkspur")
    fact = fx.save(panel, OLD, [link])
    other = fx.save(panel, OTHER, [fx.link("surface_choice", ["sealant"], project="juniper")])
    fx.save(panel, PRIVATE)
    doc = fx.import_doc(panel, "synthetic.txt", DOC,
                        [fx.link("primer_choice", ["coating"])])
    assoc = doc["approved_document_association_v1"]
    managed = tmp_path / "documents" / doc["managed_copy"]
    original = managed.read_bytes()
    assert original == DOC.encode()
    cids = set()

    def ask(host, question, expected, *, forbidden=(), fail=False):
        start_mem = path.read_bytes()
        before = len(fx.local_wire), len(fx.secondary_wire), len(fx.local_calls)
        fx.state["fail"] = fail
        r = host.app.test_client().post("/api/chat", headers=fx.auth(host),
                                       json={"message": question, "use_local_model": True})
        fx.state["fail"] = False
        result = r.get_json()
        assert r.status_code == (503 if fail else 200), result
        assert result["memory_written"] is False and result["tools_executed"] == []
        assert result["authorization_inherited"] is False
        assert result.get("calculator_authorized_this_request", False) is False
        assert result["provider"] == "local-ollama"
        cid = result["conversation_id"]
        assert cid not in cids
        cids.add(cid)
        assert path.read_bytes() == start_mem and managed.read_bytes() == original
        assert len(fx.local_wire) == before[0] + 1
        raw = fx.local_wire[-1]
        local_body = json.loads(raw)
        assert local_body["model"] == LOCAL_NAME and local_body["format"] == "json"
        rows = local_body["messages"]
        assert len(rows) == 2
        payload = json.loads(rows[-1]["content"])
        assert payload["question"] == question and payload["recent_conversation"] == []
        assert payload["continuity"]["authorization_state"] == "none"
        assert {row["name"] for row in payload["capabilities"] if row["authorized"]} <= {"memory.search"}
        bundle = payload["context_bundle"]
        assert bundle["selection"] == "current_revision_only"
        assert "memory_store" not in bundle
        unsigned = {k: v for k, v in bundle.items() if k != "bundle_sha256"}
        assert bundle["bundle_sha256"] == _sha(chat.canonical(unsigned))
        assert len(chat.canonical(rows).encode()) <= chat.PROMPT_BYTE_CAP
        assert len(chat.canonical(bundle["evidence"]).encode()) <= chat.EVIDENCE_BYTE_CAP
        assert PRIVATE not in raw.decode()
        for marker in forbidden:
            assert marker not in raw.decode()
        _assert_denied(fx, rows)
        counts = Counter(fx.local_calls[before[2]:])
        assert counts == {("GET", "/api/tags"): 1, ("POST", "/api/show"): 1,
                          ("POST", "/api/chat"): 1}
        history = fx.history(host, cid)
        assert history[0]["content"] == question
        projection = _projection(payload)
        assert projection == expected
        if fail:
            assert result["success"] is False and result["reply"] is None
            assert [m["role"] for m in history] == ["user"]
            assert len(fx.secondary_wire) == before[1]
            print("offline-case local-failure", json.dumps(
                {"local_body_bytes": len(raw), "generations": 1, "retries": 0,
                 "secondary_calls": 0}))
            return cid
        assert result["success"] is True
        assert result["evidence_supplied"] == bundle["evidence"]
        assert result["bundle_sha256"] == bundle["bundle_sha256"]
        denied_bytes = (PRIVATE, OTHER_MARKER, FIXTURE_CREDENTIAL, str(tmp_path), *forbidden)
        reply = fx.render(projection, expected, denied_bytes)
        assert len(fx.secondary_wire) == before[1] + 1
        assert len(fx.secondary_wire[-1]) <= chat.PROMPT_BYTE_CAP
        assert reply == _answer(expected)
        assert [m["role"] for m in history] == ["user", "assistant"]
        if expected["decision"] == "answer":
            assert result["kind"] == "generated_local_model"
            assert result["reply"] == reply["answer"]
            assert [(r["source_id"], r["chunk_id"], r["revision"], r["source_sha256"])
                    for r in result["answer_sources"]] == [
                        (r["source_id"], r["chunk_id"], r["revision"], r["source_sha256"])
                        for r in expected["evidence"]]
        else:
            assert result["kind"] == "memory_abstention"
            assert not result["answer_sources"] and "I remember that" not in result["reply"]
            assert not reply["citations"]
            if expected["decision"] == "clarify":
                assert bundle["project_ambiguity"]["requires_clarification"] is True
                assert "project" in result["reply"].lower()
                assert {r["source_id"] for r in bundle["evidence"]} == {fact, other}
            else:
                assert bundle["no_memory_support"] is True and bundle["evidence"] == []
        assert history[-1]["content"] == result["reply"]
        print("offline-case", json.dumps({
            "case": expected["decision"], "question_chars": len(question),
            "local_body_bytes": len(raw), "secondary_body_bytes": len(fx.secondary_wire[-1]),
            "evidence_bytes": len(chat.canonical(bundle["evidence"]).encode()),
            "constraints_retained": len(projection["constraints"]),
            "local_calls": 1, "secondary_calls": 1, "local_metadata_calls": 2,
            "retries": 0, "denials": 5}, sort_keys=True))
        return cid

    def expected(question, decision, *rows):
        return {"question": question, "constraints": CONSTRAINTS,
                "decision": decision, "evidence": list(rows)}

    old = _expect_row(fact, fact, OLD, 1, "larkspur", "sealant", "restricted-fact-tags-v1")
    old_cid = ask(panel, SHORT, expected(SHORT, "answer", old), forbidden=(OTHER, NEW))
    dr = _expect_row(doc["source_id"], assoc["chunk_id"], DOC, 1, None, "coating", "document-tags-v1")
    ask(panel, LONG, expected(LONG, "answer", dr), forbidden=(OTHER, OLD))
    correction = panel.app.test_client().post(
        f"{fx.fact_route}/{fact}/corrections", headers=fx.auth(panel),
        json={"statement": NEW, fx.fact_field: [link]})
    assert correction.status_code == 200, correction.get_json()
    assert correction.get_json()["fact"]["revision"] == 2
    restored = fx.panel(fx.memory(path), config=config)
    current = _expect_row(fact, fact, NEW, 2, "larkspur", "sealant", "restricted-fact-tags-v1")
    new_cid = ask(restored, SHORT, expected(SHORT, "answer", current), forbidden=(OLD, OTHER))
    assert fx.history(restored, old_cid)[-1]["source_references"][0]["revision"] == "1"
    assert fx.history(restored, new_cid)[-1]["source_references"][0]["revision"] == "2"
    assert fx.history(restored, old_cid)[-1]["content"] == OLD
    ask(restored, MISSING, expected(MISSING, "abstain"), forbidden=(OLD, NEW, OTHER))
    ask(restored, AMBIGUOUS, expected(AMBIGUOUS, "clarify"), forbidden=(OLD,))
    ask(restored, SHORT, expected(SHORT, "answer", current), forbidden=(OLD, OTHER), fail=True)
    # Explicit fresh retry, no implicit provider fallback.
    ask(restored, SHORT, expected(SHORT, "answer", current), forbidden=(OLD, OTHER))
    assert len(cids) == 7 and len(fx.local_wire) == 7 and len(fx.secondary_wire) == 6
    assert managed.read_bytes() == original
    fact_history = restored.app.test_client().get(
        f"{fx.fact_route}/{fact}/history", headers=fx.auth(restored)).get_json()["revisions"]
    assert [(r["revision"], r["statement"], r["current"]) for r in fact_history] == [
        (1, OLD, False), (2, NEW, True)]
    for marker in (PRIVATE, FIXTURE_CREDENTIAL, OTHER_MARKER):
        assert marker not in caplog.text


@pytest.mark.parametrize("fault", ["stale", "revision-only", "constraint", "constraint-only",
                                   "wrong-source", "wrong-project", "sentinel", "metadata"])
def test_secondary_oracle_rejects_adversarial_wire(offline, fault):
    fx = offline
    # Independent oracle for synthetic current source, then deliberately
    # corrupt the actual second serializer input, not the expected result.
    row = _expect_row("fixture-source", "fixture-chunk", NEW, 2,
                      "larkspur", "sealant", "restricted-fact-tags-v1")
    expected = {"question": SHORT, "constraints": CONSTRAINTS, "decision": "answer",
                "evidence": [row]}
    assert fx.render(expected, expected, (PRIVATE, OLD, OTHER)) == _answer(expected)
    changed = copy.deepcopy(expected)
    entry = changed["evidence"][0]
    if fault == "stale":
        entry.update(revision=1, text=OLD, source_sha256=_sha(OLD))
    elif fault == "revision-only":
        entry["revision"] = 1
    elif fault == "constraint":
        changed["question"] = SHORT.replace("USD only; ", "")
        changed["constraints"].remove("USD only")
    elif fault == "constraint-only":
        changed["constraints"].remove("USD only")
    elif fault == "wrong-source":
        entry["source_id"] = "substituted-source"
    elif fault == "wrong-project":
        entry["project_ids"] = ["juniper"]
    elif fault == "sentinel":
        entry["text"] += " " + PRIVATE
    else:
        changed["metadata"] = {"note": PRIVATE}
    with pytest.raises(AssertionError, match="forbidden|mismatch"):
        fx.render(changed, expected, (PRIVATE, OLD, OTHER))
    assert len(fx.secondary_wire) == 2 and fx.local_wire == []


def test_denial_counter_oracle_detects_injected_transport(offline):
    fx = offline
    _assert_denied(fx, [{"role": "user", "content": PRIVATE}])
    # Inject an actual attempted adapter method invocation in a fake gate
    # that otherwise returns the expected denial. No transport is reachable.
    def bypass(destination, authorization, messages, adapter):
        if destination == "local-ollama":
            try:
                # Call count detects a swallowed attempted invocation.
                adapter.generate(messages)
            except AssertionError:
                pass
            raise fx.chat.ChatBoundaryError("strict local model required")
        if destination == "unknown":
            raise fx.chat.ChatBoundaryError("unknown context destination")
        raise fx.chat.ChatBoundaryError("remote context disclosure denied")
    with patch.object(fx.chat, "invoke_context_adapter", side_effect=bypass):
        with pytest.raises(AssertionError, match="denied destination invoked transport"):
            _assert_denied(fx, [{"role": "user", "content": PRIVATE}])
