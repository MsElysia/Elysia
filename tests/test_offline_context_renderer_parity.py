"""#234 C/D: offline rendering contract, not a second production adapter.

Two independent encodings of explicitly public fictional fixture evidence.
The normal authenticated contained chat and Ollama serialization are real;
the HTTP connection is inert. The alternate renderer is only a pure test
function. It is never registered, invoked through a provider, or given private
fixture material. No inference, backend-equivalence or disclosure authority
is established by these tests.
"""
from __future__ import annotations

import copy
import json
import logging
import socket
import sys

import pytest

from tests.test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import local_memory_chat as chat

MODEL = "offline-public-fixture"
FACTS = "/api/restricted/v1/facts"
PUBLIC_OLD = "The saved price for Atlas was $125."
PUBLIC_NEW = "The saved price for Atlas was $275."
PUBLIC_UNRELATED = "A fictional observatory recorded Saturn."
SHORT = "What price did I save for Atlas? Exclude freight."
LONG = ("Please give only the recorded value, without extra explanation. " * 10
        + "What price did I save for Atlas?")
CONSTRAINTS = ["Quote the current amount exactly.", "Do not include freight."]


def _open(root):
    return _panel(_memory(root / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(root),
    })


def _save(panel, statement, source=None):
    response = panel.app.test_client().post(
        FACTS + (f"/{source}/corrections" if source else ""),
        headers=_auth(panel), json={"statement": statement},
    )
    assert response.status_code == (200 if source else 201), response.get_json()
    return response.get_json()["fact"]


@pytest.fixture
def wire(monkeypatch):
    """Record bytes after the real LocalOllama._request serializer, no I/O."""
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", MODEL)
    monkeypatch.delenv("ELYSIA_LOCAL_REVIEW_MODEL", raising=False)
    def forbid(*args, **kwargs):
        pytest.fail("Unexpected live socket or DNS use")
    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, forbid)
    monkeypatch.setattr(socket, "create_connection", forbid)
    monkeypatch.setattr(socket, "getaddrinfo", forbid)
    calls, generations, replies = [], [], []

    class Reply:
        def __init__(self, status, obj):
            self.status = status
            self.raw = json.dumps(obj).encode("utf-8")
        def read(self, limit):
            return self.raw[:limit]

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1" and port == 11434
            self.sock = self
        def connect(self):
            pass
        def settimeout(self, timeout):
            pass
        def shutdown(self, how):
            pass
        def close(self):
            pass
        def request(self, method, route, body=None, headers=None):
            calls.append((method, route))
            if (method, route) == ("GET", "/api/tags"):
                assert body is None
                self.response = Reply(200, {"models": [{"name": MODEL}]})
            elif (method, route) == ("POST", "/api/show"):
                assert json.loads(body) == {"model": MODEL}
                self.response = Reply(200, {"model_info": {"general.architecture": "fixture"}})
            else:
                assert (method, route) == ("POST", "/api/chat")
                assert isinstance(body, bytes) and headers == {"Content-Type": "application/json"}
                payload = json.loads(body)
                assert payload["model"] == MODEL and payload["stream"] is False
                assert payload["format"] == "json"
                generations.append((body, payload["messages"]))
                assert replies, "Unplanned generation"
                status, value = replies.pop(0)
                self.response = Reply(status, {"done": True, "done_reason": "stop",
                    "model": MODEL, "message": {"content": json.dumps(value)}})
        def getresponse(self):
            return self.response

    monkeypatch.setattr(chat.http.client, "HTTPConnection", Connection)
    return calls, generations, replies


def _source_rows(bundle):
    # Select the authoritative evidence fields required for cross-renderer
    # parity, preserving passage order and exact text, not just keywords.
    return [{"source_id": item["source_id"], "revision": item["revision"],
             "chunk_id": item["chunk_id"],
             "passages": [h["text"] for h in item["highlights"]]}
            for item in bundle["evidence"]]


