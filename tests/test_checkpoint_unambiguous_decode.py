"""Raw checkpoint duplicate keys must be refused before any trusted use."""
import json
from pathlib import Path

import pytest

from project_guardian import conversation_continuity as cc
from project_guardian import local_memory_chat as chat
from test_conversation_identity_gate import initialized
from test_control_panel_restricted_runtime import _auth, _panel, _memory
from test_conversation_store_containment import snapshot
from test_checkpoint_content_commitment import seed, corrupt, _synthesis_failure_seed
from test_checkpoint_identity_retry_fence import STEPS, ARGS, PLAN, EVALUATION
from test_chat_task_update_checkpoint_admission import forbid_transport
from test_synthesis_recovery import ScriptedModel

ERROR="ambiguous checkpoint JSON"
MARKER="Synthetic private duplicate value"


def duplicate(cp, kind):
    raw=json.dumps(cp,separators=(",",":"))
    if kind=="revision":
        return '{"revision":99,'+raw[1:]
    if kind=="objective":
        return '{"objective":'+json.dumps(MARKER)+','+raw[1:]
    if kind=="identical":
        return '{"revision":'+str(cp["revision"])+','+raw[1:]
    if kind=="escaped":
        return r'{"\u0072evision":99,'+raw[1:]
    if kind=="nested":
        return raw.replace('"operator_authored":{','"operator_authored":{"outstanding_steps":false,',1)
    if kind=="nested-identical":
        val=json.dumps(cp["operator_authored"]["outstanding_steps"])
        return raw.replace('"operator_authored":{','"operator_authored":{"outstanding_steps":'+val+',',1)
    if kind=="discarded-nested":
        return '{"operator_authored":{"nested": [{"x":0,"x":1}]},'+raw[1:]
    if kind=="late-conflict":
        return raw[:-1]+',"objective":'+json.dumps(MARKER)+'}'
    raise AssertionError(kind)


@pytest.mark.parametrize("kind",["revision","objective","identical","escaped","nested","nested-identical","discarded-nested","late-conflict"])
def test_raw_duplicate_read_and_retry(initialized,tmp_path,kind):
    _,store,a,b=initialized
    cp,_=seed(store,a,"retry")
    raw=duplicate(cp,kind)
    assert raw!=json.dumps(cp,separators=(",",":"))
    if kind!="late-conflict":
        assert json.loads(raw)==cp
    store._checkpoint_path(a).write_text(raw,encoding="utf-8")
    before=snapshot(tmp_path)
    with pytest.raises(cc.ContinuityError,match="^"+ERROR+"$"):
        store.get_checkpoint(a)
    with pytest.raises(cc.ContinuityError,match="^"+ERROR+"$"):
        store.commit_operator_task_state(a,expected_revision=0,outstanding_steps=STEPS)
    assert snapshot(tmp_path)==before


@pytest.mark.parametrize("operation",["ordinary","force","retry","edit","replan","bind","complete","reopen","execute","context"])
@pytest.mark.parametrize("kind",["revision","nested"])
def test_direct_admission_paths(initialized,tmp_path,monkeypatch,operation,kind):
    _,store,a,b=initialized
    cp,sid=seed(store,a,operation)
    rev=cp["revision"]
    raw=duplicate(cp,kind)
    assert json.loads(raw)==cp
    store._checkpoint_path(a).write_text(raw,encoding="utf-8")
    calls=forbid_transport(monkeypatch)
    before=snapshot(tmp_path)
    actions={
        "ordinary":lambda:store.write_checkpoint(a,reason="operator"),
        "force":lambda:store.write_checkpoint(a,reason="operator",force=True),
        "retry":lambda:store.commit_operator_task_state(a,expected_revision=0,outstanding_steps=STEPS),
        "edit":lambda:store.commit_operator_task_state(a,expected_revision=rev,outstanding_steps=["New synthetic"]),
        "replan":lambda:store.apply_validated_replan(a,expected_revision=rev,validated_plan=PLAN,evaluation=EVALUATION),
        "bind":lambda:store.bind_operator_step(a,step_id=sid,expected_revision=rev,capability="calculator.labor",arguments=ARGS),
        "complete":lambda:store.complete_operator_step(a,expected_revision=rev,step_id=sid),
        "reopen":lambda:store.reopen_operator_step(a,step_id=sid,expected_revision=rev),
        "execute":lambda:store.execute_verified_bound_step(a,step_id=sid,expected_revision=rev,
            authorize_calculator=True,authorize_record_completion=True),
        "context":lambda:store.assemble_model_context(a,"Synthetic question",budget_tokens=8192),
    }
    with pytest.raises(cc.ContinuityError,match="^"+ERROR+"$"):
        actions[operation]()
    assert not calls and snapshot(tmp_path)==before


