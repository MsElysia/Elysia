"""Persisted message admission at the authoritative reader, not input repair."""
import copy
import json
from contextlib import contextmanager

import pytest

from project_guardian import conversation_continuity as cc
from project_guardian import local_memory_chat as chat
from test_conversation_identity_gate import initialized
from test_conversation_store_containment import snapshot
from test_control_panel_restricted_runtime import _auth

MARKER = "Synthetic private rejected message"
ERROR = "malformed conversation record"


def setup_record(panel, store, a, b):
    # Writer-generated messages, actual authenticated task state and checkpoint.
    store.append_message(a, role="user", content="Earlier synthetic question.")
    store.append_message(a, role="assistant", content=MARKER)
    store.append_message(b, role="system", content="Healthy sibling message.")
    client = panel.app.test_client()
    state = client.post(f"/api/conversations/{a}/task-state", headers=_auth(panel),
                        json={"expected_revision":0, "outstanding_steps":["Review synthetic record."],
                              "next_safe_action":"Review synthetic record."})
    assert state.status_code == 200, state.get_json()
    return state.get_json()["checkpoint"]


def corrupt_record(store, a, fault):
    record = store.get(a)
    messages = record["messages"]
    row = messages[-1]
    if fault == "list-null": record["messages"] = None
    elif fault == "list-object": record["messages"] = {"role":"user","content":MARKER}
    elif fault == "row-null": messages[1] = None
    elif fault == "row-string": messages[1] = MARKER
    elif fault == "row-empty": messages[1] = {}
    elif fault == "role-missing": row.pop("role")
    elif fault == "role-invalid": row["role"] = "tool"
    elif fault == "role-list": row["role"] = []
    elif fault == "content-missing": row.pop("content")
    elif fault == "content-object": row["content"] = {"private":MARKER}
    elif fault == "content-null": row["content"] = None
    elif fault == "id-number": row["message_id"] = 21
    elif fault == "id-null": row["message_id"] = None
    elif fault == "id-blank": row["message_id"] = " \t"
    elif fault == "id-duplicate": row["message_id"] = messages[0]["message_id"]
    elif fault == "id-object": row["message_id"] = {"value":MARKER}
    elif fault.startswith("raw-"):
        raw = json.dumps(record, separators=(",",":"))
        if fault == "raw-root":
            raw = '{"messages":[{}],'+raw[1:]
        elif fault == "raw-root-escaped":
            raw = r'{"\u006dessages":'+json.dumps(messages,separators=(",",":"))+','+raw[1:]
        elif fault == "raw-role":
            raw = raw.replace('"role":"assistant"', '"role":"tool","role":"assistant"', 1)
        elif fault == "raw-content":
            raw = raw.replace('"content":'+json.dumps(MARKER), r'"\u0063ontent":"Discarded value","content":'+json.dumps(MARKER), 1)
        elif fault == "raw-id":
            ident = json.dumps(row["message_id"])
            raw = raw.replace('"message_id":'+ident, '"message_id":'+ident+',"message_id":'+ident, 1)
        else:
            raise AssertionError(fault)
        assert json.loads(raw) == record  # Ordinary decoder loses the ambiguity.
        store._conv_path(a).write_text(raw,encoding="utf-8")
        return
    else:
        raise AssertionError(fault)
    store._conv_path(a).write_text(json.dumps(record),encoding="utf-8")


FAULTS = ["list-null","list-object","row-null","row-string","row-empty","role-missing",
          "role-invalid","role-list","content-missing","content-object","content-null",
          "id-number","id-null","id-blank","id-duplicate","id-object",
          "raw-root","raw-root-escaped","raw-role","raw-content","raw-id"]


def wire_fixture(monkeypatch):
    calls = []
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL","fixture-admission:1")
    monkeypatch.setenv("ELYSIA_CONTEXT_BUDGET_TOKENS","8192")
    def inert(model,method,route,payload=None):
        calls.append((method,route,copy.deepcopy(payload)))
        if route == "/api/tags":
            return {"models":[{"name":model.model,"digest":"a"*64}]}
        if route == "/api/show":
            return {"model_info":{"general.architecture":"fixture"}}
        assert route == "/api/chat"
        return {"done":True,"model":model.model,"message":{"content":json.dumps({"answer":"Synthetic reply."})}}
    monkeypatch.setattr(chat.LocalOllama,"_request",inert)
    return calls


