"""Actual authenticated ordinary chat must recheck exposed document receipts."""
import json
from pathlib import Path

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian import local_documents_search as docs
from project_guardian.conversation_continuity import ConversationStore
from test_chat_constraint_propagation import ask, circuit, REAL_LOCAL_REQUEST
from test_chat_objective_freshness import seed
from test_conversation_store_containment import snapshot

QUESTION = "What is the current event total?"
ANSWER = "The event total is 200.00."
HISTORY = "Historical event total 200.00."


def setup(panel, tmp_path, monkeypatch, mode):
    store, cid, other = seed(panel)
    folder = tmp_path / "receipt-sources"
    folder.mkdir()
    names = ["Travel", "Lodging"] if mode == "steps" else ["Travel", "Lodging", "Total"]
    record = store.commit_operator_task_state(cid, expected_revision=0,
        outstanding_steps=names, next_safe_action=names[0])["conversation"]
    ids = [step["step_id"] for step in record["task_steps"]]
    for i, name in enumerate(names):
        if i < 2:
            amount = ("120", "80")[i]
            (folder / (name + ".txt")).write_text(name + " USD " + amount)
            capability, args = "local.documents.search", {"query": name, "required_substring": amount}
        else:
            capability, args = "compose.aggregate_usd", {"source_step_ids": ids[:2], "component_labels": names[:2]}
        bound = store.bind_operator_step(cid, step_id=ids[i], expected_revision=record["checkpoint_revision"],
            capability=capability, arguments=args)["conversation"]
        record = store.execute_verified_bound_step(cid, step_id=ids[i],
            expected_revision=bound["checkpoint_revision"], authorize_documents_search=i < 2,
            documents_folder=str(folder) if i < 2 else None, authorize_compose_aggregate=i == 2,
            authorize_record_completion=True)["conversation"]
    if mode == "draft":
        record = store.commit_operator_task_state(cid, expected_revision=record["checkpoint_revision"],
            outstanding_steps=["Draft"], next_safe_action="Draft")["conversation"]
        sid = next(s["step_id"] for s in record["task_steps"] if s["description"] == "Draft")
        record = store.bind_operator_step(cid, step_id=sid, expected_revision=record["checkpoint_revision"],
            capability="compose.synthesize", arguments={"evidence_step_ids": [ids[-1]],
                "aggregate_step_id": ids[-1]})["conversation"]
        model = chat.LocalOllama("fixture")
        with monkeypatch.context() as patch:
            patch.setattr(model, "generate", lambda *args, **kwargs: json.dumps({
                "draft": "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY\nTotal 200.00; Travel 120.00; Lodging 80.00."}))
            record = store.execute_verified_bound_step(cid, step_id=sid,
                expected_revision=record["checkpoint_revision"], authorize_compose_synthesize=True,
                authorize_record_completion=True, draft_model=model)["conversation"]
    if mode != "steps":
        store.append_message(cid, role="assistant", content=HISTORY)
    return store, cid, other, folder


def query(panel, cid, folder=None, **extra):
    return ask(panel, cid, message=QUESTION, allow_documents_search=folder is not None,
               documents_folder=str(folder) if folder is not None else None, **extra)


def change(store, cid, folder, kind):
    source = folder / "Travel.txt"
    if kind == "edit":
        source.write_text("Travel USD 150")
    elif kind == "delete":
        source.unlink()
    elif kind == "replace":
        alternate = folder / "replacement.tmp"
        alternate.write_text("Travel USD 150")
        alternate.replace(source)
    elif kind == "receipt":
        with store._lock:
            record = store._load_unlocked(cid)
            record["task_steps"][0]["result_reference"]["match_count"] += 1
            store._conv_path(cid).write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize("mode", ["bundle", "draft", "steps"])
@pytest.mark.parametrize("phase,kind", [("show","edit"), ("chat","delete"),
                                      ("assistant","replace"), ("assistant","receipt")])