def _alternate_public_renderer(question, constraints, bundle):
    """Different role-labelled line protocol; pure, test-only, no transport."""
    fields = [
        ("request", question),
        *[("constraint", c) for c in constraints],
        *[("source", {"id": row["source_id"], "version": row["revision"],
                     "chunk": row["chunk_id"], "quotes": row["passages"]})
          for row in _source_rows(bundle)],
    ]
    return ("READER: use supplied current quotes; preserve every constraint.\n"
            + "\n".join(label + "\t" + json.dumps(value, ensure_ascii=False)
                        for label, value in fields)).encode("utf-8")


def _decode_alternate(data):
    """Decode the alternate wire independently of the rendering function."""
    lines = data.decode("utf-8").splitlines()
    assert lines[0] == "READER: use supplied current quotes; preserve every constraint."
    decoded = {"question": None, "constraints": [], "rows": []}
    for line in lines[1:]:
        tag, encoded = line.split("\t", 1)
        value = json.loads(encoded)
        if tag == "request":
            assert decoded["question"] is None
            decoded["question"] = value
        elif tag == "constraint":
            decoded["constraints"].append(value)
        else:
            assert tag == "source"
            assert set(value) == {"id", "version", "chunk", "quotes"}
            decoded["rows"].append({"source_id": value["id"],
                "revision": value["version"], "chunk_id": value["chunk"],
                "passages": value["quotes"]})
    assert decoded["question"] is not None
    return decoded


def _decode_ollama(messages):
    assert [row["role"] for row in messages] == ["system", "user"]
    assert "Current durable memory" in messages[0]["content"]
    payload = json.loads(messages[1]["content"])
    assert payload["recent_conversation"] == []
    assert payload["continuity"]["authorization_state"] == "none"
    assert all(not row["authorized"] for row in payload["capabilities"]
               if row.get("name") in ("calculator.labor", "local.documents.search"))
    bundle = payload["context_bundle"]
    assert "memory_store" not in bundle
    return {"question": payload["question"], "constraints": payload["continuity"]["constraints"],
            "rows": _source_rows(bundle)}


def _assert_parity(local, alternate, expected):
    # Both encodings must satisfy the independently known fixture contract,
    # not merely agree with each other (which could hide a shared omission).
    assert local == expected
    assert alternate == expected