@pytest.mark.parametrize("operation",["checkpoint-get","task-get","detail","resume","checkpoint-post","retry","edit","replan","bind","complete","reopen","execute-route","chat","chat-no-edit"])
def test_actual_routes_refuse_ambiguity(initialized,tmp_path,monkeypatch,operation):
    panel,store,a,b=initialized
    cp,sid=seed(store,a,operation)
    rev=cp["revision"]
    raw=duplicate(cp,"objective")
    assert json.loads(raw)==cp
    store._checkpoint_path(a).write_text(raw,encoding="utf-8")
    real_calculator=chat.calculate_local
    calls=forbid_transport(monkeypatch)
    if operation=="execute-route":
        def spy(*args,**kwargs):
            calls.append("actual calculator")
            return real_calculator(*args,**kwargs)
        monkeypatch.setattr(chat,"calculate_local",spy)
    before=snapshot(tmp_path)
    path=f"/api/conversations/{a}"
    routes={
        "checkpoint-get":("GET",path+"/checkpoint",None),
        "task-get":("GET",path+"/task-state",None),
        "detail":("GET",path,None),
        "resume":("POST",path+"/resume",{}),
        "checkpoint-post":("POST",path+"/checkpoint",{}),
        "retry":("POST",path+"/task-state",{"expected_revision":0,"outstanding_steps":STEPS}),
        "edit":("POST",path+"/task-state",{"expected_revision":rev,"outstanding_steps":["New synthetic"]}),
        "replan":("POST","/api/composition/apply-replan",{"conversation_id":a,"expected_revision":rev,"validated":PLAN,"evaluation":EVALUATION}),
        "bind":("POST",f"{path}/task-steps/{sid}/bind",{"expected_revision":rev,"capability":"calculator.labor","arguments":ARGS}),
        "complete":("POST",f"{path}/task-steps/{sid}/complete",{"expected_revision":rev}),
        "reopen":("POST",f"{path}/task-steps/{sid}/reopen",{"expected_revision":rev}),
        "execute-route":("POST",f"{path}/task-steps/{sid}/execute",{"expected_revision":rev,"authorize_calculator":True,"authorize_record_completion":True}),
        "chat":("POST","/api/chat",{"conversation_id":a,"use_local_model":True,"message":"Synthetic question","task_update":{"objective":"New objective"}}),
        "chat-no-edit":("POST","/api/chat",{"conversation_id":a,"use_local_model":True,"message":"Synthetic question"}),
    }
    method,url,data=routes[operation]
    res=panel.app.test_client().open(url,method=method,headers=_auth(panel),json=data)
    assert res.status_code in (400,404),res.get_json()
    assert res.get_json()["error"]==ERROR
    assert MARKER not in res.get_data(as_text=True)
    assert not calls and snapshot(tmp_path)==before


@pytest.mark.parametrize("operation",["ordinary","operator","calculator"])
def test_duplicate_readback_restores_previous(initialized,tmp_path,monkeypatch,operation):
    panel,store,a,b=initialized
    cp,sid=seed(store,a,"execute" if operation=="calculator" else "ordinary" if operation=="ordinary" else "retry")
    path=store._checkpoint_path(a)
    old=path.read_bytes()
    record=store._conv_path(a).read_bytes()
    index=store._index_path().read_bytes()
    other=store._conv_path(b).read_bytes()
    real=cc.os.replace
    faults=[]
    def replace(source,destination,*args,**kwargs):
        result=real(source,destination,*args,**kwargs)
        if Path(destination)==path and not faults:
            payload=json.loads(path.read_bytes())
            raw=duplicate(payload,"escaped")
            assert json.loads(raw)==payload
            path.write_text(raw,encoding="utf-8")
            faults.append(True)
        return result
    monkeypatch.setattr(cc.os,"replace",replace)
    actual=chat.calculate_local
    calls=[]
    def spy(*args,**kwargs):
        calls.append(True)
        return actual(*args,**kwargs)
    monkeypatch.setattr(chat,"calculate_local",spy)
    if operation=="calculator":
        eid="exec_000000000000d001"
        res=panel.app.test_client().post(f"/api/conversations/{a}/task-steps/{sid}/execute",
          headers=_auth(panel),json={"expected_revision":cp["revision"],"execution_id":eid,
                "authorize_calculator":True,"authorize_record_completion":True})
        assert res.status_code==400 and "recoverable execution_id=" in res.get_json()["error"]
        receipt=json.loads((store._conv_dir(a)/f"{eid}.pending.json").read_text())
        assert receipt["receipt"]["verified"] and calls==[True]
    else:
        with pytest.raises(cc.ContinuityError,match="checkpoint readback mismatch"):
            if operation=="ordinary": store.write_checkpoint(a,reason="operator",force=True)
            else: store.commit_operator_task_state(a,expected_revision=1,outstanding_steps=["New step"])
        assert not calls
    assert faults==[True] and path.read_bytes()==old and store._conv_path(a).read_bytes()==record
    assert store._index_path().read_bytes()==index and store._conv_path(b).read_bytes()==other