def test_inflight_summary_races(circuit, tmp_path, monkeypatch, mode, phase, kind):
    reopen, captured = circuit
    panel = reopen()
    store, cid, other, folder = setup(panel, tmp_path, monkeypatch, mode)
    before_b = snapshot(store._conv_dir(other))
    old = store.get(cid)
    edited = []
    def edit():
        assert not edited
        change(store, cid, folder, kind)
        edited.append(snapshot(store._conv_dir(cid)))
    original = chat.LocalOllama._request
    def wire(model, method, route, payload=None):
        if route == "/api/show" and phase == "show":
            edit()
        result = original(model, method, route, payload)
        if route == "/api/chat":
            envelope = captured[-1]
            assert envelope["context_bundle"]["evidence"] == []
            assert any(r["description"] == "Travel" for r in envelope["continuity"]["operator_task_state"]["completed_steps"])
            if mode != "steps":
                assert envelope["continuity"]["estimate_bundle"]["subtotal_usd"] == "200.00"
            if mode == "draft":
                assert "200.00" in envelope["continuity"]["estimate_draft"]["preview"]
            if phase == "chat":
                edit()
            result["message"]["content"] = json.dumps({"answer": ANSWER})
        return result
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    append = ConversationStore.append_message
    if phase == "assistant":
        def interleave(self, conv_id, **kwargs):
            if kwargs["role"] == "assistant":
                edit()
            return append(self, conv_id, **kwargs)
        monkeypatch.setattr(ConversationStore, "append_message", interleave)
    response = query(panel, cid, folder)
    assert len(edited) == 1
    assert response.status_code == 409, response.get_json()
    body = response.get_json()
    assert body["success"] is False and body["reply"] is None
    assert "document" in body["error"].lower()
    assert str(folder) not in body["error"] and "200.00" not in body["error"]
    assert not body.get("answer_sources") and not body.get("tools_executed")
    assert len(captured) == (0 if phase == "show" else 1)
    assert snapshot(store._conv_dir(cid)) == edited[0]
    assert snapshot(store._conv_dir(other)) == before_b
    record = reopen()._conversation_store().get(cid)
    assert record["objective"] == old["objective"]
    assert record["messages"] == old["messages"] + (record["messages"][-1:] if phase == "assistant" else [])
    if phase == "assistant":
        assert record["messages"][-1]["role"] == "user"


@pytest.mark.parametrize("mode", ["bundle", "draft", "steps"])
@pytest.mark.parametrize("state", ["valid","stale","no_grant","wrong_folder","restored"])
def test_summary_controls(circuit, tmp_path, monkeypatch, mode, state):
    reopen, captured = circuit
    panel = reopen()
    store, cid, other, folder = setup(panel, tmp_path, monkeypatch, mode)
    if state in ("stale", "restored"):
        change(store, cid, folder, "edit")
        if state == "restored":
            (folder / "Travel.txt").write_text("Travel USD 120")
    if state == "no_grant":
        def forbidden(*args, **kwargs):
            pytest.fail("unauthorized external receipt read")
        monkeypatch.setattr(docs, "folder_fingerprint", forbidden)
        monkeypatch.setattr(docs, "verify_document_matches", forbidden)
    if state == "wrong_folder":
        wrong = tmp_path / "unrelated-folder"
        wrong.mkdir()
        folder = wrong
        monkeypatch.setattr(docs, "verify_document_matches", lambda *a, **k: pytest.fail("wrong-folder receipt read"))
    response = query(panel, cid, None if state == "no_grant" else folder)
    assert response.status_code == 200, response.get_json()
    wire = captured[-1]["continuity"]
    current = state in ("valid", "restored")
    if mode != "steps":
        assert wire["estimate_bundle"].get("subtotal_usd") == ("200.00" if current else None)
        assert HISTORY in json.dumps(captured[-1]) if current else HISTORY not in json.dumps(captured[-1])
    if mode == "draft":
        assert ("200.00" in wire["estimate_draft"].get("preview","")) == current
    completed = {r["description"] for r in wire["operator_task_state"]["completed_steps"]}
    assert ("Travel" in completed) == current
    assert reopen()._conversation_store().get(cid)["messages"][-1]["role"] == "assistant"


