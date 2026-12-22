"""Offline plan exchange on authenticated dashboard routes with a scripted planner."""
import json

import pytest

from test_intelligence_coordinator import rig
from project_guardian.local_memory_chat import LocalOllama

PROPOSE = "/api/composition/propose"
RETURN = "/api/composition/receive-reviews"
PRIVATE = "Review private seminar order Cedar-River-36."
RULE = "Exclude private freight 277."


@pytest.fixture(autouse=True)
def scripted_planner(rig, monkeypatch):
    def request(model, method, route, payload=None):
        if route == "/api/tags":
            return {"models": rig.tags}
        if route == "/api/show":
            return {"model_info": {"general.architecture": "fixture"}}
        assert (method, route) == ("POST", "/api/chat")
        rig.calls.append((model.model, payload))
        return {"done": True, "model": model.model,
                "message": {"content": json.dumps(rig.replies.pop(0))}}
    monkeypatch.setattr(LocalOllama, "_request", request)


def prepare(rig):
    cid = rig.panel._conversation_store().create(objective=PRIVATE, constraints=[RULE])["conversation_id"]
    return dict(conversation_id=cid, goal=PRIVATE, constraints=[RULE], completion_condition="",
                expected_revision=0, prepare_offline_review=True)


def send(rig, body):
    rig.replies = [{"objective": PRIVATE, "steps": [
        {"capability": "local.documents.search", "expected_outcome": PRIVATE},
        {"capability": "compose.extract_fields", "expected_outcome": RULE, "depends_on": [0]}]}]
    result = rig.client.post(PROPOSE, json=body, headers=rig.headers)
    assert result.status_code == 200, result.json
    assert result.json["review_status"] == "offline" and result.json["review_calls"] == 0
    assert result.json["planner_calls"] == 1 and result.json["authorization_granted"] is False
    return result.json["offline_review"]


def reply(body, batch):
    answer = {"sequencing": dict(decision="check", step=2, reason="prerequisites"),
              "verification": dict(decision="check", operation="extract values", check="source_match")}
    data = {"conversation_id": body["conversation_id"], "batch_id": batch["batch_id"]}
    for role, proposal in answer.items():
        envelope = json.loads(batch[role].splitlines()[-1])
        envelope["advice"] = proposal
        data[role] = json.dumps(envelope)
    return data


def test_separate_role_questions_and_paired_return_without_grants(rig):
    body = prepare(rig)
    cid = body["conversation_id"]
    before = rig.panel._conversation_store().get(cid)
    pair = send(rig, body)
    assert set(pair) == {"sequencing", "verification", "batch_id"}
    for role in ["sequencing", "verification"]:
        assert all(x not in pair[role] for x in (PRIVATE, RULE, cid, pair["batch_id"],
                                                   rig.headers["X-Elysia-Token"]))
    assert '"requires"' in pair["sequencing"] and '"requires"' not in pair["verification"]
    request = reply(body, pair)
    assert rig.client.post(RETURN, json=request).status_code == 401
    for extra in [dict(verification=request["sequencing"]), dict(sequencing="Private raw reply"),
                  dict(execute=True), dict(batch_id=None)]:
        result = rig.client.post(RETURN, headers=rig.headers, json={**request, **extra})
        assert result.status_code == 400 and "advice" not in result.json
        assert "Private raw" not in result.text
    good = rig.client.post(RETURN, json=request, headers=rig.headers)
    assert good.status_code == 200, good.json
    assert good.json["success"] and not good.json["executed"] and not good.json["authorization_granted"]
    assert "Step 2" in good.json["advice"]["sequencing"]["advice"]
    assert "original sources" in good.json["advice"]["verification"]["advice"]
    assert PRIVATE not in good.text and "request_id" not in good.text
    assert rig.client.post(RETURN, json=request, headers=rig.headers).status_code == 409
    assert not rig.path.exists() and rig.panel._conversation_store().get(cid) == before
    assert len(rig.calls) == 1


