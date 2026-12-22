"""Guided checks use local quotations only after full, current source agreement."""
from copy import deepcopy

import pytest

from test_control_panel_restricted_runtime import _auth, ORIGINAL, CORRECTED, OTHER_WORDING
from test_intelligence_coordinator import A, B, rig
from project_guardian import intelligence_coordinator as coordinator
from project_guardian import local_memory_chat as chat


def _agree(rig, mode="guided", indices=(1,), **extra):
    rig.replies = [{"indices": list(indices)}] * 2
    res = rig.send(mode, **extra)
    assert res.status_code == 200, res.json
    assert res.json["kind"] == "source_agreement"
    assert [c["model"] for c in res.json["coordination"]["calls"]] == [A, B]
    assert rig.calls[-1][1] == rig.calls[-2][1]
    return res.json


def _no_model(*args, **kwargs):
    pytest.fail("Rechecking a complete quotation must not touch the model or peer catalog")


def test_reopen_recheck_and_repeat_without_a_peer_or_any_inference(rig, monkeypatch):
    rig.save(ORIGINAL)
    rig.save("The country Veridia has another harbor city named Silverbay.")
    first = _agree(rig, mode="facts", indices=(1, 2))
    cid = first["conversation_id"]
    rig.save("Unrelated private marker.")
    before = rig.path.read_bytes()
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "different:1")
    monkeypatch.setattr(chat.LocalOllama, "_request", _no_model)
    monkeypatch.setattr(coordinator, "configured_peer", _no_model)
    for _ in range(2):
        panel = rig.reopen()
        response = panel.app.test_client().post("/api/chat", headers=_auth(panel), json={
            "message": OTHER_WORDING, "use_local_model": True,
            "coordination": "guided", "conversation_id": cid})
        assert response.status_code == 200, response.json
        result = response.json
        assert result["kind"] == "source_rechecked"
        assert result["provider"] == "none" and result["model"] is None
        assert result["coordination"] == {
            "mode": "guided", "status": "source_rechecked", "calls": [],
            "tools_authorized": False, "factual_truth_verified": False}
        for key in ("reply", "answer_sources", "evidence_supplied", "bundle_sha256"):
            assert result[key] == first[key]
        assert result["memory_written"] is False and not result["tools_executed"]
        assert result["authorization_inherited"] is False
    saved = rig.reopen()._conversation_store().get(cid)["messages"]
    assert [m["kind"] for m in saved[1::2]] == ["source_agreement"] + ["source_rechecked"] * 2
    assert saved[1]["source_references"] == saved[-1]["source_references"]
    assert rig.path.read_bytes() == before


def test_correction_reopens_review_then_reuses_new_revision(rig):
    source = rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    rig.save(CORRECTED, source)
    fresh = _agree(rig, conversation_id=cid)
    assert fresh["answer_sources"][0]["revision"] == 2
    assert ORIGINAL not in str(rig.calls[2:]) and CORRECTED in str(rig.calls[2:])
    again = rig.send("guided", conversation_id=cid)
    assert again.status_code == 200 and again.json["kind"] == "source_rechecked"
    assert CORRECTED in again.json["reply"] and ORIGINAL not in again.text
    assert len(rig.calls) == 4
    # Even an identical statement at a different revision needs a fresh review.
    rig.save(ORIGINAL, source)
    rig.save(CORRECTED, source)
    assert _agree(rig, conversation_id=cid)["answer_sources"][0]["revision"] == 4


@pytest.mark.parametrize("change", ["fresh_chat", "question", "constraints", "forced", "new_fact", "partial"])
def test_changed_context_or_explicit_full_review_requires_both_workers(rig, change):
    rig.save(ORIGINAL)
    another = "The harbor city of Veridia has a green lighthouse."
    if change == "partial":
        rig.save(another)
    cid = _agree(rig)["conversation_id"]
    if change == "constraints":
        rig.panel._conversation_store().update_task_fields(cid, {"constraints": ["Quote only."]})
    if change == "new_fact":
        rig.save(another)
    _agree(rig, mode="facts" if change == "forced" else "guided",
           conversation_id=None if change == "fresh_chat" else cid,
           message=OTHER_WORDING.lower() if change == "question" else OTHER_WORDING)
    assert len(rig.calls) == 4
    if change in ("new_fact", "partial"):
        assert len(rig.calls[-1][1]["records"]) == 2
    if change == "constraints":
        assert rig.calls[-1][1]["constraints"] == ["Quote only."]


