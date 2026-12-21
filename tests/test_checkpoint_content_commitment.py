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
