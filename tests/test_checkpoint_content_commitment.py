"""Writer checkpoint commitments are admitted before use; record-only recovery remains."""
import hashlib
import json
import pytest
from project_guardian import conversation_continuity as cc
from project_guardian import local_memory_chat as chat
from test_conversation_identity_gate import initialized
from test_conversation_store_containment import snapshot
from test_control_panel_restricted_runtime import _auth
from test_checkpoint_identity_retry_fence import STEPS, ARGS, PLAN, EVALUATION
from test_chat_task_update_checkpoint_admission import forbid_transport

MARKER = "Synthetic altered private checkpoint content"


def seed(store,a,operation):
    if operation in ("ordinary","force"):
        return store.write_checkpoint(a,reason="operator"),None
    saved=store.commit_operator_task_state(a,expected_revision=0,outstanding_steps=STEPS)
    sid=saved["conversation"]["task_steps"][0]["step_id"]
    if operation in ("execute","execute-route"):
        saved=store.bind_operator_step(a,step_id=sid,expected_revision=1,capability="calculator.labor",arguments=ARGS)
    if operation=="reopen":
        saved=store.complete_operator_step(a,step_id=sid,expected_revision=1)
    return saved["checkpoint"],sid


def corrupt(store,a,fault):
    cp=store.get_checkpoint(a)
    if fault=="objective": cp["objective"]=MARKER
    elif fault=="nested": cp["constraints"].append(MARKER)
    elif fault=="missing": cp.pop("content_sha256")
    else: cp["content_sha256"]={"null":None,"wrong-type":42,"bad-shape":"bad","wrong-hash":"0"*64}[fault]
    store._checkpoint_path(a).write_text(json.dumps(cp),encoding="utf-8")


@pytest.mark.parametrize("fault",["objective","nested","missing","null","wrong-type","bad-shape","wrong-hash"])
@pytest.mark.parametrize("operation",["ordinary","force","retry","edit","replan","bind","complete","reopen","execute"])
def test_direct_refusal(initialized,tmp_path,monkeypatch,fault,operation):
    _,store,a,b=initialized
    cp,sid=seed(store,a,operation)
    rev=cp["revision"]
    corrupt(store,a,fault)
    calls=forbid_transport(monkeypatch)
    before=snapshot(tmp_path)
    actions={
        "ordinary":lambda:store.write_checkpoint(a,reason="operator"),
        "force":lambda:store.write_checkpoint(a,reason="operator",force=True),
        "retry":lambda:store.commit_operator_task_state(a,expected_revision=0,outstanding_steps=STEPS),
        "edit":lambda:store.commit_operator_task_state(a,expected_revision=rev,outstanding_steps=["New synthetic"]),
        "replan":lambda:store.apply_validated_replan(a,expected_revision=rev,validated_plan=PLAN,evaluation=EVALUATION),
        "bind":lambda:store.bind_operator_step(a,step_id=sid,expected_revision=rev,capability="calculator.labor",arguments=ARGS),
        "complete":lambda:store.complete_operator_step(a,step_id=sid,expected_revision=rev),
        "reopen":lambda:store.reopen_operator_step(a,step_id=sid,expected_revision=rev),
        "execute":lambda:store.execute_verified_bound_step(a,step_id=sid,expected_revision=rev,authorize_calculator=True,authorize_record_completion=True),
    }
    with pytest.raises(cc.ContinuityError,match="^checkpoint content commitment mismatch$"):
        actions[operation]()
    assert not calls and snapshot(tmp_path)==before
    with pytest.raises(cc.ContinuityError,match="^checkpoint content commitment mismatch$"):
        store.get_checkpoint(a)


@pytest.mark.parametrize("operation",["checkpoint-get","task-get","checkpoint-post","retry","edit","replan","bind","complete","reopen","execute-route","chat"])
def test_actual_routes_refuse_bad_commitment(initialized,tmp_path,monkeypatch,operation):
    panel,store,a,b=initialized
    cp,sid=seed(store,a,operation)
    rev=cp["revision"]
    corrupt(store,a,"objective")
    calls=forbid_transport(monkeypatch)
    before=snapshot(tmp_path)
    path=f"/api/conversations/{a}"
    routes={
        "checkpoint-get":("GET",path+"/checkpoint",None),
        "task-get":("GET",path+"/task-state",None),
        "checkpoint-post":("POST",path+"/checkpoint",{}),
        "retry":("POST",path+"/task-state",{"expected_revision":0,"outstanding_steps":STEPS}),
        "edit":("POST",path+"/task-state",{"expected_revision":rev,"outstanding_steps":["New synthetic"]}),
        "replan":("POST","/api/composition/apply-replan",{"conversation_id":a,"expected_revision":rev,"validated":PLAN,"evaluation":EVALUATION}),
        "bind":("POST",f"{path}/task-steps/{sid}/bind",{"expected_revision":rev,"capability":"calculator.labor","arguments":ARGS}),
        "complete":("POST",f"{path}/task-steps/{sid}/complete",{"expected_revision":rev}),
        "reopen":("POST",f"{path}/task-steps/{sid}/reopen",{"expected_revision":rev}),
        "execute-route":("POST",f"{path}/task-steps/{sid}/execute",{"expected_revision":rev,"authorize_calculator":True,"authorize_record_completion":True}),
        "chat":("POST","/api/chat",{"conversation_id":a,"use_local_model":True,"message":"Synthetic question","task_update":{"objective":"New objective"}}),
    }
    method,url,data=routes[operation]
    res=panel.app.test_client().open(url,method=method,headers=_auth(panel),json=data)
    assert res.status_code in (400,404),res.get_json()
    assert res.get_json()["error"]=="checkpoint content commitment mismatch"
    assert MARKER not in res.get_data(as_text=True)
    assert not calls and snapshot(tmp_path)==before