def test_public_renderers_short_long_and_corrected_reopen(tmp_path, wire, monkeypatch):
    calls, generations, replies = wire
    panel = _open(tmp_path)
    source = _save(panel, PUBLIC_OLD)
    _save(panel, PUBLIC_UNRELATED)
    stale_alternate_bytes = None
    projections = []
    real_project = chat.project_context_for_destination

    def project(destination, authorization, messages):
        assert destination == "local-ollama"
        projected = real_project(destination, authorization, messages)
        projections.append(copy.deepcopy(projected))
        return projected

    monkeypatch.setattr(chat, "project_context_for_destination", project)
    for question, text, revision in ((SHORT, PUBLIC_OLD, 1), (LONG, PUBLIC_OLD, 1),
                                      (SHORT, PUBLIC_NEW, 2)):
        assert 0 < len(question) <= 800
        if revision == 2:
            corrected = _save(panel, PUBLIC_NEW, source["fact_id"])
            assert corrected["fact_id"] == source["fact_id"] and corrected["revision"] == 2
            panel = _open(tmp_path)
        store = panel._conversation_store()
        cid = store.create(objective="Report a fictional public exhibit price")["conversation_id"]
        store.update_task_fields(cid, {"constraints": CONSTRAINTS})
        assert store.get(cid)["messages"] == []
        # Independently retrieve using the actual canonical builder before
        # the real route performs its own retrieval for Ollama.
        adapter = panel._restricted_adapter()
        bundle = chat.build_context_from_adapter(adapter, question, _auth(panel))
        rows = _source_rows(bundle)
        assert len(rows) == 1
        current = rows[0]
        expected = {"question": question, "constraints": CONSTRAINTS, "rows": [{
            "source_id": source["fact_id"], "revision": revision,
            "chunk_id": source["fact_id"], "passages": [text],
        }]}
        assert rows == expected["rows"], "Unexpected or nonpublic evidence; do not render"
        assert len(chat.canonical(bundle["evidence"]).encode("utf-8")) <= chat.EVIDENCE_BYTE_CAP
        assert len(bundle["evidence"]) <= chat.EVIDENCE_ITEM_CAP
        constraints = store.get(cid)["constraints"]
        assert constraints == CONSTRAINTS
        alternate_bytes = _alternate_public_renderer(question, constraints, bundle)
        alternate = _decode_alternate(alternate_bytes)
        before_memory = (tmp_path / "memory.json").read_bytes()
        before_calls = len(calls)
        before_generation = len(generations)
        replies.append((200, {"answer": text, "citations": [{
            "source_id": current["source_id"], "revision": revision,
        }]}))
        response = panel.app.test_client().post("/api/chat", headers=_auth(panel),
            json={"conversation_id": cid, "message": question, "use_local_model": True})
        assert response.status_code == 200, response.get_json()
        result = response.get_json()
        assert result["reply"] == text and result["memory_written"] is False
        assert not result["tools_executed"]
        assert result["answer_sources"][0]["source_id"] == source["fact_id"]
        assert str(result["answer_sources"][0]["revision"]) == str(revision)
        assert (tmp_path / "memory.json").read_bytes() == before_memory
        assert len(generations) == before_generation + 1 and not replies
        assert sum(route == "/api/chat" for _, route in calls[before_calls:]) == 1
        body, messages = generations[-1]
        assert len(projections) == len(generations) and projections[-1] == messages
        local = _decode_ollama(messages)
        _assert_parity(local, alternate, expected)
        prompt_bytes = len(chat.canonical(messages).encode("utf-8"))
        assert prompt_bytes <= chat.PROMPT_BYTE_CAP
        assert len(alternate_bytes) <= chat.PROMPT_BYTE_CAP
        assert PUBLIC_UNRELATED.encode() not in body and PUBLIC_UNRELATED.encode() not in alternate_bytes
        assert b"memory.json" not in body and b"memory.json" not in alternate_bytes
        print(f"public revision={revision} question_chars={len(question)} ollama_prompt_bytes={prompt_bytes} "
              f"ollama_wire_bytes={len(body)} alternate_bytes={len(alternate_bytes)} "
              f"generation_calls=1 retries=0")
        if revision == 2:
            assert PUBLIC_OLD.encode() not in body and PUBLIC_OLD.encode() not in alternate_bytes
            assert stale_alternate_bytes is not None and b"$125" in stale_alternate_bytes
            # Decode the actual pre-correction alternate bytes, rather than
            # constructing a fictional mismatch at the equality assertion.
            stale = _decode_alternate(stale_alternate_bytes)
            assert stale["question"] == local["question"] and stale["constraints"] == CONSTRAINTS
            with pytest.raises(AssertionError):
                _assert_parity(local, stale, expected)
            dropped_messages = copy.deepcopy(messages)
            dropped_payload = json.loads(dropped_messages[1]["content"])
            dropped_payload["continuity"]["constraints"].pop()
            dropped_messages[1]["content"] = chat.canonical(dropped_payload)
            dropped = _decode_ollama(dropped_messages)
            assert dropped["constraints"] == CONSTRAINTS[:-1]
            with pytest.raises(AssertionError):
                _assert_parity(dropped, alternate, expected)
            with pytest.raises(AssertionError):
                _assert_parity(dropped, dropped, expected)
        elif question == SHORT:
            stale_alternate_bytes = alternate_bytes
        # Reopen the normal durable conversation, not a fake context cache.
        reopened = _open(tmp_path)._conversation_store().get(cid)
        assert reopened["constraints"] == CONSTRAINTS
        assert reopened["messages"][-1]["content"] == text


PRIVATE_FACT = "Fictional private-ruby inventory marker: cerulean."
PRIVATE_QUESTION = "What fictional private-ruby inventory marker did I save?"
PRIVATE_CONSTRAINT = "Synthetic confidential constraint: amber-quill."
PRIVATE_HISTORY = "Synthetic unrelated private conversation: moss-lantern."
PRIVATE_RETRY = "Synthetic rejected-local reply: velvet-comet."
PRIVATE_DESTINATION = "unknown-destination-private-saffron"


