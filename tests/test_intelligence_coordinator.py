"""Authenticated contained dashboard with real temporary stores and simulated Ollama."""
import json
import re
import subprocess
from types import SimpleNamespace

import pytest

from test_control_panel_restricted_runtime import _panel, _memory, _auth, ORIGINAL, CORRECTED, OTHER_WORDING
from project_guardian import local_memory_chat as chat
from project_guardian import intelligence_coordinator as coordinator

A, B = "llama3.2:3b", "qwen3:4b"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", A)
    monkeypatch.delenv("ELYSIA_LOCAL_REVIEW_MODEL", raising=False)
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("unexpected network"))
    path = tmp_path / "memory.json"
    def reopen():
        return _panel(_memory(path), config={"contained_startup": True, "disposable_root": str(tmp_path)})
    panel = reopen()
    client = panel.app.test_client()
    headers = _auth(panel)
    rig = SimpleNamespace(panel=panel, client=client, headers=headers, reopen=reopen, path=path,
                          calls=[], instructions=[], replies=[], hook=None,
                          tags=[{"name": A, "digest": "a"*64}, {"name": B, "digest": "b"*64}])

    def wire(model, method, route, payload=None):
        if (method, route) == ("GET", "/api/tags"):
            return {"models": rig.tags}
        if (method, route) == ("POST", "/api/show"):
            return {"model_info": {"general.architecture": "fixture"}}
        assert (method, route) == ("POST", "/api/chat")
        assert payload["format"] == "json"
        messages = payload["messages"]
        assert [m["role"] for m in messages] == ["system", "user"]
        assert len(chat.canonical(messages).encode()) <= chat.PROMPT_BYTE_CAP
        rig.instructions.append(messages[0]["content"])
        rig.calls.append((model.model, json.loads(messages[1]["content"])))
        if rig.hook:
            rig.hook(len(rig.calls))
        value = rig.replies.pop(0)
        return {"done": True, "model": model.model,
                "message": {"content": value if isinstance(value, str) else json.dumps(value)}}
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    def send(mode="facts", message=OTHER_WORDING, **extra):
        body = {"message": message, "use_local_model": True, **extra}
        if mode is not None:
            body["coordination"] = mode
        return client.post("/api/chat", headers=headers, json=body)
    rig.send = send
    def save(statement, source=None):
        result = client.post("/api/restricted/v1/facts" + (f"/{source}/corrections" if source else ""),
                             headers=headers, json={"statement": statement})
        assert result.status_code == (200 if source else 201), result.json
        return result.json["fact"]["fact_id"]
    rig.save = save
    return rig


def test_blind_selection_reopen_and_ordinary_next_turn(rig, monkeypatch):
    source = rig.save(ORIGINAL)
    rig.save(CORRECTED, source)
    rig.save("Private orchid marker.")
    store = rig.panel._conversation_store()
    cid = store.create(objective="Private unrelated objective")["conversation_id"]
    store.append_message(cid, role="user", content="Private old chat")
    store.update_task_fields(cid, {"constraints": ["Quote the current city."]})
    before = rig.path.read_bytes()
    rig.replies = [{"indices": [1]}, {"indices": [1]}]
    projections = []
    real = chat.project_context_for_destination
    def project(dest, auth, messages):
        projections.append(dest)
        return real(dest, auth, messages)
    monkeypatch.setattr(chat, "project_context_for_destination", project)
    res = rig.send(conversation_id=cid)
    assert res.status_code == 200, res.json
    assert projections == ["local-ollama", "local-ollama"]
    assert res.json["reply"].endswith(CORRECTED)
    assert res.json["coordination"]["status"] == "source_agreement"
    assert res.json["coordination"]["factual_truth_verified"] is False
    assert res.json["answer_sources"][0]["source_id"] == source
    assert [m for m, _ in rig.calls] == [A, B]
    assert rig.calls[0][1] == rig.calls[1][1]
    assert rig.calls[1][1] == {"request": OTHER_WORDING, "constraints": ["Quote the current city."],
                              "records": [{"index": 1, "revision": 2, "text": CORRECTED}]}
    assert rig.path.read_bytes() == before
    saved = rig.reopen()._conversation_store().get(cid)["messages"][-1]
    assert saved["kind"] == "source_agreement" and saved["source_references"][0]["revision"] == "2"
    rig.replies = [{"answer": "Hello."}]
    res = rig.send(None, "Hello.", conversation_id=cid)
    assert res.status_code == 200 and "coordination" not in res.json
    assert len(rig.calls) == 3


