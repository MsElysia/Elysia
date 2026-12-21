"""Authenticated contained /api/chat rejects deterministic bad requests before writes."""
import json
import logging

import pytest

from project_guardian import local_memory_chat as chat
from test_chat_constraint_propagation import circuit, ask
from test_conversation_identity_gate import initialized
from test_control_panel_restricted_runtime import _auth, _memory, _panel, ORIGINAL, CORRECTED, OTHER_WORDING
from test_conversation_store_containment import snapshot
from test_intelligence_coordinator import rig

MARKER = "SYNTHETIC_PRIVATE_CHAT_INPUT"


def monitor(panel, monkeypatch):
    calls = []
    for name in ("_conversation_store", "_restricted_adapter"):
        actual = getattr(panel, name)
        def wrap(*args, _name=name, _actual=actual, **kwargs):
            calls.append(_name)
            return _actual(*args, **kwargs)
        monkeypatch.setattr(panel, name, wrap)
    def wire(*args, **kwargs):
        calls.append("model transport")
        raise AssertionError("unexpected model transport")
    monkeypatch.setattr(chat.LocalOllama, "_request", wire)
    return calls


BODIES = [
    ("truncated", '{"message":"' + MARKER, "application/json"),
    ("trailing", '{"message":"hello"}' + MARKER, "application/json"),
    ("empty", "", "application/json"),
    ("unsupported", MARKER, "text/plain"),
    ("malformed-utf8", b'{"message":"\xff"}', "application/json"),
    ("array", '["' + MARKER + '"]', "application/json"),
    ("empty-array", "[]", "application/json"),
    ("scalar-string", json.dumps(MARKER), "application/json"),
    ("scalar-number", "123", "application/json"),
    ("scalar-zero", "0", "application/json"),
    ("scalar-bool", "true", "application/json"),
    ("null", "null", "application/json"),
    ("deeply-nested", "["*2000+"0"+"]"*2000, "application/json"),
    ("nonfinite-flag", '{"message":"Synthetic question","allow_calculator":NaN}', "application/json"),
    ("nonfinite-task", '{"message":"Synthetic question","use_local_model":true,"task_update":{"memory_refs":[{"revision":Infinity}]}}', "application/json"),
    ("exponent-overflow", '{"message":"Synthetic question","allow_calculator":1e999}', "application/json"),
    ("missing-message", "{}", "application/json"),
] + [(f"message-{name}", json.dumps({"message": val, "use_local_model": True}), "application/json")
     for name, val in [("list", [MARKER]), ("dict", {"secret": MARKER}), ("true", True),
                       ("false", False), ("number", 42), ("zero", 0), ("null", None),
                       ("empty-list", []), ("empty-dict", {}), ("empty-string", ""), ("blank", " \t\n")]]


@pytest.mark.parametrize("name,body,media", BODIES, ids=[b[0] for b in BODIES])
def test_bad_body_before_protected_access(initialized, tmp_path, monkeypatch, caplog, name, body, media):
    panel, store, a, b = initialized
    calls = monitor(panel, monkeypatch)
    before = snapshot(tmp_path)
    caplog.clear()
    result = panel.app.test_client().post("/api/chat", headers=_auth(panel), data=body, content_type=media)
    assert result.status_code in (400, 415), result.get_data(as_text=True)
    value = result.get_json()
    assert value.get("success") is False and value.get("reply") is None and value.get("error")
    assert MARKER not in result.get_data(as_text=True) + caplog.text
    assert all(rec.exc_info is None and not rec.stack_info for rec in caplog.records)
    assert not calls and snapshot(tmp_path) == before