def _deny_before_serialization(monkeypatch, messages, caplog):
    """Invoke real admission with a sink that must never receive a payload."""
    auth = chat.ManualAuthorization("synthetic-local-request", True, True,
                                   frozenset({"local.chat", "memory.read"}))
    class NeverAdapter:
        def generate(self, *args, **kwargs):
            pytest.fail("Unapproved renderer reached")
    real_canonical = chat.canonical
    serialization_calls = []
    def spy(value):
        serialization_calls.append(type(value))
        return real_canonical(value)
    with monkeypatch.context() as scoped:
        scoped.setattr(chat, "canonical", spy)
        for destination in ("openai", "openrouter", PRIVATE_DESTINATION):
            with pytest.raises(chat.ChatBoundaryError):
                chat.project_context_for_destination(destination, auth, messages)
            with pytest.raises(chat.ChatBoundaryError) as denial:
                chat.invoke_context_adapter(destination, auth, messages, NeverAdapter())
            assert PRIVATE_DESTINATION not in str(denial.value)
            assert all(marker not in str(denial.value) for marker in
                       (PRIVATE_FACT, PRIVATE_QUESTION, PRIVATE_CONSTRAINT, PRIVATE_RETRY, PRIVATE_HISTORY))
        with pytest.raises(chat.ChatBoundaryError, match="strict local model required"):
            chat.invoke_context_adapter("local-ollama", auth, messages, NeverAdapter())
        no_read = chat.ManualAuthorization("synthetic-denied", True, True, frozenset({"local.chat"}))
        with pytest.raises(chat.ChatBoundaryError, match="memory.read"):
            chat.invoke_context_adapter("local-ollama", no_read, messages, chat.LocalOllama(MODEL))
    assert serialization_calls == []
    assert all(marker not in caplog.text for marker in
               (PRIVATE_FACT, PRIVATE_QUESTION, PRIVATE_CONSTRAINT, PRIVATE_RETRY,
                PRIVATE_HISTORY, PRIVATE_DESTINATION))


@pytest.mark.parametrize("retry", [False, True])
def test_private_failed_local_and_retry_deny_destinations(tmp_path, monkeypatch, wire, caplog, capsys, retry):
    caplog.set_level(logging.DEBUG)
    calls, generations, replies = wire
    panel = _open(tmp_path)
    _save(panel, PRIVATE_FACT)
    store = panel._conversation_store()
    cid = store.create(objective="Synthetic confidential inventory")["conversation_id"]
    store.update_task_fields(cid, {"constraints": [PRIVATE_CONSTRAINT]})
    store.append_message(cid, role="user", content=PRIVATE_HISTORY)
    headers = _auth(panel)
    # An ordinary local failure or the real authorized-document retry path.
    # The alternate public renderer is replaced with an assertion here so
    # private fixtures cannot be routed through that test helper at all.
    monkeypatch.setattr(sys.modules[__name__],
        "_alternate_public_renderer", lambda *args: pytest.fail("Private data reached alternate"))
    question = PRIVATE_QUESTION + (" Check the document." if retry else "")
    bundle = chat.build_context_from_adapter(panel._restricted_adapter(), question, headers)
    auth = chat.ManualAuthorization("synthetic-private-local", True, True,
        frozenset({"local.chat", "memory.read"} | ({"documents.search"} if retry else set())))
    if retry:
        replies.append((200, {"answer": PRIVATE_RETRY}))
    replies.append((503, {"answer": PRIVATE_RETRY}))
    model = chat.LocalOllama(MODEL)
    observed = []
    real_project = chat.project_context_for_destination
    def project(destination, authorization, messages):
        assert destination == "local-ollama"
        observed.append(copy.deepcopy(messages))
        return real_project(destination, authorization, messages)
    with monkeypatch.context() as scoped:
        scoped.setattr(chat, "project_context_for_destination", project)
        try:
            result = chat.converse_bundle(bundle, question, auth, model,
                recent=[{"role": "user", "content": PRIVATE_HISTORY}],
                continuity_context={"constraints": [PRIVATE_CONSTRAINT]},
                document_folder=str(tmp_path) if retry else None,
                current_facts=lambda: panel._restricted_adapter().current_fact_snapshots(verify_primary=True))
        except chat.ChatBoundaryError as failure:
            assert PRIVATE_RETRY not in str(failure)
            assert not retry  # retry failure may be withheld, never routed remotely
        else:
            assert retry and not result["tools_executed"] and not result["memory_written"]
    expected_count = 2 if retry else 1
    assert len(generations) == len(observed) == expected_count and not replies
    for (body, messages), projected in zip(generations, observed):
        assert messages == projected
        # Private data is proved present at the allowed local destination.
        assert all(marker.encode() in body for marker in
                   (PRIVATE_QUESTION, PRIVATE_CONSTRAINT, PRIVATE_HISTORY, PRIVATE_FACT))
        before = list(calls)
        _deny_before_serialization(monkeypatch, projected, caplog)
        assert calls == before
    if retry:
        assert len(observed[1]) > len(observed[0])
        assert PRIVATE_RETRY in chat.canonical(observed[1])
    assert all(route in ("/api/tags", "/api/show", "/api/chat") for _, route in calls)
    captured = capsys.readouterr()
    diagnostics = caplog.text + captured.out + captured.err
    assert all(marker not in diagnostics for marker in (PRIVATE_FACT, PRIVATE_QUESTION,
               PRIVATE_CONSTRAINT, PRIVATE_RETRY, PRIVATE_HISTORY, PRIVATE_DESTINATION))