def test_draft_decomposes_without_memory_and_has_no_grants(rig):
    rig.save(ORIGINAL)
    question = "Draft a client note. " + "Include details. " * 43 + "Exclude freight."
    rig.replies = [{"checks": ["Exclude freight."]}, {"draft": "Ready for pickup."}, {"accept": True}]
    res = rig.send("draft", question)
    assert res.status_code == 200, res.json
    assert [m for m, _ in rig.calls] == [B, A, B]
    assert all(d["request"] == question for _, d in rig.calls)
    assert set(rig.calls[0][1]) == {"request", "constraints"}
    assert rig.calls[1][1]["checks"] == ["Exclude freight."]
    assert rig.calls[2][1]["draft"] == "Ready for pickup."
    assert ORIGINAL not in str(rig.calls)
    assert [x["role"] for x in res.json["coordination"]["calls"]] == ["decompose", "write", "review"]
    assert "not fact-checked" in res.json["reply"] and not res.json["tools_executed"]
    assert res.json["authorization_inherited"] is False and not res.json["answer_sources"]
    saved = rig.reopen()._conversation_store().get(res.json["conversation_id"])["messages"]
    assert len(saved) == 2 and saved[-1]["kind"] == "draft_reviewed"


@pytest.mark.parametrize("extra", [{"allow_calculator": True}, {"task_update": {}},
    {"allow_documents_search": True}, {"documents_folder": "forbidden"}, {"checker_model": B},
    {"use_local_model": False}, {"saved_facts_only": True}, {"authorization": True}])
def test_conflicting_options(rig, extra):
    assert rig.send("draft", **extra).status_code == 400 and not rig.calls


def test_authentication_and_status(rig):
    body = {"message": "Draft.", "coordination": "draft", "use_local_model": True}
    assert rig.client.post("/api/chat", json=body).status_code == 401
    assert rig.client.post("/api/chat", headers=rig.headers, json=body,
                           environ_overrides={"REMOTE_ADDR": "192.0.2.1"}).status_code == 403
    assert "review_model" not in rig.client.get("/api/local-model/status").json
    assert rig.client.get("/api/local-model/status", headers=rig.headers).json["review_model"] == B
    assert rig.send("arbitrary").status_code == 400 and not rig.calls


@pytest.mark.parametrize("bad", [{"indices": [True]}, {"indices": [1,1]}, {"indices": [2]},
    {"indices": [1], "tool": "run"}, '{"indices":[1],"indices":[1]}', {"indices": []}, "garbage"])
def test_bad_or_disagreeing_selection_is_withheld(rig, bad):
    rig.save(ORIGINAL)
    rig.replies = [{"indices": [1]}, bad]
    res = rig.send()
    assert res.status_code == 400 and res.json["reply"] is None
    assert not any(m["role"] == "assistant" for m in
                   rig.reopen()._conversation_store().get(res.json["conversation_id"])["messages"])


@pytest.mark.parametrize("verdict", [False, 1, "true", None])
def test_draft_failure_never_returns_rejected_content(rig, verdict):
    rig.replies = [{"checks": ["Check"]}, {"draft": "REJECTED_MARKER"}, {"accept": verdict}]
    res = rig.send("draft")
    assert res.status_code == 400 and "REJECTED_MARKER" not in res.text
    assert "REJECTED_MARKER" not in str(rig.reopen()._conversation_store().get(res.json["conversation_id"]))