@pytest.mark.parametrize("checkpoint", ["healthy","degraded","absent"])
@pytest.mark.parametrize("fault",FAULTS)
def test_actual_invalid_record_routes(initialized,tmp_path,monkeypatch,checkpoint,fault):
    panel,store,a,b=initialized
    cp=setup_record(panel,store,a,b)
    if checkpoint=="degraded":
        cp["content_sha256"]="0"*64
        store._checkpoint_path(a).write_text(json.dumps(cp),encoding="utf-8")
    elif checkpoint=="absent":
        store._checkpoint_path(a).unlink()
    corrupt_record(store,a,fault)
    before=snapshot(tmp_path)
    sibling=store.get(b)
    calls=wire_fixture(monkeypatch)
    client=panel.app.test_client()
    path=f"/api/conversations/{a}"
    routes=[
        ("GET",path,None), ("POST",path+"/resume",{}),
        ("GET",path+"/checkpoint",None), ("GET",path+"/task-state",None),
        ("POST","/api/chat",{"conversation_id":a,"message":"Synthetic question","use_local_model":True}),
        ("POST","/api/chat",{"conversation_id":a,"message":"Synthetic question","use_local_model":True,
                            "task_update":{"objective":"Synthetic edited objective"}}),
        ("PATCH",path,{"title":"Synthetic edit"}),
        ("POST",path+"/checkpoint",{}),
        ("POST",path+"/task-state",{"expected_revision":1,"outstanding_steps":["Other synthetic step."]}),
    ]
    results=[]
    for method,url,data in routes:
        count=len(calls)
        res=client.open(url,method=method,headers=_auth(panel),json=data)
        info=res.get_json() or {}
        results.append((method,url.split(a)[-1],res.status_code,info.get("error"),
                        len(calls)-count,snapshot(tmp_path)==before,
                        MARKER in res.get_data(as_text=True),
                        any(key in info for key in ("conversation","checkpoint"))))
    assert store.get(b)==sibling
    # Collect the complete actual route matrix before asserting, so the BASE
    # reproduction records the real status/side effects, not just one failure.
    print("ROUTES",checkpoint,fault,results)
    assert all(status in (400,404) and error==ERROR and wire==0 and unchanged
               and not leaked and not exposed
               for _,_,status,error,wire,unchanged,leaked,exposed in results), results
    assert not calls and snapshot(tmp_path)==before
    with pytest.raises(cc.ContinuityError,match="^"+ERROR+"$"):
        store.get(a)
    with pytest.raises(cc.ContinuityError,match="^"+ERROR+"$"):
        store.get_checkpoint(a)
    assert snapshot(tmp_path)==before


@pytest.mark.parametrize("checkpoint", ["healthy","degraded"])
def test_healthy_record_checkpoint_control(initialized,tmp_path,monkeypatch,checkpoint):
    panel,store,a,b=initialized
    cp=setup_record(panel,store,a,b)
    if checkpoint=="degraded":
        cp["content_sha256"]="0"*64
        store._checkpoint_path(a).write_text(json.dumps(cp),encoding="utf-8")
    before=snapshot(tmp_path)
    client=panel.app.test_client()
    path=f"/api/conversations/{a}"
    for method,url in [("GET",path),("POST",path+"/resume")]:
        response=client.open(url,method=method,headers=_auth(panel))
        assert response.status_code==200,response.get_json()
        assert bool(response.get_json().get("checkpoint_unavailable"))==(checkpoint=="degraded")
        if checkpoint=="degraded":
            assert response.get_json()["checkpoint"] is None
    for tail in ("/checkpoint","/task-state"):
        response=client.get(path+tail,headers=_auth(panel))
        assert response.status_code==(400 if checkpoint=="degraded" else 200)
    assert snapshot(tmp_path)==before
    calls=wire_fixture(monkeypatch)
    result=client.post("/api/chat",headers=_auth(panel),json={
        "conversation_id":a,"message":"Synthetic healthy question","use_local_model":True,
        "task_update":{"objective":"Synthetic updated objective"}})
    if checkpoint=="degraded":
        assert result.status_code==400 and not calls and snapshot(tmp_path)==before
    else:
        assert result.status_code==200,result.get_json()
        assert [route for _,route,_ in calls]==["/api/tags","/api/show","/api/chat"]
        saved=cc.ConversationStore(store.root,outcome_store=object()).get(a)
        assert saved["objective"]=="Synthetic updated objective"
        assert saved["messages"][-1]["content"]=="Synthetic reply."