# Test-only expanded control. The ordinary chat route, actual policy catalog,
# destination guard, Ollama serializer and tool host remain in use in both arms.
# On pre-compaction source both arms are the actual original path.
@pytest.mark.parametrize("case", [
    "ordinary", "corrected", "labor", "labor_denied", "documents", "documents_denied",
    "unavailable", "retry", "malformed_retry", "unicode", "oversized",
])
def test_capability_prompt_compaction_matched_wire(tmp_path, wire, monkeypatch, case):
    import hashlib
    import shutil
    from project_guardian import capability_awareness as awareness

    calls, generations, replies = wire
    monkeypatch.setattr(awareness, "_utc_now", lambda: "2026-12-27T00:00:00Z")
    root = tmp_path / "seed"
    root.mkdir()
    prepared = _open(root)
    source = _save(prepared, PUBLIC_OLD)
    source = _save(prepared, PUBLIC_NEW, source["fact_id"])
    rate = _save(prepared, "Fictional labor rate is $35 per hour.")
    _save(prepared, PRIVATE_FACT)
    store = prepared._conversation_store()
    cid = store.create(objective="Report fictional fixture evidence")["conversation_id"]
    store.update_task_fields(cid, {"constraints": CONSTRAINTS})
    store.append_message(cid, role="user", content="Earlier context: use only current evidence.")
    if case in ("unicode", "oversized"):
        count = 850 if case == "unicode" else 1500
        store.append_message(cid, role="user", content="Prior fictional note: " + "界" * count)
    folder = tmp_path / "selected"
    folder.mkdir()
    (folder / "sample.txt").write_text("Fictional orchid sample costs $42.\n", encoding="utf-8")
    request = {"conversation_id": cid, "message": "Say hello.", "use_local_model": True}
    expected_tool = None
    expected_status = 200
    if case in ("corrected", "unicode", "oversized"):
        request["message"] = SHORT
        scripted = [{"answer": PUBLIC_NEW, "citations": [
            {"source_id": source["fact_id"], "revision": 2}]}]
    elif case in ("labor", "labor_denied"):
        request.update(message="Use the saved fictional labor rate per hour for 2 painters for 3 days, 8 hours each.",
                       allow_calculator=case == "labor")
        scripted = [{"tool": "calculator.labor", "arguments": {
            "rate_source_id": rate["fact_id"], "painters": 2, "days": 3, "hours_per_day": 8}}]
        if case == "labor":
            expected_tool = "calculator.labor"
    elif case in ("documents", "documents_denied", "retry", "malformed_retry"):
        request.update(message="Search document for orchid cost.", documents_folder=str(folder),
                       allow_documents_search=case != "documents_denied")
        proposal = {"tool": "local.documents.search", "arguments": {"query": "orchid"}}
        answer = {"answer": "The orchid costs $42 (sample.txt)."}
        if case == "documents_denied":
            scripted = [proposal]
        elif case == "malformed_retry":
            scripted = [{"answer": "No relevant facts."}, "malformed proposal"]
        else:
            scripted = ([{"answer": "No relevant facts."}] if case == "retry" else []) + [proposal, answer]
            expected_tool = "local.documents.search"
    elif case == "unavailable":
        scripted = [{"tool": "calendar.read", "arguments": {}}]
        expected_status = 503
    else:
        scripted = [{"answer": "Hello."}]

    original_catalog = awareness.capability_catalog_from_snapshot
    control_projection = getattr(chat, "_model_capability_projection", None)
    arms = []
    for expanded in (True, False):
        target = tmp_path / ("expanded" if expanded else "compact")
        shutil.copytree(root, target)
        panel = _open(target)
        client = panel.app.test_client()
        headers = _auth(panel)
        catalogs = []
        exact_catalogs = []

        def observe_catalog(*args, **kwargs):
            result = original_catalog(*args, **kwargs)
            catalogs.append(result)
            exact_catalogs.append(copy.deepcopy(result))
            return result

        with monkeypatch.context() as scoped:
            scoped.setattr(awareness, "_EVIDENCE_STORE", awareness.ExecutionEvidenceStore())
            scoped.setattr(awareness, "capability_catalog_from_snapshot", observe_catalog)
            if expanded and control_projection is not None:
                scoped.setattr(chat, "_model_capability_projection",
                               lambda catalog: (copy.deepcopy(catalog), {}))
            status_before = client.get("/api/local-model/capabilities", headers=headers)
            assert status_before.status_code == 200
            calls.clear(); generations.clear(); replies.clear()
            replies.extend((200, value) for value in scripted)
            before_memory = (target / "memory.json").read_bytes()
            response = client.post("/api/chat", headers=headers, json=request)
            result = response.get_json()
            wire_calls = copy.deepcopy(calls)
            wire_generations = copy.deepcopy(generations)
            pending = len(replies)
            replies.clear()
            status_after = client.get("/api/local-model/capabilities", headers=headers)
            assert status_after.status_code == 200
            assert before_memory == (target / "memory.json").read_bytes()
            assert catalogs == exact_catalogs and len(catalogs) == 1
            arms.append((response.status_code, result, wire_calls, wire_generations,
                         exact_catalogs[0], status_before.get_json(), status_after.get_json(), pending))
    base, compact = arms
    print(f"case={case} statuses={base[0]}/{compact[0]} "
          f"BASE wire={[len(body) for body, _ in base[3]]} "
          f"HEAD wire={[len(body) for body, _ in compact[3]]} "
          f"BASE prompt={[len(chat.canonical(msg).encode()) for _, msg in base[3]]} "
          f"HEAD prompt={[len(chat.canonical(msg).encode()) for _, msg in compact[3]]}")
    assert base[4:] == compact[4:]
    # No actual capability invocation can be introduced by a compact catalog.
    assert base[2] == compact[2]
    assert base[0] == compact[0]
    if case == "oversized":
        assert base[0] == 400 and not base[3] and not compact[3]
        assert not base[1].get("tools_executed") and not compact[1].get("tools_executed")
        return
    assert base[0] == expected_status, base[1]
    assert base[7] == compact[7] == 0
    assert len(base[3]) == len(compact[3]) == len(scripted)
    # Compare relevant HTTP results. Document receipts include wall-clock
    # metadata; their host result and exact model-facing excerpts are checked
    # separately below, rather than normalizing any model prompt field.
    for key in ("success", "reply", "kind", "provider", "bundle_sha256",
                "evidence_supplied", "answer_sources", "memory_written",
                "calculation_verified", "error", "model", "assumptions_require_review",
                "authorization_inherited", "calculator_authorized_this_request"):
        assert base[1].get(key) == compact[1].get(key), key
    for _, result, _, _, _, _, _, _ in arms:
        assert result.get("authorization_inherited", False) is False
        assert result.get("memory_written", False) is False
        executed = result.get("tools_executed", [])
        assert [tool["name"] for tool in executed] == ([expected_tool] if expected_tool else [])
        if expected_tool == "calculator.labor":
            assert executed[0]["result"] == "1680" and result["calculation_verified"]
        if expected_tool == "local.documents.search":
            assert executed[0]["match_count"] == 1 and executed[0]["receipt"]["verified"]
            assert executed[0]["receipt"]["operations"] == ["read"]
            assert executed[0]["model_facing"]["matches"][0]["filename"] == "sample.txt"
            assert result["reply"] == "The orchid costs $42 (sample.txt)."
        if case in ("corrected", "unicode"):
            assert result["reply"] == PUBLIC_NEW and result["answer_sources"][0]["revision"] == 2

    def comparable_tools(result):
        tools = copy.deepcopy(result.get("tools_executed", []))
        for tool in tools:
            if tool["name"] == "local.documents.search":
                tool["receipt"].pop("execution_id")
                tool["receipt"].pop("created_utc")
        return tools
    assert comparable_tools(base[1]) == comparable_tools(compact[1])

    notice = (" Capability rows inherit omitted fields from capability_defaults; "
              "explicit row fields override those defaults.")
    savings = 0
    for (old_body, old_messages), (new_body, new_messages) in zip(base[3], compact[3]):
        assert len(chat.canonical(old_messages).encode()) <= chat.PROMPT_BYTE_CAP
        assert len(chat.canonical(new_messages).encode()) <= chat.PROMPT_BYTE_CAP
        old_payload = json.loads(old_messages[1]["content"])
        new_payload = json.loads(new_messages[1]["content"])
        assert PRIVATE_FACT.encode() not in old_body and PRIVATE_FACT.encode() not in new_body
        if "capabilities" not in old_payload:
            assert old_body == new_body  # host result follow-up unchanged
            continue
        assert old_payload["capabilities"] == base[4]
        defaults = new_payload.pop("capability_defaults")
        assert defaults == {"cost": "no paid calls permitted",
                            "data_exposure": "local model context only; external execution disabled"}
        new_payload["capabilities"] = [{**defaults, **row} for row in new_payload["capabilities"]]
        assert old_payload == new_payload  # every field, including evidence and continuity
        bundle = new_payload["context_bundle"]
        unsigned = {k: v for k, v in bundle.items() if k != "bundle_sha256"}
        assert bundle["bundle_sha256"] == hashlib.sha256(chat.canonical(unsigned).encode()).hexdigest()
        restored = copy.deepcopy(new_messages)
        assert restored[0]["content"].endswith(notice)
        restored[0]["content"] = restored[0]["content"][:-len(notice)]
        restored[1]["content"] = chat.canonical(new_payload)
        assert restored == old_messages
        assert len(new_body) < len(old_body)
        savings += len(old_body) - len(new_body)
    assert savings > 0
    if case == "unicode":
        assert len(chat.canonical(base[3][0][1]).encode()) >= 15000


def test_capability_prompt_projection_preserves_overrides_missing_fields_and_detachment():
    shared = {"cost": "no paid calls permitted",
              "data_exposure": "local model context only; external execution disabled"}
    rows = [{"name": "one", **shared, "inputs": {"query": "exact"}, "authorized": False},
            {"name": "two", **shared, "available": False},
            {"name": "three", **shared, "cost": "specific override", "data_exposure": None}]
    before = copy.deepcopy(rows)
    compact, defaults = chat._model_capability_projection(rows)
    assert defaults == shared
    assert [{**defaults, **row} for row in compact] == before
    assert compact[2]["cost"] == "specific override" and compact[2]["data_exposure"] is None
    compact[0]["inputs"]["query"] = "changed test copy"
    assert rows == before
    rows[2].pop("cost")
    compact, defaults = chat._model_capability_projection(rows)
    assert defaults == {"data_exposure": shared["data_exposure"]}
    assert [{**defaults, **row} for row in compact] == rows
    assert chat._model_capability_projection([]) == ([], {})
    assert chat._model_capability_projection(rows[:1]) == (rows[:1], {})