def test_incomplete_current_evidence_cannot_use_or_repeat_prior_selection(rig):
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    for n in range(4):
        rig.save(f"The harbor city of Veridia contains district {n}.")
    res = rig.send("guided", conversation_id=cid)
    assert res.status_code == 400 and res.json["reply"] is None
    assert len(rig.calls) == 2


def test_missing_second_model_after_a_change_cannot_serve_the_old_quote(rig, monkeypatch):
    source = rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    rig.save(CORRECTED, source)
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "unpaired:1")
    monkeypatch.setattr(chat.LocalOllama, "_request", _no_model)
    result = rig.send("guided", conversation_id=cid)
    assert result.status_code == 503 and result.json["reply"] is None
    assert "Second local model unavailable" in result.json["error"]
    assert ORIGINAL not in result.text and CORRECTED not in result.text
    saved = rig.reopen()._conversation_store().get(cid)["messages"]
    assert [m["kind"] for m in saved] == ["chat", "source_agreement", "chat"]


def test_history_is_a_hint_only_and_cannot_supply_content_or_permissions(rig):
    rig.save(ORIGINAL)
    answer = _agree(rig)
    cid = answer["conversation_id"]
    messages = rig.reopen()._conversation_store().get(cid)["messages"]
    rows = answer["evidence_supplied"]
    store = rig.panel._conversation_store()
    record = store.get(cid)
    def matches(messages, question, rows):
        return coordinator._prior_full_agreement(messages, question, rows, receipt_matches=lambda u,a: store.review_receipt_matches(record,u,a,answer['bundle_sha256']))
    assert matches(messages, OTHER_WORDING, rows)
    for fields in (
        {"content": "User supplied replacement"}, {"role": "user"}, {"kind": "chat"},
        {"kind": "source_rechecked"}, {"source_references": []}, {"source_references": None},
        {"source_references": messages[1]["source_references"] * 2}):
        assert not matches([messages[0], {**messages[1], **fields}], OTHER_WORDING, rows)
    for field, value in (("source_id", "other"), ("revision", "2"), ("revision", 1),
                         ("source_sha256", "b" * 64), ("chunk_id", "other"), ("tool", "run")):
        changed = deepcopy(messages)
        changed[-1]["source_references"][0][field] = value
        assert not matches(changed, OTHER_WORDING, rows)
    assert not matches(messages + [messages[0]], OTHER_WORDING, rows)
    assert not matches([messages[0], None], OTHER_WORDING, rows)
    assert not matches(messages * (coordinator.MAX_MESSAGES_RETAINED // 2 + 1), OTHER_WORDING, rows)
    assert rig.send("guided", conversation_id=cid, prior_messages=messages).status_code == 400
    for extra in ({"allow_calculator": True}, {"allow_documents_search": True}, {"task_update": {}}):
        assert rig.send("guided", conversation_id=cid, **extra).status_code == 400
    grant = chat.ManualAuthorization("ordinary", True, True, frozenset({"local.chat", "memory.read"}))
    with pytest.raises(chat.ChatBoundaryError, match="authorization"):
        coordinator.coordinate(mode="guided", question=OTHER_WORDING, constraints=[],
                               primary=chat.LocalOllama(A), authorization=grant,
                               adapter=None, headers={}, prior_messages=messages)
    assert len(rig.calls) == 2


@pytest.mark.parametrize("change", ["correct", "add", "constraints"])
def test_commit_rechecks_current_facts_and_constraints_on_host_only_path(rig, monkeypatch, change):
    source = rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    store = type(rig.panel._conversation_store())
    append = store.append_message

    def race(self, conversation_id, **opts):
        if opts["role"] == "assistant":
            assert opts["kind"] == "source_rechecked"
            if change == "correct":
                rig.save(CORRECTED, source)
            elif change == "add":
                rig.save("The harbor city of Veridia is disputable.")
            else:
                self.update_task_fields(conversation_id, {"constraints": ["Omit the name."]})
        return append(self, conversation_id, **opts)

    monkeypatch.setattr(chat.LocalOllama, "_request", _no_model)
    monkeypatch.setattr(store, "append_message", race)
    result = rig.send("guided", conversation_id=cid)
    assert result.status_code == (409 if change == "constraints" else 503), result.json
    assert result.json["reply"] is None and ORIGINAL not in result.text
    saved = rig.reopen()._conversation_store().get(cid)["messages"]
    assert [m["kind"] for m in saved] == ["chat", "source_agreement", "chat"]


@pytest.mark.parametrize("tamper", ["forged", "missing", "duplicate_id", "changed_task", "restarted_key", "expired"])
def test_untrusted_or_expired_receipt_does_not_skip_workers(rig, monkeypatch, tamper):
    import json
    from project_guardian import conversation_continuity as continuity
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    store = rig.panel._conversation_store()
    path = store._conv_path(cid)
    record = store.get(cid)
    if tamper == "forged":
        record["messages"][1]["review_receipt"] = "1" * 64
    elif tamper == "missing":
        del record["messages"][1]["review_receipt"]
    elif tamper == "duplicate_id":
        record["messages"].append(deepcopy(record["messages"][1]))
    elif tamper == "changed_task":
        record["objective"] = "Different current objective."
    elif tamper == "restarted_key":
        monkeypatch.setattr(continuity, "_REVIEW_RECEIPT_KEY", b"synthetic-new-process-key")
    elif tamper == "expired":
        for n in range(continuity.MAX_MESSAGES_RETAINED - 2):
            record["messages"].append({"message_id": f"msg_{n:012x}", "role": "user",
                                       "kind": "chat", "content": f"Other question {n}", "ts": "fixture"})
    path.write_text(json.dumps(record), encoding="utf-8")
    _agree(rig, conversation_id=cid)
    assert len(rig.calls) == 4


def test_ambiguous_raw_json_fails_closed(rig):
    import json
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    path = rig.panel._conversation_store()._conv_path(cid)
    raw = path.read_text(encoding="utf-8")
    record = json.loads(raw)
    receipt = record["messages"][1]["review_receipt"]
    # Exact last-wins value, but duplicate field must never admit the receipt.
    raw = raw.replace('"review_receipt":', '"review_receipt": "forged", "review_receipt":', 1)
    assert receipt in raw
    path.write_text(raw, encoding="utf-8")
    result = rig.send("guided", conversation_id=cid)
    assert result.status_code == 409 and result.json["reply"] is None
    assert len(rig.calls) == 2 and path.read_text(encoding="utf-8") == raw


def test_interleaving_after_user_append_fails_closed(rig, monkeypatch):
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    cls = type(rig.panel._conversation_store())
    original = cls.append_message
    def interleave(self, conversation_id, **kwargs):
        if kwargs.get("kind") == "source_rechecked":
            original(self, conversation_id, role="user", content="Competing question")
        return original(self, conversation_id, **kwargs)
    monkeypatch.setattr(cls, "append_message", interleave)
    result = rig.send("guided", conversation_id=cid)
    assert result.status_code == 409 and result.json["reply"] is None
    assert len(rig.calls) == 2


@pytest.mark.parametrize("stage", ["before", "commit"])
def test_new_imported_document_refuses_recheck(rig, monkeypatch, stage):
    from project_guardian.document_ingestion import DocumentLibrary
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    def import_doc():
        DocumentLibrary(rig.panel._restricted_adapter().memory).import_bytes(
            "current.txt", b"The harbor city of Veridia has a second harbor.")
    if stage == "before":
        import_doc()
    else:
        cls = type(rig.panel._conversation_store())
        original = cls.append_message
        def race(self, conversation_id, **kwargs):
            if kwargs.get("kind") == "source_rechecked":
                import_doc()
            return original(self, conversation_id, **kwargs)
        monkeypatch.setattr(cls, "append_message", race)
    result = rig.send("guided", conversation_id=cid)
    assert result.status_code in (400, 503) and result.json["reply"] is None
    assert len(rig.calls) == 2


def test_rendered_guided_choice_and_truthful_result(rig):
    import re
    import subprocess
    page = rig.client.get("/").get_data(as_text=True)
    assert '<option value="guided">' in page
    script = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
    handler = re.search(r"^        window\.sendLocalModelChat = function\(.*?^        \};", script, re.M | re.S).group()
    harness = """
const assert=require('node:assert/strict'), vm=require('node:vm');
let sent, elements={'local-coordination-mode':{value:'guided'},'api-chat-message':{value:'Question?'},
    'api-chat-result':{textContent:''}};
const window={_activeConversationId:'one',setDocumentReviewConversation(){}};
vm.runInNewContext(require('node:fs').readFileSync(0,'utf8'),{
    window,document:{getElementById:id=>elements[id]},restrictedReady:()=>true,
    restrictedHeaders:()=>({}),addLog(){},fetch(url,opts){sent=JSON.parse(opts.body);
        return Promise.resolve({status:200,json:async()=>({success:true,reply:'Verified quote',
            coordination:{status:'source_rechecked',mode:'guided',calls:[]}})})}
});
(async()=>{window.sendLocalModelChat();await new Promise(setImmediate);
assert.equal(sent.coordination,'guided');assert.equal(elements['local-coordination-mode'].value,'');
assert.match(elements['api-chat-result'].textContent,/No model called; not a new independent review/);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(["node", "-e", harness], input=handler, text=True, check=True, timeout=10)


def test_fresh_process_cannot_reuse_old_receipt(rig):
    import os
    import sys
    import subprocess
    from pathlib import Path
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    root = Path(__file__).resolve().parents[1]
    probe = r"""
import os, sys, socket
from pathlib import Path
from unittest.mock import patch
from test_control_panel_restricted_runtime import _panel, _memory, _auth, OTHER_WORDING
from project_guardian import local_memory_chat as chat
root=Path(sys.argv[1])
panel=_panel(_memory(root/'memory.json'), config={'contained_startup':True,'disposable_root':str(root)})
calls=[]
def wire(model, method, route, payload=None):
    if (method,route)==('GET','/api/tags'):
        return {'models':[{'name':'llama3.2:3b','digest':'a'*64},{'name':'qwen3:4b','digest':'b'*64}]}
    if (method,route)==('POST','/api/show'):
        return {'model_info':{'general.architecture':'fixture'}}
    assert (method,route)==('POST','/api/chat')
    calls.append(model.model)
    return {'done':True,'model':model.model,'message':{'content':'{"indices":[1]}'}}
def deny(*args,**kwargs):
    raise AssertionError('unexpected network')
with patch.object(chat.LocalOllama,'_request',wire),patch.object(socket.socket,'connect',deny):
    response=panel.app.test_client().post('/api/chat',headers=_auth(panel),json={
        'message':OTHER_WORDING,'use_local_model':True,'coordination':'guided','conversation_id':sys.argv[2]})
    assert response.status_code==200 and response.json['kind']=='source_agreement'
    assert calls==['llama3.2:3b','qwen3:4b']
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(root), str(root/"tests"), os.environ.get("PYTHONPATH","")]))
    result = subprocess.run([sys.executable, "-c", probe, str(rig.path.parent), cid],
                            cwd=rig.path.parent, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("scenario", ["replay", "eviction", "different_conversation"])
def test_retired_authentic_pair_cannot_be_replayed(rig, scenario):
    """Keep current archive/index/task state; replace only two retained rows."""
    import json
    from project_guardian.conversation_continuity import MAX_MESSAGES_RETAINED
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    store = rig.panel._conversation_store()
    path = store._conv_path(cid)
    original = deepcopy(store.get(cid)["messages"])
    original_ids = {m["message_id"] for m in original}
    if scenario == "different_conversation":
        other = store.create(objective=store.get(cid)["objective"])["conversation_id"]
        other_path = store._conv_path(other)
        record = store.get(other)
        record["messages"] = original
        other_path.write_text(json.dumps(record), encoding="utf-8")
        _agree(rig, conversation_id=other)
        assert len(rig.calls) == 4
        return

    record = store.get(cid)
    for n in range(MAX_MESSAGES_RETAINED - 2):
        record["messages"].append({"message_id": f"msg_{n:012x}", "role": "user",
                                   "kind": "chat", "content": f"Unrelated fixture {n}", "ts": "fixture"})
    path.write_text(json.dumps(record), encoding="utf-8")
    # Real cooperating appends, not just a fabricated length, retire the pair.
    store.append_message(cid, role="user", content="Unrelated new question")
    store.append_message(cid, role="assistant", content="Unrelated answer")
    record = store.get(cid)
    assert original_ids.isdisjoint(m["message_id"] for m in record["messages"])
    archive = path.parent / "messages_archive.jsonl"
    archived = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]
    assert original_ids.issubset(m["message_id"] for m in archived)
    archive_before, index_before = archive.read_bytes(), store._index_path().read_bytes()
    if scenario == "replay":
        record["messages"][-2:] = original
        path.write_text(json.dumps(record), encoding="utf-8")
        assert archive.read_bytes() == archive_before and store._index_path().read_bytes() == index_before
    _agree(rig, conversation_id=cid)
    assert len(rig.calls) == 4