@pytest.mark.parametrize("fault",["objective","missing"])
def test_record_only_detail_resume(initialized,tmp_path,fault):
    panel,store,a,b=initialized
    seed(store,a,"retry")
    corrupt(store,a,fault)
    before=snapshot(tmp_path)
    path=f"/api/conversations/{a}"
    client=panel.app.test_client()
    for res in (client.get(path,headers=_auth(panel)),client.post(path+"/resume",headers=_auth(panel))):
        assert res.status_code==200,res.get_json()
        assert res.get_json()["checkpoint"] is None
        assert res.get_json()["checkpoint_unavailable"] is True
        assert MARKER not in res.get_data(as_text=True)
    assert snapshot(tmp_path)==before


@pytest.mark.parametrize("operation",["ordinary","operator"])
def test_same_hash_readback_rollback(initialized,tmp_path,monkeypatch,operation):
    _,store,a,b=initialized
    seed(store,a,"ordinary" if operation=="ordinary" else "retry")
    before=snapshot(tmp_path)
    path=store._checkpoint_path(a)
    real=cc._atomic_write_json
    calls=[]
    def damaged(target,payload):
        if target==path and not calls:
            calls.append(True)
            payload={**payload,"objective":MARKER}
        return real(target,payload)
    monkeypatch.setattr(cc,"_atomic_write_json",damaged)
    with pytest.raises(cc.ContinuityError,match="checkpoint readback mismatch"):
        if operation=="ordinary": store.write_checkpoint(a,reason="operator",force=True)
        else: store.commit_operator_task_state(a,expected_revision=1,outstanding_steps=["New step"])
    assert calls and snapshot(tmp_path)==before


def test_metadata_only_change_preserves_writer_digest(initialized,tmp_path):
    _,store,a,b=initialized
    cp,_=seed(store,a,"ordinary")
    cp.update(created_utc="2000-01-01T00:00:00Z",reason="shutdown")
    store._checkpoint_path(a).write_text(json.dumps(cp),encoding="utf-8")
    before=snapshot(tmp_path)
    assert store.get_checkpoint(a)==cp
    assert store.write_checkpoint(a,reason="operator")==cp
    assert snapshot(tmp_path)==before


def test_real_calculator_execution_and_receipt_retry(initialized,monkeypatch):
    panel,store,a,b=initialized
    cp,sid=seed(store,a,"execute")
    real=chat.calculate_local
    calls=[]
    def calculate(*args,**kwargs):
        calls.append(True)
        return real(*args,**kwargs)
    monkeypatch.setattr(chat,"calculate_local",calculate)
    body={"expected_revision":cp["revision"],"authorize_calculator":True,"authorize_record_completion":True}
    path=f"/api/conversations/{a}/task-steps/{sid}/execute"
    client=panel.app.test_client()
    res=client.post(path,headers=_auth(panel),json=body)
    assert res.status_code==200,res.get_json()
    saved=res.get_json()
    assert saved["verified"] and len(calls)==1
    res=client.post(path,headers=_auth(panel),json={**body,"execution_id":saved["receipt"]["execution_id"]})
    assert res.status_code==200,res.get_json()
    assert res.get_json()["verified"] and len(calls)==1
    assert store.get_checkpoint(a)["content_sha256"]==saved["checkpoint"]["content_sha256"]


def _synthesis_failure_seed(store, cid):
    """Real deterministic calculator evidence followed by a strict bound draft."""
    saved=store.commit_operator_task_state(cid,expected_revision=0,
        outstanding_steps=["Calculate workshop amount","Summarize workshop amount"])
    calc,synth=[s["step_id"] for s in saved["conversation"]["task_steps"]]
    bound=store.bind_operator_step(cid,step_id=calc,expected_revision=1,
        capability="calculator.labor",arguments=ARGS)
    done=store.execute_verified_bound_step(cid,step_id=calc,
        expected_revision=bound["checkpoint"]["revision"],
        authorize_calculator=True,authorize_record_completion=True)
    bound=store.bind_operator_step(cid,step_id=synth,
        expected_revision=done["checkpoint"]["revision"],
        capability="compose.synthesize",arguments={"evidence_step_ids":[calc],
            "banner":"WORKING DRAFT","required_phrases":["field notes: reviewed"]})
    return calc,synth,bound["conversation"]