@pytest.mark.parametrize("case", ["replaced", "restart", "revised", "new_message"])
def test_current_state_required_for_both_answers(rig, case):
    from test_control_panel_restricted_runtime import _auth
    body = prepare(rig)
    req = reply(body, send(rig, body))
    panel = rig.panel
    store = panel._conversation_store()
    if case == "replaced":
        send(rig, body)
    if case == "restart":
        panel = rig.reopen()
    if case == "revised":
        store.update_task_fields(body["conversation_id"], {"constraints": ["Changed"]})
    if case == "new_message":
        store.append_message(body["conversation_id"], role="user", content="Update")
    result = panel.app.test_client().post(RETURN, headers=_auth(panel), json=req)
    assert result.status_code == 409 and not result.json["success"]
    assert "advice" not in result.json
    assert len(rig.calls) == (2 if case == "replaced" else 1)


@pytest.mark.parametrize("extra", [dict(run_local_reviews=True), dict(preview_review_prompts=True),
                                   dict(prepare_offline_review=1), dict(conversation_id=None)])
def test_no_implicit_offline_round_and_no_mixed_model_disclosure(rig, extra):
    result = rig.client.post(PROPOSE, json={**prepare(rig), **extra}, headers=rig.headers)
    assert result.status_code == 400 and not rig.calls and "offline_review" not in result.json


def test_raw_schema_and_peer_admission_before_generation(rig):
    body = prepare(rig)
    raw = json.dumps(body)
    for data, mime in [
        (raw, "application/other+json"),
        (raw, "application/json; charset=utf-8; charset=utf-8"),
        ('{"prepare_offline_review":false,' + raw[1:], "application/json"),
        (' '*4096 + raw, "application/json"),
        (raw[:-1]+',"extra":true}', "application/json"),
        (raw.replace('"expected_revision": 0','"expected_revision": NaN'), "application/json"),
    ]:
        res = rig.client.post(PROPOSE, headers=rig.headers, data=data, content_type=mime)
        assert res.status_code == 400, res.text
    for extra in ({"Host":"example.invalid"}, {"Origin":"http://example.invalid"},
                  {"Sec-Fetch-Site":"cross-site"}):
        res = rig.client.post(PROPOSE, headers={**rig.headers, **extra}, json=body)
        assert res.status_code == 403
    assert not rig.calls


def test_checkpoint_change_return_and_corrupt_observation_retire(rig):
    body = prepare(rig)
    cid = body["conversation_id"]
    path = "/api/conversations/"+cid+"/checkpoint"
    first = rig.client.post(path, headers=rig.headers)
    assert first.status_code == 200
    body["expected_revision"] = first.json["checkpoint"]["revision"]
    req = reply(body, send(rig, body))
    store = rig.panel._conversation_store()
    cp = store._checkpoint_path(cid)
    original = cp.read_bytes()
    cp.write_bytes(b'{"broken":')
    response = rig.client.post(RETURN, headers=rig.headers, json=req)
    assert response.status_code == 409
    cp.write_bytes(original)
    assert rig.client.post(RETURN, headers=rig.headers, json=req).status_code == 409
    req = reply(body, send(rig, body))
    # Normal task edits change revision evidence even if the task returns to
    # its original values. An identical checkpoint request is idempotent.
    task = "/api/conversations/"+cid+"/task-state"
    edit = rig.client.post(task, headers=rig.headers, json={
        "expected_revision":body["expected_revision"], "outstanding_steps":["Review fixture"]})
    assert edit.status_code == 200, edit.json
    back = rig.client.post(task, headers=rig.headers, json={
        "expected_revision":edit.json["conversation"]["checkpoint_revision"], "outstanding_steps":[]})
    assert back.status_code == 200, back.json
    assert rig.client.post(RETURN, headers=rig.headers, json=req).status_code == 409