@pytest.mark.parametrize("field", ["source_references","source_id","revision","chunk_id","source_sha256"])
def test_ambiguous_references_cannot_bypass_history_withholding(initialized,tmp_path,monkeypatch,field):
    from project_guardian.document_ingestion import DocumentLibrary
    panel,store,a,b=initialized
    library=DocumentLibrary(panel._runtime_memory_core())
    receipt=library.import_bytes("historic.txt",MARKER.encode())
    row=library.search("Synthetic private rejected message",context_distinct=True)[0]
    store.append_message(a,role="user",content="Earlier question.")
    store.append_message(a,role="assistant",content=MARKER,source_references=[{
        "source_id":receipt["source_id"],"chunk_id":row["chunk_id"],
        "revision":1,"source_sha256":row["content_sha256"]}])
    record=store.get(a)
    assert chat._history_fact_links(record["messages"][-1]) is None
    refs=record["messages"][-1]["source_references"]
    raw=json.dumps(record,separators=(",",":"))
    # Last-value wins removes the actual document provenance and would replay
    # the historical assistant text as if it were ordinary uncited dialogue.
    original='"source_references":'+json.dumps(refs,separators=(",",":"))
    if field=="source_references":
        altered=raw.replace(original,original+',"source_references":[]',1)
        assert json.loads(altered)["messages"][-1]["source_references"]==[]
    else:
        key=json.dumps(field)+":"
        original_field=key+json.dumps(refs[0][field])
        altered=raw.replace(original_field,key+json.dumps("Discarded synthetic value")+","+original_field,1)
        assert json.loads(altered)==record
    assert altered!=raw
    store._conv_path(a).write_text(altered,encoding="utf-8")
    before=snapshot(tmp_path)
    calls=wire_fixture(monkeypatch)
    result=panel.app.test_client().post("/api/chat",headers=_auth(panel),json={
        "conversation_id":a,"message":"Hello again.","use_local_model":True})
    leaked=any(MARKER in json.dumps(payload) for _,route,payload in calls if route=="/api/chat")
    print("PROVENANCE",result.status_code,"wire",len(calls),"historical marker sent",leaked)
    assert result.status_code==400 and result.get_json()["error"]==ERROR
    assert not calls and snapshot(tmp_path)==before


def test_legacy_omissions_and_opaque_metadata_unchanged(initialized,tmp_path,monkeypatch):
    panel,store,a,b=initialized
    store.append_message(a,role="user",content="Legacy user message.")
    store.append_message(a,role="system",content="Legacy system message.")
    store.append_message(a,role="assistant",content="Legacy assistant message.")
    record=store.get(a)
    first,second,third=record["messages"]
    for field in ("message_id","kind","ts"):
        first.pop(field)
    second["message_id"]="legacy identity / 01"
    second["kind"]={"historical":"opaque"}
    second["ts"]={"historical":12}
    second["unknown"]={"role":"opaque","messages":[{}]}
    third["content"]="  legacy padded text  "
    third["kind"]="historical arbitrary class"
    raw=json.dumps(record,separators=(",",":"))
    # Opaque/unknown keys retain preexisting last-value semantics, even when
    # the nested metadata happens to use a core field's name.
    raw=raw.replace('"historical":"opaque"','"historical":"old","historical":"opaque"',1)
    raw=raw.replace('"role":"opaque"','"role":"old","role":"opaque"',1)
    raw=raw.replace('"kind":"historical arbitrary class"','"kind":"old","kind":"historical arbitrary class"',1)
    assert json.loads(raw)==record
    store._conv_path(a).write_text(raw,encoding="utf-8")
    before=snapshot(tmp_path)
    assert store.get(a)==record
    res=panel.app.test_client().get(f"/api/conversations/{a}",headers=_auth(panel))
    assert res.status_code==200 and res.get_json()["conversation"]==record
    assert snapshot(tmp_path)==before
    cp=store.write_checkpoint(a,reason="operator")
    assert cp["source_message_ids"]==[second["message_id"],third["message_id"]]
    calls=wire_fixture(monkeypatch)
    result=panel.app.test_client().post("/api/chat",headers=_auth(panel),json={
        "conversation_id":a,"message":"Synthetic new turn.","use_local_model":True})
    assert result.status_code==200,result.get_json()
    reopened=cc.ConversationStore(store.root,outcome_store=object()).get(a)
    assert reopened["messages"][:3]==record["messages"]
    assert reopened["messages"][-1]["content"]=="Synthetic reply."
    assert sum(route=="/api/chat" for _,route,_ in calls)==1
    empty=store.get(b)
    empty.pop("messages")
    raw=json.dumps(empty)
    store._conv_path(b).write_text(raw,encoding="utf-8")
    assert store.get(b)==empty and store._conv_path(b).read_text()==raw
    store.append_message(b,role="user",content="First legacy turn.")
    assert store.get(b)["messages"][-1]["content"]=="First legacy turn."
    legacy=store.get(b)
    legacy["messages"][0]["content"]="x"*8001
    legacy["messages"][0]["source_references"]={"historical":"not a replayable reference"}
    store._conv_path(b).write_text(json.dumps(legacy),encoding="utf-8")
    assert store.get(b)==legacy