@pytest.mark.parametrize("via_route",[False,True],ids=["direct","authenticated-route"])
@pytest.mark.parametrize("fault",["same-hash","different-valid-hash","healthy"],
                         ids=["same-hash","different-valid-hash","healthy-control"])
def test_failed_synthesis_checkpoint_readback_truthful(initialized,tmp_path,monkeypatch,via_route,fault):
    from pathlib import Path
    from test_synthesis_recovery import ScriptedModel
    from test_control_panel_restricted_runtime import _panel,_memory
    from project_guardian.conversation_continuity import ConversationStore
    from test_conversation_identity_gate import build_contained_startup_config

    panel,store,a,b=initialized
    calc,synth,before=_synthesis_failure_seed(store,a)
    path=store._checkpoint_path(a)
    previous=path.read_bytes()
    other=store._conv_path(b).read_bytes()
    index=store._index_path().read_bytes()
    feedback=store.outcome_store.path.read_bytes()
    model=ScriptedModel('{"draft":"bad"}','{"draft":"still bad"}')
    real=cc.os.replace
    faults=[]
    def replace(source,destination,*args,**kwargs):
        result=real(source,destination,*args,**kwargs)
        if Path(destination)==path and not faults and fault!="healthy":
            faults.append(True)
            damaged=json.loads(path.read_bytes())
            damaged["objective"]=MARKER
            if fault=="different-valid-hash":
                fields={k:v for k,v in damaged.items() if k not in
                    {"created_utc","revision","reason","content_sha256"}}
                damaged["content_sha256"]=hashlib.sha256(cc._canonical(fields).encode()).hexdigest()
            path.write_text(json.dumps(damaged),encoding="utf-8")
        return result
    monkeypatch.setattr(cc.os,"replace",replace)
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL","fixture-synthesis:1")
    monkeypatch.setattr(chat,"LocalOllama",lambda *args,**kwargs:model)
    eid="exec_000000000000c011"
    rev=before["checkpoint_revision"]
    request={"expected_revision":rev,"execution_id":eid,"authorize_compose_synthesize":True,
             "authorize_record_completion":True}
    url=f"/api/conversations/{a}/task-steps/{synth}/execute"
    if via_route:
        response=panel.app.test_client().post(url,headers=_auth(panel),json=request)
        assert response.status_code==400
        payload=response.get_json()
        flags=(payload["failure_recorded"],payload["checkpoint_saved"],payload["index_saved"])
        assert payload["executed"] is True and payload["saved"] is True and not payload["verified"]
        assert MARKER not in response.get_data(as_text=True)
    else:
        with pytest.raises(cc.SynthesisAttemptError) as result:
            store.execute_verified_bound_step(a,step_id=synth,expected_revision=rev,
                execution_id=eid,authorize_compose_synthesize=True,authorize_record_completion=True,
                draft_model=model)
        flags=(result.value.recorded,result.value.checkpoint_saved,result.value.index_saved)
        assert result.value.attempts==2 and MARKER not in str(result.value)
    assert flags==((True,True,True) if fault=="healthy" else (True,False,False))
    assert len(model.calls)==2 and store._conv_path(b).read_bytes()==other
    if fault!="healthy":
        assert faults==[True]
        assert path.read_bytes()==previous
        assert store._index_path().read_bytes()==index
        assert store.outcome_store.path.read_bytes()==feedback
    else:
        assert not faults and path.read_bytes()!=previous
        assert store.outcome_store.path.read_bytes()!=feedback
    reopened=ConversationStore(store.root)
    recorded=reopened.get(a)
    step=next(s for s in recorded["task_steps"] if s["step_id"]==synth)
    assert step["status"]=="pending" and step["execution_status"]=="failed"
    assert step["result_reference"]["execution_id"]==eid
    assert recorded["checkpoint_revision"]==rev
    assert recorded["task_steps"][0]==before["task_steps"][0]
    # Exact checkpoint is verified; current failure comes from authoritative record.
    cp=reopened.get_checkpoint(a)
    assert cp["objective"]==before["objective"]
    resumed=reopened.assemble_model_context(a,"Resume safely",budget_tokens=8192)
    assert next(s for s in resumed["checkpoint"]["task_steps"] if s["step_id"]==synth)["execution_status"]=="failed"
    # Re-open actual HTTP UI: checkpoint is still valid, failure remains recorded.
    fresh=_panel(_memory(tmp_path/"contained"/"memory.json"),
                 config=build_contained_startup_config(tmp_path/"contained"))
    detail=fresh.app.test_client().get(f"/api/conversations/{a}",headers=_auth(fresh))
    assert detail.status_code==200 and not detail.get_json().get("checkpoint_unavailable")
    assert MARKER not in detail.get_data(as_text=True)
    saved=detail.get_json()["conversation"]
    assert next(s for s in saved["task_steps"] if s["step_id"]==synth)["execution_status"]=="failed"
    protected=snapshot(tmp_path)
    # Retry same execution id: no additional model call, data or feedback.
    retry=fresh.app.test_client().post(url,headers=_auth(fresh),json=request)
    assert retry.status_code==400 and len(model.calls)==2
    assert "execution_id already failed" in retry.get_json()["error"]
    assert snapshot(tmp_path)==protected