def test_no_writes_even_when_index_or_outcome_missing(rig, tmp_path):
    from test_conversation_store_containment import snapshot
    body = prepare(rig)
    store = rig.panel._conversation_store()
    outcome = store.outcome_store.path
    outcome.unlink()
    before = snapshot(tmp_path)
    request = reply(body, send(rig, body))
    assert snapshot(tmp_path) == before
    assert rig.client.post(RETURN, headers=rig.headers, json=request).status_code == 200
    assert snapshot(tmp_path) == before
    request = reply(body, send(rig, body))
    store._index_path().unlink()
    before = snapshot(tmp_path)
    assert rig.client.post(RETURN, headers=rig.headers, json=request).status_code == 409
    assert snapshot(tmp_path) == before


def test_two_concurrent_actual_receives_only_one_success(rig):
    from concurrent.futures import ThreadPoolExecutor
    body = prepare(rig)
    request = reply(body, send(rig, body))
    def submit(_):
        return rig.panel.app.test_client().post(RETURN, headers=rig.headers, json=request).status_code
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sorted(pool.map(submit, range(8))) == [200]+[409]*7
    assert len(rig.calls) == 1


def test_concurrent_prepare_completion_order_cannot_resurrect_old_pair(rig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    body = prepare(rig)
    entered, release = Event(), Event()
    sequence = []
    guard = Lock()
    def request(model, method, route, payload=None):
        if route == "/api/tags": return {"models":rig.tags}
        if route == "/api/show": return {"model_info":{"general.architecture":"fixture"}}
        with guard:
            n = len(sequence); sequence.append(n)
        if n == 0:
            entered.set()
            assert release.wait(10)
        return {"done": True, "model":model.model, "message":{"content":json.dumps({
            "objective":PRIVATE, "steps":[{"capability":"local.documents.search",
                                          "expected_outcome":PRIVATE}]})}}
    monkeypatch.setattr(LocalOllama, "_request", request)
    def ask():
        return rig.panel.app.test_client().post(PROPOSE, headers=rig.headers, json=body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(ask)
        assert entered.wait(10)
        try:
            newer = pool.submit(ask).result(10)
            assert newer.status_code == 200
        finally:
            release.set()
        assert old.result(10).status_code == 409
    batch = newer.json["offline_review"]
    data = {"conversation_id":body["conversation_id"], "batch_id":batch["batch_id"]}
    for role in ("sequencing","verification"):
        data[role] = batch[role].splitlines()[-1]
    assert rig.client.post(RETURN, headers=rig.headers, json=data).status_code == 200


def test_receive_has_no_model_catalog_or_memory_dependency(rig, monkeypatch, tmp_path):
    from test_conversation_store_containment import snapshot
    body = prepare(rig)
    request = reply(body, send(rig, body))
    def forbidden(*a, **kw):
        pytest.fail("receive called unavailable local model, memory or catalog")
    monkeypatch.setattr(LocalOllama, "__init__", forbidden)
    monkeypatch.setattr(LocalOllama, "_request", forbidden)
    monkeypatch.setattr(rig.panel, "_restricted_adapter", forbidden)
    monkeypatch.setattr(rig.panel, "_runtime_memory_core", forbidden)
    before = snapshot(tmp_path)
    res = rig.client.post(RETURN, headers=rig.headers, json=request)
    assert res.status_code == 200
    assert "no-store" in res.headers["Cache-Control"]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("damage", ["missing", "bad_hash", "committed_other_task", "duplicate", "wrong_revision"])
def test_invalid_checkpoint_refused_before_planner_and_without_writes(rig, tmp_path, damage):
    from project_guardian.conversation_continuity import _checkpoint_content_sha256
    from test_conversation_store_containment import snapshot
    body = prepare(rig)
    store = rig.panel._conversation_store()
    cid = body["conversation_id"]
    checkpoint = store.write_checkpoint(cid, reason="operator")
    body["expected_revision"] = checkpoint["revision"]
    path = store._checkpoint_path(cid)
    if damage == "missing":
        path.unlink()
    elif damage == "bad_hash":
        path.write_text(json.dumps({**checkpoint,"content_sha256":"0"*64}))
    elif damage == "committed_other_task":
        checkpoint["objective"] = "Other task"
        checkpoint["content_sha256"] = _checkpoint_content_sha256(checkpoint)
        path.write_text(json.dumps(checkpoint))
    elif damage == "duplicate":
        path.write_text('{"revision":1,'+json.dumps(checkpoint)[1:])
    else:
        body["expected_revision"] += 1
    before = snapshot(tmp_path)
    res = rig.client.post(PROPOSE, headers=rig.headers, json=body)
    assert res.status_code == 409 and "offline_review" not in res.json
    assert not rig.calls and snapshot(tmp_path) == before


def test_missing_store_refused_without_initialization(rig, tmp_path):
    from test_conversation_store_containment import snapshot
    body = {"goal":PRIVATE,"constraints":[RULE],"completion_condition":"","expected_revision":0,
            "conversation_id":"conv_"+"0"*16,"prepare_offline_review":True}
    before = snapshot(tmp_path)
    res = rig.client.post(PROPOSE, headers=rig.headers, json=body)
    assert res.status_code == 409 and not rig.calls
    assert snapshot(tmp_path) == before


def revisioned_review(rig, revision):
    body = prepare(rig)
    store = rig.panel._conversation_store()
    cid = body["conversation_id"]
    if revision:
        assert store.write_checkpoint(cid, reason="operator")["revision"] == revision
        body["expected_revision"] = revision
    return body, store._conv_path(cid)


def ambiguous_record(original, damage):
    prefix = {
        "conflict": b'"objective":"Alternate synthetic task",',
        "equal": ('"objective":'+json.dumps(PRIVATE)+',').encode(),
        "escaped": b'"objec\\u0074ive":"Alternate synthetic task",',
        "nested": b'"synthetic_metadata":{"item":1,"item":2},',
    }[damage]
    return b'{' + prefix + original.lstrip()[1:]


@pytest.mark.parametrize("revision", [0, 1])
@pytest.mark.parametrize("damage", ["conflict", "equal", "escaped", "nested"])
def test_ambiguous_record_prepare_and_receive_are_fail_closed(rig, tmp_path, revision, damage):
    from test_conversation_store_containment import snapshot
    body, path = revisioned_review(rig, revision)
    original = path.read_bytes()
    request = reply(body, send(rig, body))
    path.write_bytes(ambiguous_record(original, damage))
    before = snapshot(tmp_path)
    result = rig.client.post(RETURN, headers=rig.headers, json=request)
    assert snapshot(tmp_path) == before
    assert result.status_code == 409 and "advice" not in result.json
    path.write_bytes(original)
    assert rig.client.post(RETURN, headers=rig.headers, json=request).status_code == 409
    assert len(rig.calls) == 1

    request = reply(body, send(rig, body))
    path.write_bytes(ambiguous_record(original, damage))
    before = snapshot(tmp_path)
    rig.replies = [{"objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                                  "expected_outcome":PRIVATE}]}]
    result = rig.client.post(PROPOSE, headers=rig.headers, json=body)
    assert snapshot(tmp_path) == before
    assert result.status_code == 409 and "offline_review" not in result.json
    assert result.json["planner_calls"] == result.json["review_calls"] == 0
    assert len(rig.calls) == 2
    path.write_bytes(original)
    assert rig.client.post(RETURN, headers=rig.headers, json=request).status_code == 409
    fresh = reply(body, send(rig, body))
    assert rig.client.post(RETURN, headers=rig.headers, json=fresh).status_code == 200


@pytest.mark.parametrize("revision", [0, 1])
@pytest.mark.parametrize("route", ["prepare", "receive"])
def test_conflicting_record_rejected_at_each_entry(rig, tmp_path, revision, route):
    from test_conversation_store_containment import snapshot
    body, path = revisioned_review(rig, revision)
    original = path.read_bytes()
    request = body if route == "prepare" else reply(body, send(rig, body))
    count = len(rig.calls)
    path.write_bytes(ambiguous_record(original, "conflict"))
    before = snapshot(tmp_path)
    rig.replies = [{"objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                                  "expected_outcome":PRIVATE}]}]
    result = rig.client.post(PROPOSE if route == "prepare" else RETURN,
                             json=request, headers=rig.headers)
    assert snapshot(tmp_path) == before
    assert result.status_code == 409 and "advice" not in result.json and "offline_review" not in result.json
    assert len(rig.calls) == count


@pytest.mark.parametrize("revision", [0, 1])
@pytest.mark.parametrize("stage", ["/api/tags", "/api/chat"])
def test_ambiguous_record_reobservation_before_publication(rig, monkeypatch, revision, stage):
    body, path = revisioned_review(rig, revision)
    original = path.read_bytes()
    prior = reply(body, send(rig, body))
    request = LocalOllama._request
    damaged = []
    def corrupt(model, method, route, payload=None):
        result = request(model, method, route, payload)
        if route == stage and not damaged:
            path.write_bytes(ambiguous_record(original, "conflict"))
            damaged.append(True)
        return result
    monkeypatch.setattr(LocalOllama, "_request", corrupt)
    rig.replies = [{"objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                                  "expected_outcome":PRIVATE}]}]
    result = rig.client.post(PROPOSE, headers=rig.headers, json=body)
    assert damaged and result.status_code == 409 and "offline_review" not in result.json
    assert len(rig.calls) == (1 if stage == "/api/tags" else 2)
    path.write_bytes(original)
    assert rig.client.post(RETURN, headers=rig.headers, json=prior).status_code == 409
    fresh = reply(body, send(rig, body))
    assert rig.client.post(RETURN, headers=rig.headers, json=fresh).status_code == 200


@pytest.mark.parametrize("revision", [0, 1])
@pytest.mark.parametrize("field,value", [("checkpoint_revision", True), ("constraints", "not a list"),
                                          ("completion_condition", None), ("synthetic_metadata", float("nan"))])
def test_malformed_record_retires_pair_without_generation(rig, tmp_path, revision, field, value):
    from test_conversation_store_containment import snapshot
    body, path = revisioned_review(rig, revision)
    original = path.read_bytes()
    prior = reply(body, send(rig, body))
    path.write_text(json.dumps({**json.loads(original), field:value}))
    before = snapshot(tmp_path)
    result = rig.client.post(RETURN, headers=rig.headers, json=prior)
    assert result.status_code == 409 and "advice" not in result.json
    result = rig.client.post(PROPOSE, headers=rig.headers, json=body)
    assert result.status_code == 409 and result.json["planner_calls"] == 0
    assert snapshot(tmp_path) == before and len(rig.calls) == 1
    path.write_bytes(original)
    assert rig.client.post(RETURN, headers=rig.headers, json=prior).status_code == 409


def test_concurrent_old_observer_retires_newer_pair_on_corrupt_record(rig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    body, path = revisioned_review(rig, 1)
    original = path.read_bytes()
    entered, release = Event(), Event()
    calls = []
    lock = Lock()
    def request(model, method, route, payload=None):
        if route == "/api/tags":
            return {"models":rig.tags}
        if route == "/api/show":
            return {"model_info":{"general.architecture":"fixture"}}
        with lock:
            n = len(calls)
            calls.append(n)
        if n == 0:
            entered.set()
            assert release.wait(10)
        return {"done":True, "model":model.model, "message":{"content":json.dumps({
            "objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                          "expected_outcome":PRIVATE}]})}}
    monkeypatch.setattr(LocalOllama, "_request", request)
    def ask():
        return rig.panel.app.test_client().post(PROPOSE, headers=rig.headers, json=body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(ask)
        assert entered.wait(10)
        try:
            newer = pool.submit(ask).result(10)
            assert newer.status_code == 200
            path.write_bytes(ambiguous_record(original, "conflict"))
        finally:
            release.set()
        assert old.result(10).status_code == 409
    # The newer registration saw healthy state, but corruption was observed
    # later by the older in-flight request. Restoring bytes cannot revive it.
    path.write_bytes(original)
    pending = reply(body, newer.json["offline_review"])
    assert rig.client.post(RETURN, headers=rig.headers, json=pending).status_code == 409
    assert len(calls) == 2