@pytest.mark.parametrize("extra", [
    {"coordination": [MARKER]}, {"coordination": {"private": MARKER}}, {"coordination": MARKER},
    {"coordination": None}, {"coordination": True}, {"documents_folder": [MARKER]},
    {"conversation_id": {"id": MARKER}}, {"conversation_id": MARKER},
    {"task_update": [MARKER]}, {"task_update": {"constraints": [None]}},
    {"task_update": {"objective": "x"*801}}, {"coordination":"facts", "allow_calculator":"true"},
    {"coordination":"draft", "task_update": {}}, {"saved_facts_only": True},
], ids=["coord-list","coord-dict","coord-string","coord-null","coord-bool","folder",
        "id-type","id-format","task-type","task-constraints","task-objective","review-tools","review-edit","model-free-conflict"])
def test_bad_fields_before_protected_access(initialized, tmp_path, monkeypatch, extra):
    panel, store, a, b = initialized
    calls = monitor(panel, monkeypatch)
    before = snapshot(tmp_path)
    payload = {"message": "Synthetic question", "use_local_model": True, "conversation_id": a, **extra}
    result = panel.app.test_client().post("/api/chat", headers=_auth(panel), json=payload)
    assert result.status_code == 400, result.get_json()
    assert result.get_json().get("success") is False and not result.get_json().get("reply")
    assert MARKER not in result.get_data(as_text=True)
    assert not calls and snapshot(tmp_path) == before


@pytest.mark.parametrize("mode,question,existing", [
    (None,"x"*801,True), (None,"the and of???",True), (None,"x"*801,False),
    (None,"!!!",False), ("facts","x"*801,True), ("facts","???",True),
    ("facts","???",False), ("draft","x"*801,True), ("draft","x"*801,False),
], ids=["ordinary-long-existing","ordinary-tokenless-existing","ordinary-long-first",
        "ordinary-tokenless-first","facts-long-existing","facts-tokenless-existing",
        "facts-tokenless-first","draft-long-existing","draft-long-first"])
def test_invalid_question_never_changes_conversation(initialized,tmp_path,monkeypatch,mode,question,existing):
    panel,store,a,b = initialized
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL","llama3.2:3b")
    # Keep a real initialized A/B and observe actual writes on BASE; only model
    # transport substituted. A valid task edit used to precede late refusal.
    calls = monitor(panel,monkeypatch)
    before = snapshot(tmp_path)
    payload = {"message":"  "+question+"  ","use_local_model":True}
    if existing: payload["conversation_id"] = a
    if mode: payload["coordination"] = mode
    else:
        payload["task_update"] = {"title":"Synthetic updated title","objective":"Synthetic updated goal"}
        payload["allow_documents_search"] = True
        payload["documents_folder"] = str(tmp_path)
        payload["allow_calculator"] = True
    res = panel.app.test_client().post("/api/chat",headers=_auth(panel),json=payload)
    after = snapshot(tmp_path)
    assert res.status_code == 400, res.get_json()
    assert res.get_json().get("success") is False and res.get_json().get("reply") is None
    assert after == before, f"changed paths: {sorted(k for k in set(before)|set(after) if before.get(k)!=after.get(k))}"
    assert not calls


def test_denied_malformed_body_not_parsed(tmp_path, monkeypatch):
    from flask import Request
    panel = _panel(_memory(tmp_path/"memory.json"),config={"contained_startup":True,"disposable_root":str(tmp_path)})
    calls = monitor(panel,monkeypatch)
    def never(*args,**kwargs):
        pytest.fail("denied request parsed body")
    monkeypatch.setattr(Request,"get_json",never)
    monkeypatch.setattr(Request,"get_data",never)
    before = snapshot(tmp_path)
    res = panel.app.test_client().post("/api/chat",data="{bad",content_type="application/json")
    # Avoid response.get_json patched method: only status and bytes needed.
    assert res.status_code == 401 and not calls and snapshot(tmp_path)==before


@pytest.mark.parametrize("saved", [False,True])
def test_model_free_token_rule_before_adapter(initialized,tmp_path,monkeypatch,saved):
    panel,store,a,b=initialized
    calls=monitor(panel,monkeypatch)
    before=snapshot(tmp_path)
    res=panel.app.test_client().post("/api/chat",headers=_auth(panel),
          json={"message":"???","saved_facts_only":saved})
    assert res.status_code==400 and res.get_json()["error"]=="query has no content words"
    assert not calls and snapshot(tmp_path)==before