@pytest.mark.parametrize("midflight",[False,True],ids=["refresh-readback","midflight-predecessor"])
def test_synthesis_failure_ambiguity_preserves_real_attempt(initialized,tmp_path,monkeypatch,midflight):
    panel,store,a,b=initialized
    calc,synth,before=_synthesis_failure_seed(store,a)
    path=store._checkpoint_path(a)
    previous=path.read_bytes()
    other=store._conv_path(b).read_bytes()
    index=store._index_path().read_bytes()
    feedback=store.outcome_store.path.read_bytes()
    model=ScriptedModel('{"draft":"bad"}','{"draft":"still bad"}')
    faults=[]
    if midflight:
        real_generate=model.generate
        def generate(*args,**kwargs):
            result=real_generate(*args,**kwargs)
            if len(model.calls)==2:
                raw=duplicate(json.loads(previous),"discarded-nested")
                path.write_text(raw,encoding="utf-8")
                faults.append(path.read_bytes())
            return result
        model.generate=generate
    else:
        real=cc.os.replace
        def replace(source,destination,*args,**kwargs):
            result=real(source,destination,*args,**kwargs)
            if Path(destination)==path and not faults:
                payload=json.loads(path.read_bytes())
                path.write_text(duplicate(payload,"discarded-nested"),encoding="utf-8")
                faults.append(path.read_bytes())
            return result
        monkeypatch.setattr(cc.os,"replace",replace)
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL","fixture-synthesis:1")
    monkeypatch.setattr(chat,"LocalOllama",lambda *args,**kwargs:model)
    eid="exec_000000000000d002"
    url=f"/api/conversations/{a}/task-steps/{synth}/execute"
    body={"expected_revision":before["checkpoint_revision"],"execution_id":eid,
          "authorize_compose_synthesize":True,"authorize_record_completion":True}
    res=panel.app.test_client().post(url,headers=_auth(panel),json=body)
    assert res.status_code==400
    flags=res.get_json()
    assert (flags["failure_recorded"],flags["checkpoint_saved"],flags["index_saved"])==(True,False,False)
    assert len(model.calls)==2 and len(faults)==1
    assert path.read_bytes()==(faults[0] if midflight else previous)
    assert store._conv_path(b).read_bytes()==other and store._index_path().read_bytes()==index
    assert store.outcome_store.path.read_bytes()==feedback
    reopened=cc.ConversationStore(store.root)
    step=next(s for s in reopened.get(a)["task_steps"] if s["step_id"]==synth)
    assert step["execution_status"]=="failed" and step["result_reference"]["execution_id"]==eid
    if not midflight:
        assert reopened.get_checkpoint(a)["objective"]==before["objective"]
        retry=panel.app.test_client().post(url,headers=_auth(panel),json=body)
        assert retry.status_code==400 and len(model.calls)==2
        assert "execution_id already failed" in retry.get_json()["error"]


@pytest.mark.parametrize("fault",["missing","bad-json","bad-json-with-duplicate","unreadable"])
def test_existing_unavailable_predecessor_semantics(initialized,monkeypatch,fault):
    _,store,a,b=initialized
    cp,_=seed(store,a,"retry")
    path=store._checkpoint_path(a)
    if fault=="missing": path.unlink()
    elif fault=="bad-json": path.write_text("{bad",encoding="utf-8")
    elif fault=="bad-json-with-duplicate": path.write_text('{"revision":1,"revision":2,',encoding="utf-8")
    else:
        actual=Path.read_text
        attempted=[]
        def unreadable(p,*args,**kwargs):
            if p==path and not attempted:
                attempted.append(True)
                raise OSError("Synthetic unavailable predecessor")
            return actual(p,*args,**kwargs)
        monkeypatch.setattr(Path,"read_text",unreadable)
    result=store.write_checkpoint(a,reason="operator",force=True)
    assert result["revision"]==2 and store.get_checkpoint(a)==result


def test_missing_commitment_record_only_preserved(initialized,tmp_path):
    panel,store,a,b=initialized
    seed(store,a,"retry")
    corrupt(store,a,"missing")
    before=snapshot(tmp_path)
    client=panel.app.test_client()
    for res in (client.get(f"/api/conversations/{a}",headers=_auth(panel)),
                client.post(f"/api/conversations/{a}/resume",headers=_auth(panel))):
        assert res.status_code==200 and res.get_json()["checkpoint"] is None
        assert res.get_json()["checkpoint_unavailable"] is True
    assert snapshot(tmp_path)==before