@pytest.mark.parametrize("verdict,expected", [
    ({"accept": False}, "The second model did not accept the draft. Review the request and constraints."),
    ({"accept": False, "reason": "missed_requirement"},
     "The local reviewer flagged a missed requirement. List the required details and exclusions, then try again."),
    ({"accept": False, "reason": "unsupported_claim"},
     "The local reviewer flagged an unsupported claim. Supply the relevant facts or ask for placeholders."),
    ({"accept": False, "reason": "uncertain"},
     "The local reviewer could not verify the draft. Split the request or seek a separate review with a stronger model if available."),
])
def test_draft_rejection_gives_only_fixed_guidance(rig, verdict, expected):
    rig.save(ORIGINAL)
    before = rig.path.read_bytes()
    rig.replies = [{"checks": ["CHECK_MARKER"]}, {"draft": "REJECTED_MARKER"}, verdict]
    res = rig.send("draft", "Write a fictional reminder.")
    assert res.status_code == 400 and res.json["error"] == expected
    assert res.json["reply"] is None and res.json["success"] is False
    assert res.json["memory_written"] is False and res.json["tools_executed"] == []
    assert res.json["authorization_inherited"] is False and res.json["provider"] == "local-ollama"
    assert [model for model, _ in rig.calls] == [B, A, B]
    for code in ("missed_requirement", "unsupported_claim", "uncertain"):
        assert code in rig.instructions[-1]
    assert rig.path.read_bytes() == before
    saved = rig.reopen()._conversation_store().get(res.json["conversation_id"])
    assert [m["role"] for m in saved["messages"]] == ["user"]
    assert "MARKER" not in res.text and "MARKER" not in str(saved)


@pytest.mark.parametrize("verdict", [
    {"accept": True, "reason": "uncertain"},
    {"accept": 0, "reason": "uncertain"},
    {"accept": "false", "reason": "uncertain"},
    {"accept": False, "reason": "REVIEW_MARKER"},
    {"accept": False, "reason": "missed_requirement "},
    {"accept": False, "reason": None},
    {"accept": False, "reason": ["uncertain"]},
    {"accept": False, "reason": {"text": "REVIEW_MARKER"}},
    {"accept": False, "reason": "uncertain", "text": "REVIEW_MARKER"},
    '{"accept":false,"reason":"REVIEW_MARKER","reason":"uncertain"}',
    '{"accept":true,"accept":false,"reason":"uncertain"}',
])
def test_malformed_draft_reason_withholds_all_review_content(rig, verdict):
    rig.replies = [{"checks": ["CHECK_MARKER"]}, {"draft": "REJECTED_MARKER"}, verdict]
    res = rig.send("draft", "Write a fictional reminder.")
    assert res.status_code == 400 and res.json["reply"] is None
    assert res.json["error"] == "Local review returned an invalid response. No answer was accepted."
    assert len(rig.calls) == 3 and res.json["tools_executed"] == []
    saved = rig.reopen()._conversation_store().get(res.json["conversation_id"])
    assert "MARKER" not in res.text and "MARKER" not in str(saved)
    assert [m["role"] for m in saved["messages"]] == ["user"]


def test_reason_never_changes_other_worker_schemas(rig):
    rig.save(ORIGINAL)
    coded_rejection = {"accept": False, "reason": "uncertain"}
    for mode in ("facts", "draft"):
        rig.replies = [coded_rejection]
        res = rig.send(mode)
        assert res.status_code == 400 and res.json["reply"] is None
        assert res.json["error"] == "Local review returned an invalid response. No answer was accepted."
    assert len(rig.calls) == 2
    assert all("missed_requirement" not in text for text in rig.instructions)


def test_tight_review_budget_preserves_full_legacy_request(rig, monkeypatch):
    question = "Write a fictional reminder."
    content = "The work begins on Monday. " * 24 + "Exclude freight."
    replies = [{"checks": ["Exclude freight."]}, {"draft": content}, {"accept": True}]
    rig.replies = list(replies)
    full = rig.send("draft", question)
    assert full.status_code == 200 and "missed_requirement" in rig.instructions[-1]
    final_bytes = full.json["coordination"]["calls"][-1]["prompt_bytes"]
    monkeypatch.setattr(chat, "PROMPT_BYTE_CAP", final_bytes - 1)
    rig.replies = list(replies)
    bounded = rig.send("draft", question)
    assert bounded.status_code == 200 and bounded.json["reply"].endswith(content)
    assert len(rig.calls) == 6 and rig.calls[:3] == rig.calls[3:]
    assert "missed_requirement" not in rig.instructions[-1]
    assert '{"accept":true} or {"accept":false}' in rig.instructions[-1]


@pytest.mark.parametrize("stage", [1,2])
def test_fact_correction_during_generation(rig, stage):
    source = rig.save(ORIGINAL)
    rig.replies = [{"indices": [1]}] * 2
    rig.hook = lambda n: rig.save(CORRECTED, source) if n == stage else None
    res = rig.send()
    assert res.status_code == 503 and res.json["reply"] is None and len(rig.calls) == stage
    assert ORIGINAL not in res.text