def test_retained_oldest_invalid_row_fences_archive_and_guards(tmp_path):
    store=cc.ConversationStore(tmp_path,outcome_store=object())
    cid=store.create(objective="Synthetic retention")["conversation_id"]
    for i in range(cc.MAX_MESSAGES_RETAINED+1):
        store.append_message(cid,role="user",content=f"Synthetic message {i}")
    good=store.get(cid)
    archive=store._conv_dir(cid)/"messages_archive.jsonl"
    original_archive=archive.read_bytes()
    damaged=copy.deepcopy(good)
    damaged["messages"][0]["content"]={"invalid":MARKER}  # outside recent prompt window
    store._conv_path(cid).write_text(json.dumps(damaged),encoding="utf-8")
    before=snapshot(tmp_path)
    entered=[]
    @contextmanager
    def guard():
        entered.append(True)
        yield
    for action in (
        lambda:store.append_message(cid,role="assistant",content="New message",commit_guard=guard),
        lambda:store.update_task_fields(cid,{"objective":"Synthetic edit"}),
        lambda:store.assemble_model_context(cid,"Synthetic question",budget_tokens=800),
        lambda:store.shutdown_checkpoint_if_dirty(cid),
        lambda:store.write_checkpoint(cid,reason="operator",force=True),
    ):
        with pytest.raises(cc.ContinuityError,match="^"+ERROR+"$"):
            action()
        assert snapshot(tmp_path)==before and not entered
    # Restore only the deliberately damaged synthetic fixture. Verify healthy
    # legacy overflow remains the exact old row, and no hidden repair occurs.
    good["messages"][0].pop("message_id")
    good["messages"][0]["kind"]={"legacy":"opaque"}
    store._conv_path(cid).write_text(json.dumps(good),encoding="utf-8")
    store.append_message(cid,role="assistant",content="Healthy next turn")
    lines=archive.read_bytes().splitlines()
    assert archive.read_bytes().startswith(original_archive)
    assert json.loads(lines[-1])==good["messages"][0]
    assert store.get(cid)["messages"][:-1]==good["messages"][1:]
    assembled=store.assemble_model_context(cid,"Synthetic question",budget_tokens=800)
    assert assembled["rolled_over"]
    reopened=cc.ConversationStore(tmp_path,outcome_store=object())
    assert reopened.get(cid)["messages"]==store.get(cid)["messages"]

def test_generated_duplicate_identity_not_persisted(tmp_path,monkeypatch):
    from types import SimpleNamespace
    store=cc.ConversationStore(tmp_path,outcome_store=object())
    cid=store.create(objective="Synthetic identity collision")["conversation_id"]
    record=store.append_message(cid,role="user",content="Prior synthetic turn")
    identity=record["messages"][0]["message_id"]
    monkeypatch.setattr(cc.uuid,"uuid4",lambda:SimpleNamespace(hex=identity.removeprefix("msg_")+"0"*20))
    before=snapshot(tmp_path)
    with pytest.raises(cc.ContinuityError,match="^"+ERROR+"$"):
        store.append_message(cid,role="assistant",content="Synthetic duplicate")
    assert snapshot(tmp_path)==before


def test_chat_interleaving_after_initial_record_read(initialized,tmp_path,monkeypatch):
    panel,store,a,b=initialized
    setup_record(panel,store,a,b)
    original=cc.ConversationStore.update_task_fields
    injected=[]
    def interleave(self,cid,updates,**kwargs):
        assert cid==a and not injected
        with self._lock:
            record=json.loads(self._conv_path(cid).read_bytes())
            record["messages"][-1]["content"]={}
            self._conv_path(cid).write_text(json.dumps(record),encoding="utf-8")
        injected.append(snapshot(tmp_path))
        return original(self,cid,updates,**kwargs)
    monkeypatch.setattr(cc.ConversationStore,"update_task_fields",interleave)
    calls=wire_fixture(monkeypatch)
    result=panel.app.test_client().post("/api/chat",headers=_auth(panel),json={
        "conversation_id":a,"message":"Synthetic question","use_local_model":True,
        "task_update":{"objective":"Synthetic edited objective"}})
    assert len(injected)==1
    assert result.status_code==400 and result.get_json()["error"]==ERROR
    assert not calls and snapshot(tmp_path)==injected[0]