def test_membership_capacity_is_bounded_and_rechecks_do_not_refresh(rig, monkeypatch):
    from project_guardian import conversation_continuity as continuity
    monkeypatch.setattr(continuity, "_MAX_REVIEW_CONVERSATIONS", 2)
    rig.save(ORIGINAL)
    first = _agree(rig)["conversation_id"]
    second = _agree(rig)["conversation_id"]
    assert rig.send("guided", conversation_id=first).json["kind"] == "source_rechecked"
    third = _agree(rig)["conversation_id"]
    # Only an actual new agreement refreshes membership. Reading/rechecking
    # first did not keep it in the bounded process-local map.
    store = rig.panel._conversation_store()
    with continuity._REVIEW_MEMBERSHIP_LOCK:
        assert len(continuity._REVIEW_MEMBERSHIP) <= 2
        assert store._review_membership_key(first) not in continuity._REVIEW_MEMBERSHIP
        assert store._review_membership_key(second) in continuity._REVIEW_MEMBERSHIP
        assert store._review_membership_key(third) in continuity._REVIEW_MEMBERSHIP
    assert rig.send("guided", conversation_id=second).json["kind"] == "source_rechecked"
    _agree(rig, conversation_id=first)
    assert len(rig.calls) == 8


def test_original_membership_loss_between_selection_and_commit(rig, monkeypatch):
    from project_guardian import conversation_continuity as continuity
    monkeypatch.setattr(continuity, "_MAX_REVIEW_CONVERSATIONS", 1)
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    cls = type(rig.panel._conversation_store())
    append = cls.append_message

    def evict_before_commit(self, conversation_id, **kwargs):
        if kwargs.get("kind") == "source_rechecked":
            _agree(rig)  # a new conversation, genuine workers, evicts this slot
        return append(self, conversation_id, **kwargs)

    monkeypatch.setattr(cls, "append_message", evict_before_commit)
    result = rig.send("guided", conversation_id=cid)
    assert result.status_code == 409 and result.json["reply"] is None
    assert len(rig.calls) == 4
    saved = rig.reopen()._conversation_store().get(cid)["messages"]
    assert [m["kind"] for m in saved] == ["chat", "source_agreement", "chat"]