def test_connection_setup_refuses_before_real_send(circuit, tmp_path, monkeypatch):
    reopen, captured = circuit
    panel = reopen()
    store, cid, _, folder = setup(panel, tmp_path, monkeypatch, "bundle")
    before = snapshot(store._conv_dir(cid))
    original = chat.LocalOllama._request
    sent = []
    class Response:
        status = 200
        def read(self, cap):
            return json.dumps({"done": True, "model": "fixture-constraints:1",
                "message": {"content": json.dumps({"answer": ANSWER})}}).encode()
    class Connection:
        def __init__(self, *args, **kwargs):
            self.sock = self
        def connect(self):
            change(store, cid, folder, "edit")
        def settimeout(self, _):
            pass
        def request(self, method, route, body, headers):
            sent.append(json.loads(body))
        def getresponse(self):
            return Response()
        def close(self):
            pass
    def wire(model, method, route, payload=None):
        return REAL_LOCAL_REQUEST(model, method, route, payload) if route == "/api/chat" else original(model, method, route, payload)
    monkeypatch.setattr(chat.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    response = query(panel, cid, folder)
    assert response.status_code == 409, response.get_json()
    assert not sent and not captured
    assert snapshot(store._conv_dir(cid)) == before


@pytest.mark.parametrize("mode", ["title","checkpoint","other","ordinary"])
def test_harmless_edits_and_bounded_rechecks(circuit, tmp_path, monkeypatch, mode):
    reopen, captured = circuit
    panel = reopen()
    store, cid, other, folder = setup(panel, tmp_path, monkeypatch, "draft")
    if mode == "ordinary":
        cid = other
    actual = docs.verify_document_matches
    checks = []
    def verify(folder_arg, hits, **kwargs):
        assert Path(folder_arg) == folder
        checks.append(len(hits))
        assert kwargs["authorize_search"] is True
        return actual(folder_arg, hits, **kwargs)
    monkeypatch.setattr(docs, "verify_document_matches", verify)
    monkeypatch.setattr(docs, "search_local_documents", lambda *a, **k: pytest.fail("receipt replay reran folder search"))
    original = chat.LocalOllama._request
    def wire(model, method, route, payload=None):
        if route == "/api/chat":
            if mode == "title":
                store.update_task_fields(cid, {"title": "Synthetic title"})
            elif mode == "checkpoint":
                store.write_checkpoint(cid, reason="rollover", force=True)
            elif mode == "other":
                store.update_task_fields(other, {"title": "Other conversation edit"})
        return original(model, method, route, payload)
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    response = query(panel, cid, folder)
    assert response.status_code == 200, response.get_json()
    assert len(captured) == 1
    assert reopen()._conversation_store().get(cid)["messages"][-1]["role"] == "assistant"
    if mode == "ordinary":
        assert checks == []
    else:
        # Two underlying sources, shared across bundle, draft and completed
        # roots; at most one read of each per phase, never one per root.
        assert 2 <= len(checks) <= 14 and all(1 <= count <= 2 for count in checks)
        assert captured[0]["continuity"]["estimate_bundle"]["subtotal_usd"] == "200.00"
        assert "200.00" in captured[0]["continuity"]["estimate_draft"]["preview"]
        assert "snapshot" not in captured[0]["continuity"]


def test_previously_withheld_source_not_reauthorized(circuit, tmp_path, monkeypatch):
    reopen, captured = circuit
    panel = reopen()
    store, cid, _, folder = setup(panel, tmp_path, monkeypatch, "bundle")
    change(store, cid, folder, "edit")
    original = chat.LocalOllama._request
    def wire(model, method, route, payload=None):
        if route == "/api/chat":
            (folder / "Travel.txt").write_text("Travel USD 120")
        return original(model, method, route, payload)
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    response = query(panel, cid, folder)
    assert response.status_code == 200, response.get_json()
    assert captured[0]["continuity"]["estimate_bundle"]["stale"] is True
    assert HISTORY not in json.dumps(captured[0])