def test_constraints_changed_during_draft(rig):
    store = rig.panel._conversation_store()
    cid = store.create()["conversation_id"]
    rig.replies = [{"checks": ["Check"]}]
    rig.hook = lambda n: store.update_task_fields(cid, {"constraints": ["New limit."]})
    res = rig.send("draft", conversation_id=cid)
    assert res.status_code == 409 and len(rig.calls) == 1 and not store.get(cid)["messages"]


@pytest.mark.parametrize("options", [{"digest": "a"*64}, {"remote_model": "remote"},
                                       {"remote_host": "remote"}, {"digest": ""}, {"name": "other"}])
def test_disallow_alias_remote_or_unavailable(rig, options):
    rig.tags[1].update(options)
    res = rig.send("draft")
    assert res.status_code in (400, 503) and not rig.calls


def test_changed_model_and_missing_sources(rig):
    assert rig.send().status_code == 400 and not rig.calls
    rig.replies = [{"checks": ["Check"]}]
    rig.hook = lambda n: rig.tags[1].update(digest="d"*64)
    assert rig.send("draft").status_code == 400 and len(rig.calls) == 1


def test_no_implicit_review_permission():
    grant = chat.ManualAuthorization("ordinary", True, True, frozenset({"local.chat", "memory.read"}))
    with pytest.raises(chat.ChatBoundaryError, match="authorization"):
        coordinator.coordinate(mode="draft", question="Draft", constraints=[], primary=chat.LocalOllama(A),
                               authorization=grant, adapter=None, headers={})


def test_configuration_change_stops_second_request(rig, monkeypatch):
    rig.replies = [{"checks": ["Fidelity"]}]
    rig.hook = lambda n: monkeypatch.setenv("ELYSIA_LOCAL_REVIEW_MODEL", "other:1")
    assert rig.send("draft").status_code == 400 and len(rig.calls) == 1


def test_no_truncation_or_budget_bypass(rig):
    store = rig.panel._conversation_store()
    cid = store.create()["conversation_id"]
    constraints = [str(n) + "日" * 396 for n in range(12)]
    store.update_task_fields(cid, {"constraints": constraints})
    assert rig.send("draft", conversation_id=cid).status_code == 400
    assert rig.send("draft", "x" * 801).status_code == 400
    assert not rig.calls
    assert [m["role"] for m in store.get(cid)["messages"]] == ["user"]


def test_model_request_does_not_accept_tool_output(rig):
    rig.replies = [{"checks": ["Check numbers."]}, {"draft": "Hello.", "tool": "calculator.labor"}]
    res = rig.send("draft")
    assert res.status_code == 400 and res.json["tools_executed"] == [] and len(rig.calls) == 2


def test_conflicting_nonempty_selections(rig):
    rig.save("Veridia harbor city is listed as Harborton.")
    rig.save("Veridia harbor city is listed as Glasshaven.")
    rig.replies = [{"indices": [1]}, {"indices": [2]}]
    res = rig.send()
    assert len(rig.calls[0][1]["records"]) == 2
    assert res.status_code == 400 and "No agreement" in res.json["error"]
    assert "Harborton" not in res.text and "Glasshaven" not in res.text