def test_partially_persisted_agreement_not_registered(rig, monkeypatch):
    from project_guardian import conversation_continuity as continuity
    rig.save(ORIGINAL)
    store = rig.panel._conversation_store()
    cid = store.create(objective=OTHER_WORDING)["conversation_id"]
    original_write = continuity._atomic_write_json
    append = type(store).append_message

    def fail_index(self, conversation_id, **kwargs):
        if kwargs.get("kind") != "source_agreement":
            return append(self, conversation_id, **kwargs)
        def write(path, payload):
            if path.name == "index.json":
                raise OSError("synthetic index publication failure")
            return original_write(path, payload)
        with monkeypatch.context() as ctx:
            ctx.setattr(continuity, "_atomic_write_json", write)
            return append(self, conversation_id, **kwargs)

    rig.replies = [{"indices": [1]}] * 2
    with monkeypatch.context() as ctx:
        ctx.setattr(type(store), "append_message", fail_index)
        result = rig.send("guided", conversation_id=cid)
    assert result.status_code == 503 and result.json["reply"] is None
    assert len(rig.calls) == 2
    # The record was written before index failure. The authentic seal alone
    # must still not authorize an inference skip.
    answer = store.get(cid)["messages"][-1]
    assert answer["kind"] == "source_agreement" and answer["review_receipt"]
    _agree(rig, conversation_id=cid)
    assert len(rig.calls) == 4


def test_observed_absence_retires_pair_even_without_archive_write(rig):
    import json
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    store = rig.panel._conversation_store()
    path = store._conv_path(cid)
    record = store.get(cid)
    pair = deepcopy(record["messages"])
    record["messages"] = []
    path.write_text(json.dumps(record), encoding="utf-8")
    assert store.get_review_record(cid)["messages"] == []
    record["messages"] = pair
    path.write_text(json.dumps(record), encoding="utf-8")
    _agree(rig, conversation_id=cid)
    assert len(rig.calls) == 4