def test_valid_800_stripped_and_retry(circuit,tmp_path):
    reopen,captured=circuit
    panel=reopen()
    first=ask(panel,message="Hello.",task_update={"title":"Initial title"})
    assert first.status_code==200,first.get_json()
    a=first.get_json()["conversation_id"]
    store=panel._conversation_store()
    b=store.create(objective="Other objective")["conversation_id"]
    before=snapshot(tmp_path)
    invalid=ask(panel,a,message="x"*801,task_update={"title":"Rejected title"})
    assert invalid.status_code==400 and snapshot(tmp_path)==before
    good=ask(panel,a,message="  "+"x"*800+"  ",task_update={"title":"Accepted title"},
             allow_calculator="true",allow_documents_search=1)
    assert good.status_code==200,good.get_json()
    assert not any(row["authorized"] for row in captured[-1]["capabilities"]
               if row["name"] in ("calculator.labor","local.documents.search"))
    rec=reopen()._conversation_store().get(a)
    assert rec["title"]=="Accepted title"
    assert rec["messages"][-2]["content"]=="x"*800 and rec["messages"][-1]["role"]=="assistant"
    assert store.get(b)["objective"]=="Other objective"


def test_mode_specific_controls_and_runtime_failure(rig,monkeypatch):
    source=rig.save(ORIGINAL);rig.save(CORRECTED,source)
    panel=rig.panel
    store=panel._conversation_store()
    a=store.create(objective="Synthetic goal")["conversation_id"]
    # No-model path has its own token and length rules.
    for mode in (False,True):
        res=rig.client.post("/api/chat",headers=rig.headers,
             json={"message":OTHER_WORDING+" "+("sample "*130),"saved_facts_only":mode})
        assert res.status_code==200 and res.get_json()["provider"]=="restricted-memory"
    rig.replies=[{"indices":[1]},{"indices":[1]}]
    res=rig.send("facts",conversation_id=a)
    assert res.status_code==200,res.get_json()
    rig.replies=[{"checks":["Preserve punctuation."]},{"draft":"Fictional."},{"accept":True}]
    res=rig.send("draft","???",conversation_id=a)
    assert res.status_code==200,res.get_json()
    assert store.get(a)["messages"][-1]["kind"]=="draft_reviewed"
    before=store.get(a)["messages"]
    original=chat.LocalOllama._request
    def stopped(model,method,route,payload=None):
        if route=="/api/show":
            raise chat.ChatBoundaryError("local model unavailable")
        return original(model,method,route,payload)
    monkeypatch.setattr(chat.LocalOllama,"_request",stopped)
    res=rig.send(None,"Valid runtime failure question",conversation_id=a)
    assert res.status_code==503 and not res.get_json()["reply"]
    saved=rig.reopen()._conversation_store().get(a)["messages"]
    assert saved[:-1]==before and saved[-1]["role"]=="user" and saved[-1]["content"]=="Valid runtime failure question"
    monkeypatch.delenv("ELYSIA_LOCAL_MODEL",raising=False)
    after=store.get(a)
    res=rig.send(None,"Configured model absent",conversation_id=a)
    assert res.status_code==503 and res.get_json()["error"]=="local_model_not_configured"
    assert store.get(a)==after


@pytest.mark.parametrize("fragment,existing", [
    ('"message":NaN,"message":"Synthetic healthy query"', True),
    ('"message":Infinity,"message":"Synthetic healthy query"', True),
    ('"message":"Synthetic healthy query","task_update":{"title":"Changed title","legacy":-Infinity,"legacy":null}', True),
    ('"message":"Synthetic healthy query","ignored":1e999,"ignored":0', True),
    ('"message":"Synthetic first send","unused":NaN,"unused":0', False),
    ('"message":"Synthetic query","unused":[{"sample":-1e999}],"unused":null', True),
    ('"message":"Synthetic query","unused":NaN,"unused":{"marker":"SYNTHETIC_PRIVATE_CHAT_INPUT"}', True),
], ids=["overwritten-nan","overwritten-infinity","nested-negative-infinity",
        "overwritten-overflow","first-send-nan","discarded-array-negative-overflow","private-marker"])