def test_rendered_request_is_one_shot_and_drops_late_result(rig):
    html = rig.client.get("/").get_data(as_text=True)
    assert 'id="local-coordination" hidden' in html
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    # Execute only shipped functions with synthetic globals, never the session token.
    handlers = []
    for name in ("clearChatToolGrants", "chatToolsOpen", "sendLocalModelChat", "setDocumentReviewConversation"):
        handlers.append(re.search(r"^        window\." + name + r" = function\(.*?^        \};",
                                  script, re.M | re.S).group())
    harness = """
const assert = require('node:assert/strict');
const vm = require('node:vm');
const elements = {
 'local-coordination-mode':{value:'facts'}, 'api-chat-message':{value:'Current price?'},
 'api-chat-result':{textContent:''}, 'chat-optional-tools':{open:true}, 'allow-labor-calculator':{checked:false},
 'documents-search-folder':{value:'private-path'}
};
const requests = [];
const window = {_activeConversationId:'one', _localReviewAvailable:true, invalidateDocumentAssociationReviews(){}};
let respond;
vm.runInNewContext(require('node:fs').readFileSync(0, 'utf8'), {
 window, document:{getElementById:id=>elements[id]}, restrictedReady:()=>true,
 restrictedHeaders:()=>({}), addLog(){}, fetch(url, options){
   requests.push(JSON.parse(options.body));
   return new Promise(resolve=>{respond=(data,status=200)=>resolve({status,json:async()=>data})});
 }
});
const tick = ()=>new Promise(setImmediate);
(async()=>{
 const mode=elements['local-coordination-mode'], result=elements['api-chat-result'];
 window.sendLocalModelChat();
 assert.equal(requests[0].coordination,'facts');
 assert.equal(requests[0].documents_folder,null);
 assert.equal(mode.value,'');
 respond({success:true, reply:'Quote',coordination:{calls:[{role:'select',model:'A'}]}});
 await tick();
 assert.match(result.textContent,/select .A./);
 window.sendLocalModelChat();
 assert.equal('coordination' in requests[1],false);
 respond({success:true,reply:'Normal'});
 await tick();
 mode.value='draft';
 elements['allow-labor-calculator'].checked=true;
 window.sendLocalModelChat();
 assert.equal(requests.length,2);
 elements['allow-labor-calculator'].checked=false;
 window.sendLocalModelChat();
 window.setDocumentReviewConversation('two');
 result.textContent='New conversation';
 respond({success:true,reply:'Old draft'});
 await tick();
 assert.equal(result.textContent,'New conversation');
 assert.equal(window._chatPending,false);
 mode.value='draft';
 window.sendLocalModelChat();
 const advice='The local reviewer flagged an unsupported claim. Supply the relevant facts or ask for placeholders.';
 respond({success:false,reply:null,error:advice},400);
 await tick();
 assert.equal(result.textContent,advice);
 assert.equal(mode.value,'');
 assert.equal(requests.length,4);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(["node", "-e", harness], input="\n".join(handlers), text=True,
                   check=True, timeout=10)


@pytest.mark.parametrize("mode,stage", [("facts", 1), ("facts", 2), ("draft", 1),
                                        ("draft", 2), ("draft", 3)])
@pytest.mark.parametrize("reason", ["length", "error", "load", "", "STOP", None, False, 7, [], {}])
def test_explicit_incomplete_worker_termination_is_withheld(rig, monkeypatch, mode, stage, reason):
    source = rig.save(ORIGINAL)
    rig.save(CORRECTED, source)
    before = rig.path.read_bytes()
    store = rig.panel._conversation_store()
    cid = store.create()["conversation_id"]
    store.update_task_fields(cid, {"constraints": ["Preserve the current fact."]})
    if mode == "facts":
        rig.replies = [{"indices": [1]}] * 2
        question = OTHER_WORDING
    else:
        rig.replies = [{"checks": ["Check the subject."]}, {"draft": "Partial draft marker."},
                       {"accept": True}]
        question = "Write a fictional reminder."
    original = chat.LocalOllama._request

    def wire(model, method, route, payload=None):
        result = original(model, method, route, payload)
        if (method, route) == ("POST", "/api/chat"):
            result["done_reason"] = reason if len(rig.calls) == stage else "stop"
        return result

    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    response = rig.send(mode, question, conversation_id=cid)
    assert response.status_code == 400
    assert response.json["error"] == "invalid, incomplete, or tool-calling local output"
    assert response.json["reply"] is None and response.json["success"] is False
    assert response.json["tools_executed"] == [] and response.json["memory_written"] is False
    assert response.json["authorization_inherited"] is False
    assert len(rig.calls) == stage
    assert "Partial draft marker." not in response.text
    saved = rig.reopen()._conversation_store().get(cid)
    assert [m["role"] for m in saved["messages"]] == ["user"]
    assert saved["messages"][0]["content"] == question
    assert rig.path.read_bytes() == before


@pytest.mark.parametrize("explicit_stop", [False, True])
@pytest.mark.parametrize("mode", ["facts", "draft", None])
def test_complete_and_legacy_termination_remain_usable(rig, monkeypatch, mode, explicit_stop):
    source = rig.save(ORIGINAL)
    rig.save(CORRECTED, source)
    before = rig.path.read_bytes()
    if mode == "facts":
        rig.replies = [{"indices": [1]}] * 2
        question = OTHER_WORDING
        workers = 2
    elif mode == "draft":
        rig.replies = [{"checks": ["Check."]}, {"draft": "Complete fictional note."}, {"accept": True}]
        question = "Write a fictional note."
        workers = 3
    else:
        rig.replies = [{"answer": "Hello."}]
        question = "Hello."
        workers = 1
    original = chat.LocalOllama._request

    def wire(model, method, route, payload=None):
        result = original(model, method, route, payload)
        if (method, route) == ("POST", "/api/chat") and explicit_stop:
            result["done_reason"] = "stop"
        return result

    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    response = rig.send(mode, question)
    assert response.status_code == 200, response.json
    assert len(rig.calls) == workers and rig.path.read_bytes() == before
    messages = rig.reopen()._conversation_store().get(response.json["conversation_id"])["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]
    if mode == "facts":
        assert response.json["reply"].endswith(CORRECTED)
        assert messages[-1]["source_references"][0]["revision"] == "2"
    elif mode == "draft":
        assert response.json["reply"].endswith("Complete fictional note.")
    else:
        assert response.json["reply"] == "Hello."
        assert "coordination" not in response.json


def test_ordinary_chat_explicit_token_limit_is_withheld(rig, monkeypatch):
    rig.replies = [{"answer": "Partial ordinary reply."}]
    original = chat.LocalOllama._request

    def wire(model, method, route, payload=None):
        result = original(model, method, route, payload)
        if (method, route) == ("POST", "/api/chat"):
            result["done_reason"] = "length"
        return result

    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    response = rig.send(None, "Hello.")
    assert response.status_code == 400 and response.json["reply"] is None
    assert len(rig.calls) == 1
    assert [m["role"] for m in rig.reopen()._conversation_store().get(
        response.json["conversation_id"])["messages"]] == ["user"]


@pytest.mark.parametrize("setting,thinking,disable", [
    ("1", {"values": [False, True]}, True),
    ("1", {"values": [True]}, False),
    ("1", {"values": [0, 1]}, False),
    ("1", {"values": ["low", "high"]}, False),
    ("1", None, False),
    ("true", {"values": [False, True]}, False),
    (None, {"values": [False, True]}, False),
])
def test_small_primary_with_explicit_peer_and_optional_unload(rig, monkeypatch, setting, thinking, disable):
    small = "qwen3:0.6b"
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", small)
    monkeypatch.setenv("ELYSIA_LOCAL_REVIEW_MODEL", A)
    if setting is None:
        monkeypatch.delenv("ELYSIA_LOCAL_LOW_MEMORY", raising=False)
    else:
        monkeypatch.setenv("ELYSIA_LOCAL_LOW_MEMORY", setting)
    rig.tags[1]["name"] = small
    sent = []
    original = chat.LocalOllama._request

    def wire(model, method, route, payload=None):
        result = original(model, method, route, payload)
        if route == "/api/show":
            result["thinking"] = thinking
        if route == "/api/chat":
            sent.append(payload)
        return result

    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    rig.replies = [{"answer": "Hello."}]
    assert rig.send(None, "Hello.").status_code == 200
    assert [p["model"] for p in sent] == [small]
    rig.replies = [{"checks": ["Mention pickup."]}, {"draft": "Ready for pickup."}, {"accept": True}]
    result = rig.send("draft", "Draft a note about pickup.")
    assert result.status_code == 200 and result.json["reply"].endswith("Ready for pickup.")
    assert [p["model"] for p in sent] == [small, A, small, A]
    for payload in sent:
        if setting == "1":
            assert type(payload["keep_alive"]) is int and payload["keep_alive"] == 0
        else:
            assert "keep_alive" not in payload
        if disable and payload["model"] == small:
            assert payload["think"] is False
        else:
            assert "think" not in payload
        assert payload["options"]["num_ctx"] == 8192 and payload["format"] == "json"


def test_small_primary_never_chooses_its_own_peer(rig, monkeypatch):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "qwen3:0.6b")
    monkeypatch.setenv("ELYSIA_LOCAL_LOW_MEMORY", "1")
    rig.tags[1]["name"] = "qwen3:0.6b"
    result = rig.send("draft", "Draft a note.")
    assert result.status_code == 503 and result.json["reply"] is None and rig.calls == []