def test_overwritten_nonfinite_refused_before_access(circuit,tmp_path,monkeypatch,caplog,fragment,existing):
    reopen,captured=circuit
    panel=reopen()
    store=panel._conversation_store()
    a=store.create(objective="Synthetic A")["conversation_id"]
    store.create(objective="Synthetic B")
    calls=[]
    for name in ("_conversation_store","_restricted_adapter"):
        actual=getattr(panel,name)
        def wrap(*args,_actual=actual,_name=name,**kwargs):
            calls.append(_name)
            return _actual(*args,**kwargs)
        monkeypatch.setattr(panel,name,wrap)
    body='{'+fragment+',"use_local_model":true'
    if existing:
        body+=',"conversation_id":'+json.dumps(a)
    body+='}'
    before=snapshot(tmp_path)
    caplog.clear()
    res=panel.app.test_client().post("/api/chat",headers=_auth(panel),data=body,content_type="application/json")
    after=snapshot(tmp_path)
    assert (res.status_code, calls, len(captured), after==before)==(400, [], 0, True)
    assert res.get_json()["success"] is False and res.get_json()["reply"] is None
    assert MARKER not in res.get_data(as_text=True)+caplog.text
    assert all(rec.exc_info is None and not rec.stack_info for rec in caplog.records)


@pytest.mark.parametrize("media",["application/json","application/vnd.elysia+json"])
def test_finite_duplicate_and_quoted_token_controls(circuit,media):
    reopen,captured=circuit
    panel=reopen()
    body='{"message":"First value","message":"Synthetic NaN Infinity example",'
    body+='"ignored":1e200,"ignored":-0.125,"use_local_model":true}'
    res=panel.app.test_client().post("/api/chat",headers=_auth(panel),data=body,content_type=media)
    assert res.status_code==200,res.get_json()
    cid=res.get_json()["conversation_id"]
    saved=reopen()._conversation_store().get(cid)["messages"]
    assert len(captured)==1 and saved[-2]["content"]=="Synthetic NaN Infinity example"


@pytest.mark.parametrize("question",["???","x"*801])
def test_invalid_question_precedes_missing_model_configuration(initialized,tmp_path,monkeypatch,question):
    panel,store,a,b=initialized
    monkeypatch.delenv("ELYSIA_LOCAL_MODEL",raising=False)
    calls=monitor(panel,monkeypatch)
    before=snapshot(tmp_path)
    res=panel.app.test_client().post("/api/chat",headers=_auth(panel),
        json={"message":question,"conversation_id":a,"use_local_model":True})
    assert res.status_code==400 and not calls and snapshot(tmp_path)==before


def test_first_send_runtime_failure_persists_and_retry(rig,monkeypatch):
    original=chat.LocalOllama._request
    def stopped(model,method,route,payload=None):
        if route=="/api/show":
            raise chat.ChatBoundaryError("local model unavailable")
        return original(model,method,route,payload)
    monkeypatch.setattr(chat.LocalOllama,"_request",stopped)
    result=rig.send(None,"Valid first request")
    assert result.status_code==503
    cid=result.get_json()["conversation_id"]
    messages=rig.reopen()._conversation_store().get(cid)["messages"]
    assert len(messages)==1 and messages[0]["role"]=="user" and messages[0]["content"]=="Valid first request"
    monkeypatch.setattr(chat.LocalOllama,"_request",original)
    rig.replies=[{"answer":"Synthetic reply"}]
    retry=rig.send(None,"Valid retry",conversation_id=cid)
    assert retry.status_code==200,retry.get_json()
    saved=rig.reopen()._conversation_store().get(cid)["messages"]
    assert saved[:1]==messages and len(saved)==3 and saved[-1]["role"]=="assistant"
