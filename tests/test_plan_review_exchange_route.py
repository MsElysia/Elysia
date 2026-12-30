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


def malformed_pair(store, cid, fault):
    from project_guardian.conversation_continuity import _checkpoint_content_sha256
    record = store.get(cid)
    checkpoint = store.get_checkpoint(cid)
    row = {"step_id":"step_123456789abc","description":"Synthetic inspect","status":"pending",
           "order":0}
    if fault == "null":
        rows = [None]
    elif fault == "number":
        rows = [42]
    elif fault == "id":
        rows = [{**row,"step_id":"bad"}]
    elif fault == "dangling":
        rows = [{**row,"planned_capability":"local.documents.search",
                 "prerequisite_step_ids":["step_999999999999"]}]
    else:
        rows = [row]
        if fault == "order":
            row["order"] = False
        elif fault == "duplicate":
            rows.append({**row,"order":1})
        elif fault == "cycle":
            row.update(planned_capability="local.documents.search",
                       prerequisite_step_ids=["step_000000000000"])
            rows.append({**row,"step_id":"step_000000000000","order":1,
                         "prerequisite_step_ids":[row["step_id"]]})
        elif fault == "completed":
            row.update(status="completed", completed_at_revision=True)
        elif fault == "history":
            row["execution_history"] = [None]
        elif fault == "arguments":
            row["arguments"] = 17
    record["task_steps"] = checkpoint["task_steps"] = rows
    checkpoint["content_sha256"] = _checkpoint_content_sha256(checkpoint)
    store._conv_path(cid).write_text(json.dumps(record))
    store._checkpoint_path(cid).write_text(json.dumps(checkpoint))


@pytest.mark.parametrize("fault", ["null","number","id","dangling","order","duplicate",
                                  "cycle","completed","history","arguments"])
@pytest.mark.parametrize("entry", ["prepare","receive"])
def test_matching_malformed_pair_rejected_and_retired(rig, tmp_path, fault, entry):
    from test_conversation_store_containment import snapshot
    body, path = revisioned_review(rig, 1)
    cid = body["conversation_id"]
    store = rig.panel._conversation_store()
    cp = store._checkpoint_path(cid)
    original = path.read_bytes(), cp.read_bytes()
    old = reply(body, send(rig, body))
    malformed_pair(store, cid, fault)
    before = snapshot(tmp_path)
    rig.replies = [{"objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                                  "expected_outcome":PRIVATE}]}]
    result = rig.client.post(PROPOSE if entry == "prepare" else RETURN,
                             headers=rig.headers, json=body if entry == "prepare" else old)
    assert snapshot(tmp_path) == before
    assert result.status_code == 409 and "advice" not in result.json and "offline_review" not in result.json
    assert len(rig.calls) == 1
    if entry == "prepare":
        assert result.json["planner_calls"] == result.json["review_calls"] == 0
    path.write_bytes(original[0]); cp.write_bytes(original[1])
    assert rig.client.post(RETURN, headers=rig.headers, json=old).status_code == 409
    fresh = reply(body, send(rig, body))
    assert rig.client.post(RETURN, headers=rig.headers, json=fresh).status_code == 200


@pytest.mark.parametrize("fault", ["null","number","id","dangling"])
def test_original_donor_prepare_then_receive_matching_malformed_pair(rig, tmp_path, fault):
    from test_conversation_store_containment import snapshot
    body, path = revisioned_review(rig, 1)
    store = rig.panel._conversation_store()
    malformed_pair(store, body["conversation_id"], fault)
    before = snapshot(tmp_path)
    rig.replies = [{"objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                                  "expected_outcome":PRIVATE}]}]
    prepared = rig.client.post(PROPOSE, headers=rig.headers, json=body)
    # Replay the independent donor failure through both entrances if admitted.
    received = None
    if prepared.status_code == 200:
        pair = prepared.json["offline_review"]
        raw = {role:pair[role].splitlines()[-1] for role in ("sequencing","verification")}
        received = rig.client.post(RETURN, headers=rig.headers, json={
            **raw,"conversation_id":body["conversation_id"],"batch_id":pair["batch_id"]})
    assert snapshot(tmp_path) == before
    assert (prepared.status_code, received.status_code if received else None) == (409,None)
    assert not rig.calls and prepared.json["planner_calls"] == 0


@pytest.mark.parametrize("entry", ["prepare", "receive", "/api/tags", "/api/chat"])
def test_observed_index_disappearance_retires_without_initializing(rig, tmp_path, monkeypatch, entry):
    from test_conversation_store_containment import snapshot
    body, _ = revisioned_review(rig, 1)
    store = rig.panel._conversation_store()
    index = store._index_path()
    original = index.read_bytes()
    old = reply(body, send(rig, body))
    before = []
    if entry in ("prepare","receive"):
        index.unlink()
        before.append(snapshot(tmp_path))
    else:
        request = LocalOllama._request
        def disappear(model, method, route, payload=None):
            result = request(model, method, route, payload)
            if route == entry and not before:
                index.unlink()
                before.append(snapshot(tmp_path))
            return result
        monkeypatch.setattr(LocalOllama, "_request", disappear)
    rig.replies = [{"objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                                  "expected_outcome":PRIVATE}]}]
    result = rig.client.post(RETURN if entry == "receive" else PROPOSE, headers=rig.headers,
                             json=old if entry == "receive" else body)
    assert result.status_code == 409 and before and snapshot(tmp_path) == before[0]
    assert len(rig.calls) == (2 if entry == "/api/chat" else 1)
    index.write_bytes(original)
    assert rig.client.post(RETURN, headers=rig.headers, json=old).status_code == 409
    fresh = reply(body, send(rig, body))
    assert rig.client.post(RETURN, headers=rig.headers, json=fresh).status_code == 200


def test_initial_valid_changed_snapshot_retires_even_on_stale_request_options(rig, tmp_path):
    from test_conversation_store_containment import snapshot
    body, path = revisioned_review(rig, 1)
    old = reply(body, send(rig, body))
    original = path.read_bytes()
    record = json.loads(original)
    record["title"] = "Synthetic changed title"
    path.write_text(json.dumps(record))
    before = snapshot(tmp_path)
    result = rig.client.post(PROPOSE, headers=rig.headers, json={**body,"expected_revision":2})
    assert result.status_code == 409 and len(rig.calls) == 1
    assert snapshot(tmp_path) == before
    path.write_bytes(original)
    assert rig.client.post(RETURN, headers=rig.headers, json=old).status_code == 409


@pytest.mark.parametrize("changed_again", [False, True])
def test_older_observes_changed_valid_state_preserves_only_matching_newer(rig, monkeypatch, changed_again):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    body, path = revisioned_review(rig, 1)
    entered, release = Event(), Event()
    calls, lock = [], Lock()
    def request(model, method, route, payload=None):
        if route == "/api/tags": return {"models":rig.tags}
        if route == "/api/show": return {"model_info":{"general.architecture":"fixture"}}
        with lock:
            n = len(calls); calls.append(n)
        if n == 0:
            entered.set()
            assert release.wait(10)
        return {"done":True,"model":model.model,"message":{"content":json.dumps({
            "objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                          "expected_outcome":PRIVATE}]})}}
    monkeypatch.setattr(LocalOllama, "_request", request)
    def ask(): return rig.panel.app.test_client().post(PROPOSE, headers=rig.headers, json=body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(ask)
        assert entered.wait(10)
        try:
            record = json.loads(path.read_bytes())
            record["title"] = "New valid snapshot"
            path.write_text(json.dumps(record))
            newer = pool.submit(ask).result(10)
            assert newer.status_code == 200
            current = path.read_bytes()
            if changed_again:
                record["title"] = "Third valid snapshot"
                path.write_text(json.dumps(record))
        finally:
            release.set()
        assert old.result(10).status_code == 409
    path.write_bytes(current)
    pair = newer.json["offline_review"]
    request = {role:pair[role].splitlines()[-1] for role in ("sequencing","verification")}
    request.update(conversation_id=body["conversation_id"],batch_id=pair["batch_id"])
    result = rig.client.post(RETURN, headers=rig.headers, json=request)
    assert result.status_code == (409 if changed_again else 200)


@pytest.mark.parametrize("shape", ["manual","planned","receipt","legacy"])
def test_genuine_writer_shapes_review_without_writes(rig, tmp_path, shape):
    from test_conversation_store_containment import snapshot
    body = prepare(rig)
    cid = body["conversation_id"]
    store = rig.panel._conversation_store()
    if shape == "legacy":
        path = store._conv_path(cid)
        record = store.get(cid)
        record.pop("task_steps")
        path.write_text(json.dumps(record))
        cp = store.write_checkpoint(cid,reason="operator")
    elif shape == "planned":
        cp = store.commit_operator_task_state(cid, expected_revision=0, validated_steps=[
            {"capability":"calculator.labor","expected_outcome":"Calculate"},
            {"capability":"calculator.labor","expected_outcome":"Check","depends_on":[0]}])["checkpoint"]
    else:
        saved = store.commit_operator_task_state(cid, expected_revision=0,
                                                outstanding_steps=["Calculate synthetic labor"])
        sid = saved["conversation"]["task_steps"][0]["step_id"]
        if shape == "receipt":
            store.bind_operator_step(cid,step_id=sid,expected_revision=1,capability="calculator.labor",
                arguments={"painters":1,"days":1,"hours_per_day":2,"hourly_rate_usd":"35"})
            cp = store.execute_verified_bound_step(cid,step_id=sid,expected_revision=2,
                authorize_calculator=True,authorize_record_completion=True)["checkpoint"]
        else:
            cp = store.complete_operator_step(cid,step_id=sid,expected_revision=1)["checkpoint"]
    body["expected_revision"] = cp["revision"]
    before = snapshot(tmp_path)
    request = reply(body, send(rig, body))
    assert rig.client.post(RETURN,headers=rig.headers,json=request).status_code == 200
    assert snapshot(tmp_path) == before and len(rig.calls) == 1


@pytest.mark.parametrize("entry", ["prepare","receive"])
def test_disappeared_conversation_directory_no_initialization(rig, tmp_path, entry):
    from test_conversation_store_containment import snapshot
    body = prepare(rig)
    store = rig.panel._conversation_store()
    old = reply(body, send(rig, body))
    root = store.root
    moved = root.with_name("conversations-withdrawn")
    root.rename(moved)
    before = snapshot(tmp_path)
    result = rig.client.post(PROPOSE if entry == "prepare" else RETURN,
                             headers=rig.headers, json=body if entry == "prepare" else old)
    assert result.status_code == 409 and snapshot(tmp_path) == before and not root.exists()
    moved.rename(root)
    assert rig.client.post(RETURN,headers=rig.headers,json=old).status_code == 409


@pytest.mark.parametrize("damage", ["reverse-objective", "reverse-escaped", "invalid-json"])
def test_reverse_raw_duplicate_and_invalid_record_retire(rig, tmp_path, damage):
    from test_conversation_store_containment import snapshot
    body, path = revisioned_review(rig, 1)
    old = reply(body, send(rig, body))
    original = path.read_bytes()
    if damage == "invalid-json":
        raw = b'{"objective":'
    else:
        key = b'"objective"' if damage == "reverse-objective" else b'"objec\\u0074ive"'
        raw = original.rstrip()[:-1] + b',' + key + b':"Other synthetic task"}'
    path.write_bytes(raw)
    before = snapshot(tmp_path)
    result = rig.client.post(PROPOSE,headers=rig.headers,json=body)
    assert result.status_code == 409 and result.json["planner_calls"] == 0
    assert snapshot(tmp_path) == before and len(rig.calls) == 1
    path.write_bytes(original)
    assert rig.client.post(RETURN,headers=rig.headers,json=old).status_code == 409


@pytest.mark.parametrize("stage", ["/api/show","/api/chat"])
def test_semantic_pair_corruption_observed_after_metadata_or_generation(rig,tmp_path,monkeypatch,stage):
    from test_conversation_store_containment import snapshot
    body, path = revisioned_review(rig, 1)
    store = rig.panel._conversation_store()
    cid = body["conversation_id"]
    cp = store._checkpoint_path(cid)
    original = path.read_bytes(),cp.read_bytes()
    old = reply(body,send(rig,body))
    transport = LocalOllama._request
    before = []
    def corrupt(model,method,route,payload=None):
        result = transport(model,method,route,payload)
        if route == stage and not before:
            malformed_pair(store,cid,"null")
            before.append(snapshot(tmp_path))
        return result
    monkeypatch.setattr(LocalOllama,"_request",corrupt)
    rig.replies = [{"objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                                  "expected_outcome":PRIVATE}]}]
    result = rig.client.post(PROPOSE,headers=rig.headers,json=body)
    assert result.status_code == 409 and "offline_review" not in result.json
    assert len(rig.calls) == (2 if stage == "/api/chat" else 1)
    assert before and snapshot(tmp_path) == before[0]
    path.write_bytes(original[0]); cp.write_bytes(original[1])
    assert rig.client.post(RETURN,headers=rig.headers,json=old).status_code == 409


def test_older_observer_retires_newer_pending_reservation_before_restore(rig,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    body,path = revisioned_review(rig,1)
    original = path.read_bytes()
    entered = [Event(),Event()]
    release = [Event(),Event()]
    calls,lock = [],Lock()
    def request(model,method,route,payload=None):
        if route == "/api/tags": return {"models":rig.tags}
        if route == "/api/show": return {"model_info":{"general.architecture":"fixture"}}
        with lock:
            index = len(calls); calls.append(index)
        if index < 2:
            entered[index].set()
            assert release[index].wait(10)
        return {"done":True,"model":model.model,"message":{"content":json.dumps({
            "objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                          "expected_outcome":PRIVATE}]})}}
    monkeypatch.setattr(LocalOllama,"_request",request)
    def ask(): return rig.panel.app.test_client().post(PROPOSE,headers=rig.headers,json=body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(ask)
        assert entered[0].wait(10)
        newer = pool.submit(ask)
        assert entered[1].wait(10)
        try:
            path.write_bytes(ambiguous_record(original,"conflict"))
            release[0].set()
            assert old.result(10).status_code == 409
            path.write_bytes(original)
        finally:
            release[0].set(); release[1].set()
        rejected = newer.result(10)
        assert rejected.status_code == 409 and "offline_review" not in rejected.json
    assert ask().status_code == 200


def test_publication_reobserves_semantic_corruption_after_validation(rig,tmp_path,monkeypatch):
    from project_guardian import capability_composition
    from test_conversation_store_containment import snapshot
    body,path = revisioned_review(rig,1)
    store=rig.panel._conversation_store()
    cid=body["conversation_id"]
    cp=store._checkpoint_path(cid)
    original=path.read_bytes(),cp.read_bytes()
    old=reply(body,send(rig,body))
    original_validate=capability_composition.validate_proposed_plan
    before=[]
    def corrupt(*args,**kwargs):
        valid=original_validate(*args,**kwargs)
        malformed_pair(store,cid,"null")
        before.append(snapshot(tmp_path))
        return valid
    monkeypatch.setattr(capability_composition,"validate_proposed_plan",corrupt)
    rig.replies=[{"objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                                "expected_outcome":PRIVATE}]}]
    response=rig.client.post(PROPOSE,headers=rig.headers,json=body)
    assert response.status_code==409 and "offline_review" not in response.json
    assert len(rig.calls)==2 and before and snapshot(tmp_path)==before[0]
    path.write_bytes(original[0]);cp.write_bytes(original[1])
    assert rig.client.post(RETURN,headers=rig.headers,json=old).status_code==409


def completed_review(rig, shape):
    """Build an actual manual/verified completion, optionally advance or reopen."""
    body = prepare(rig)
    store = rig.panel._conversation_store()
    cid = body["conversation_id"]
    saved = store.commit_operator_task_state(cid, expected_revision=0,
                                             outstanding_steps=["Review fictional document"])
    sid = saved["conversation"]["task_steps"][0]["step_id"]
    if shape.startswith("verified"):
        store.bind_operator_step(cid, step_id=sid, expected_revision=1,
                                 capability="calculator.labor",
                                 arguments={"painters":1,"days":1,"hours_per_day":2,
                                            "hourly_rate_usd":"35"})
        cp = store.execute_verified_bound_step(cid, step_id=sid, expected_revision=2,
                                               authorize_calculator=True,
                                               authorize_record_completion=True)["checkpoint"]
    else:
        cp = store.complete_operator_step(cid, step_id=sid, expected_revision=1)["checkpoint"]
    if shape.endswith("reopened"):
        cp = store.reopen_operator_step(cid, step_id=sid, expected_revision=cp["revision"])["checkpoint"]
    elif shape.endswith("advanced"):
        cp = store.write_checkpoint(cid, reason="operator")
    body["expected_revision"] = cp["revision"]
    return body, store._conv_path(cid), store._checkpoint_path(cid)


@pytest.mark.parametrize("shape,fault", [
    ("manual", "future"), ("manual", "claimed_verified"),
    ("verified", "future"), ("verified", "unverified"), ("verified", "failed"),
    ("verified", "unbound"), ("verified", "no_receipt"),
])
@pytest.mark.parametrize("entry", ["prepare", "receive"])
def test_matching_completion_contradictions_retired(rig, tmp_path, shape, fault, entry):
    from test_conversation_store_containment import snapshot
    from project_guardian.conversation_continuity import _checkpoint_content_sha256
    body, path, cp_path = completed_review(rig, shape)
    original = path.read_bytes(), cp_path.read_bytes()
    old = reply(body, send(rig, body))
    record, checkpoint = map(json.loads, original)
    assert record["task_steps"] == checkpoint["task_steps"]
    for row in (record["task_steps"][0], checkpoint["task_steps"][0]):
        if fault == "future":
            row["completed_at_revision"] = checkpoint["revision"] + 1
        elif fault == "claimed_verified":
            row["completion_source"] = "operator_verified_execution"
        elif fault == "unverified":
            row["verification_status"] = "none"
        elif fault == "failed":
            row["execution_status"] = "failed"
        elif fault == "unbound":
            row["capability"] = None
        elif fault == "no_receipt":
            row["execution_receipt_id"] = None
    checkpoint["content_sha256"] = _checkpoint_content_sha256(checkpoint)
    path.write_text(json.dumps(record))
    cp_path.write_text(json.dumps(checkpoint))
    before = snapshot(tmp_path)
    if entry == "prepare":
        rig.replies = [{"objective":PRIVATE,"steps":[{"capability":"local.documents.search",
                                                       "expected_outcome":PRIVATE}]}]
        res = rig.client.post(PROPOSE, headers=rig.headers, json=body)
        # On the rejected parent, prove that fresh corrupt-state advice can
        # actually be redeemed, not merely that a prepare response exists.
        received = None
        if res.status_code == 200:
            pair = res.json["offline_review"]
            request = {role:pair[role].splitlines()[-1] for role in ("sequencing","verification")}
            request.update(conversation_id=body["conversation_id"],batch_id=pair["batch_id"])
            received = rig.client.post(RETURN, headers=rig.headers, json=request).status_code
        assert (res.status_code, received) == (409, None)
        assert "offline_review" not in res.json
    else:
        res = rig.client.post(RETURN, headers=rig.headers, json=old)
        assert res.status_code == 409 and "advice" not in res.json
    assert snapshot(tmp_path) == before and len(rig.calls) == 1
    path.write_bytes(original[0])
    cp_path.write_bytes(original[1])
    assert rig.client.post(RETURN, headers=rig.headers, json=old).status_code == 409
    before = snapshot(tmp_path)
    fresh = reply(body, send(rig, body))
    assert rig.client.post(RETURN, headers=rig.headers, json=fresh).status_code == 200
    assert snapshot(tmp_path) == before and len(rig.calls) == 2


@pytest.mark.parametrize("shape", ["manual", "verified", "manual_advanced", "verified_advanced",
                                   "manual_reopened", "verified_reopened"])
def test_real_completion_history_admitted(rig, tmp_path, shape):
    from test_conversation_store_containment import snapshot
    body, path, cp_path = completed_review(rig, shape)
    record, cp = json.loads(path.read_bytes()), json.loads(cp_path.read_bytes())
    row = record["task_steps"][0]
    assert record["task_steps"] == cp["task_steps"]
    if shape.endswith("reopened"):
        assert row["status"] == "pending" and row["completion_source"] is None
        if shape.startswith("verified"):
            assert row["execution_receipt_id"] and row["verification_status"] == "verified"
    elif shape.endswith("advanced"):
        assert row["completed_at_revision"] < cp["revision"]
    else:
        assert row["completed_at_revision"] == cp["revision"]
    before = snapshot(tmp_path)
    assert rig.client.post(RETURN, headers=rig.headers, json=reply(body, send(rig, body))).status_code == 200
    assert snapshot(tmp_path) == before and len(rig.calls) == 1


# Reconciliation-specific tests exercise the actual LocalOllama HTTP adapter,
# instead of replacing its request method (the older fixtures above do that).
_REAL_REQUEST = LocalOllama._request


@pytest.fixture
def actual_wire(rig, monkeypatch):
    from unittest.mock import MagicMock
    from project_guardian import local_memory_chat as chat
    monkeypatch.setattr(LocalOllama, "_request", _REAL_REQUEST)
    rig.wire = []
    rig.after_response = None

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11434)
            self.sock = self
        def connect(self): pass
        def settimeout(self, seconds): pass
        def close(self): pass
        def request(self, method, path, body=None, headers=None):
            self.path = path
            rig.wire.append(path)
            payload = json.loads(body) if body else {}
            if path == "/api/tags":
                value = {"models": rig.tags}
            elif path == "/api/show":
                value = {"model_info": {"general.architecture": "fixture"}}
            else:
                assert path == "/api/chat"
                rig.calls.append((payload["model"], payload))
                value = {"model": payload["model"], "done": True, "done_reason": "stop",
                         "message": {"content": json.dumps(rig.replies.pop(0))}}
            self.response = MagicMock()
            self.response.status = 200
            self.response.read.return_value = json.dumps(value).encode()
        def getresponse(self):
            if rig.after_response is not None:
                rig.after_response(self.path)
            return self.response

    monkeypatch.setattr(chat.http.client, "HTTPConnection", Connection)
    return rig


CALCULATOR_FAULTS = [
    ("arguments", None), ("expected_result_type", None),
    ("verification_rule", None), ("last_failure_category", "verification_failed"),
    ("expected_result_type", "wrong"), ("verification_rule", "wrong"),
    ("arguments", {"hourly_rate_usd": "35", "painters": True, "days": 1, "hours_per_day": 2}),
    ("arguments", {"hourly_rate_usd": " 35 ", "painters": 1, "days": 1, "hours_per_day": 2}),
    ("arguments", {"hourly_rate_usd": "35", "painters": 1, "days": 1, "hours_per_day": 2, "extra": 0}),
    ("last_failure_category", ""), ("execution_receipt_id", "   "),
]


def mutate_calculator(path, cp_path, field, value):
    from project_guardian.conversation_continuity import _checkpoint_content_sha256, _normalize_task_steps, _canonical
    record, checkpoint = json.loads(path.read_bytes()), json.loads(cp_path.read_bytes())
    assert record["task_steps"] == checkpoint["task_steps"]
    assert record["task_steps"][0]["completion_source"] == "operator_verified_execution"
    for row in (record["task_steps"][0], checkpoint["task_steps"][0]):
        row[field] = value
    checkpoint["content_sha256"] = _checkpoint_content_sha256(checkpoint)
    assert _canonical(_normalize_task_steps(record["task_steps"])) == _canonical(
        _normalize_task_steps(checkpoint["task_steps"]))
    path.write_text(json.dumps(record), encoding="utf-8")
    cp_path.write_text(json.dumps(checkpoint), encoding="utf-8")


@pytest.mark.parametrize("field,value", CALCULATOR_FAULTS)
@pytest.mark.parametrize("entry", ["prepare", "receive"])
def test_reconciliation_calculator_faults(actual_wire, tmp_path, field, value, entry):
    from test_conversation_store_containment import snapshot
    rig = actual_wire
    body, path, cp_path = completed_review(rig, "verified")
    original = path.read_bytes(), cp_path.read_bytes()
    old = reply(body, send(rig, body))
    mutate_calculator(path, cp_path, field, value)
    before = snapshot(tmp_path)
    wire_before = list(rig.wire)
    rig.replies = [{"objective": PRIVATE, "steps": [{"capability": "local.documents.search",
                                                     "expected_outcome": PRIVATE}]}]
    res = rig.client.post(PROPOSE if entry == "prepare" else RETURN,
                          headers=rig.headers, json=body if entry == "prepare" else old)
    received = None
    if entry == "prepare" and res.status_code == 200:
        pair = res.json["offline_review"]
        raw = {role: pair[role].splitlines()[-1] for role in ("sequencing", "verification")}
        received = rig.client.post(RETURN, headers=rig.headers, json={
            **raw, "conversation_id": body["conversation_id"], "batch_id": pair["batch_id"]}).status_code
    print(f"{entry} {field}: HTTP {res.status_code}, redeemed={received}, new_wire={rig.wire[len(wire_before):]}")
    assert snapshot(tmp_path) == before
    assert (res.status_code, received) == (409, None)
    assert "offline_review" not in res.json and "advice" not in res.json
    assert rig.wire == wire_before
    if entry == "prepare":
        assert res.json["planner_calls"] == res.json["review_calls"] == 0
        assert res.json["authorization_granted"] is False
    path.write_bytes(original[0]); cp_path.write_bytes(original[1])
    assert rig.client.post(RETURN, headers=rig.headers, json=old).status_code == 409
    assert rig.client.post(RETURN, headers=rig.headers, json=reply(body, send(rig, body))).status_code == 200


@pytest.mark.parametrize("field,value", CALCULATOR_FAULTS[:4])
@pytest.mark.parametrize("stage", ["/api/tags", "/api/show", "/api/chat", "publication"])
def test_reconciliation_calculator_reobservation(actual_wire, tmp_path, monkeypatch, field, value, stage):
    from project_guardian import capability_composition as composition
    from test_conversation_store_containment import snapshot
    rig = actual_wire
    body, path, cp_path = completed_review(rig, "verified")
    original = path.read_bytes(), cp_path.read_bytes()
    old = reply(body, send(rig, body))
    changed = []
    def damage():
        if not changed:
            mutate_calculator(path, cp_path, field, value)
            changed.append(snapshot(tmp_path))
    if stage == "publication":
        real = composition.validate_proposed_plan
        def validate(*args, **kwargs):
            result = real(*args, **kwargs)
            damage()
            return result
        monkeypatch.setattr(composition, "validate_proposed_plan", validate)
    else:
        rig.after_response = lambda route: damage() if route == stage else None
    rig.replies = [{"objective": PRIVATE, "steps": [{"capability": "local.documents.search",
                                                     "expected_outcome": PRIVATE}]}]
    before = len(rig.wire)
    res = rig.client.post(PROPOSE, headers=rig.headers, json=body)
    assert res.status_code == 409, res.json
    assert res.json["planner_calls"] == int(stage in ("/api/chat", "publication"))
    assert res.json["review_calls"] == 0 and res.json["authorization_granted"] is False
    assert "offline_review" not in res.json and changed == [snapshot(tmp_path)]
    assert rig.wire[before:] == (["/api/tags"] if stage == "/api/tags" else
        ["/api/tags", "/api/show"] if stage == "/api/show" else ["/api/tags", "/api/show", "/api/chat"])
    path.write_bytes(original[0]); cp_path.write_bytes(original[1])
    assert rig.client.post(RETURN, headers=rig.headers, json=old).status_code == 409


def test_reconciliation_expiry_observed_before_model_send(actual_wire, monkeypatch):
    from project_guardian import local_plan_review as reviews
    rig = actual_wire
    now = [30]
    monkeypatch.setattr(reviews, "monotonic", lambda: now[0])
    body = prepare(rig)
    rig.after_response = lambda route: now.__setitem__(0, 930) if route == "/api/tags" else None
    rig.replies = [{"objective": PRIVATE, "steps": [{"capability": "local.documents.search",
                                                     "expected_outcome": PRIVATE}]}]
    res = rig.client.post(PROPOSE, headers=rig.headers, json=body)
    assert res.status_code == 409 and res.json["planner_calls"] == 0
    assert rig.wire == ["/api/tags"] and not rig.calls
    rig.after_response = None
    assert rig.client.post(RETURN, headers=rig.headers, json=reply(body, send(rig, body))).status_code == 200


@pytest.mark.parametrize("kind", ["missing", "corrupt", "invalid_utf8", "backup_only"])
def test_reconciliation_never_recovers_outcome_history(actual_wire, tmp_path, kind):
    from test_conversation_store_containment import snapshot
    rig = actual_wire
    body, _, _ = completed_review(rig, "verified")
    store = rig.panel._conversation_store()
    outcome = store.outcome_store.path
    backup = outcome.with_suffix(".json.bak")
    if kind == "missing":
        outcome.unlink()
        if backup.exists():
            backup.unlink()
    elif kind == "corrupt":
        outcome.write_text("{synthetic bad outcome", encoding="utf-8")
    elif kind == "invalid_utf8":
        outcome.write_bytes(b"\xff\xfe")
    else:
        assert backup.exists()
        outcome.unlink()
    sibling = store.create(objective="Separate fixture")
    # Creating a sibling through an ordinary constructor is not part of the
    # advisory call; capture after all setup and verify its bytes too.
    before = snapshot(tmp_path)
    request = reply(body, send(rig, body))
    assert rig.client.post(RETURN, headers=rig.headers, json=request).status_code == 200
    assert snapshot(tmp_path) == before
    assert store.get(sibling["conversation_id"])["objective"] == "Separate fixture"
    assert rig.wire == ["/api/tags", "/api/show", "/api/chat"]


def test_reconciliation_real_document_verified_and_manual_reopened(actual_wire, tmp_path):
    from test_conversation_store_containment import snapshot
    rig = actual_wire
    body = prepare(rig)
    cid = body["conversation_id"]
    store = rig.panel._conversation_store()
    state = store.commit_operator_task_state(cid, expected_revision=0, outstanding_steps=["Find quote"])
    sid = state["conversation"]["task_steps"][0]["step_id"]
    store.bind_operator_step(cid, step_id=sid, expected_revision=1,
                             capability="local.documents.search", arguments={"query": "fictional price"})
    docs = tmp_path / "docs"; docs.mkdir()
    (docs / "quote.txt").write_text("fictional price: 35 dollars", encoding="utf-8")
    result = store.execute_verified_bound_step(cid, step_id=sid, expected_revision=2,
        authorize_documents_search=True, authorize_record_completion=True, documents_folder=str(docs))
    assert result["verified"]
    body["expected_revision"] = result["checkpoint"]["revision"]
    before = snapshot(tmp_path)
    assert rig.client.post(RETURN, headers=rig.headers, json=reply(body, send(rig, body))).status_code == 200
    assert snapshot(tmp_path) == before
    cp = store.reopen_operator_step(cid, step_id=sid, expected_revision=body["expected_revision"])["checkpoint"]
    body["expected_revision"] = cp["revision"]
    before = snapshot(tmp_path)
    assert rig.client.post(RETURN, headers=rig.headers, json=reply(body, send(rig, body))).status_code == 200
    assert snapshot(tmp_path) == before


def _saved_request(rig):
    body = prepare(rig)
    rig.panel._conversation_store().commit_operator_task_state(
        body["conversation_id"], expected_revision=0, validated_steps=[
            {"capability": "local.documents.search", "expected_outcome": PRIVATE},
            {"capability": "compose.extract_fields", "expected_outcome": RULE, "depends_on": [0]},
        ])
    return {**body, "expected_revision": 1, "review_saved_plan": True}


def test_saved_review_round_trip_after_restart_without_planner(actual_wire, monkeypatch, tmp_path):
    from test_conversation_store_containment import snapshot
    from test_control_panel_restricted_runtime import _auth

    rig = actual_wire
    body = _saved_request(rig)
    monkeypatch.delenv("ELYSIA_LOCAL_MODEL", raising=False)
    panel = rig.reopen()
    client, headers = panel.app.test_client(), _auth(panel)
    before = snapshot(tmp_path)
    result = client.post(PROPOSE, json=body, headers=headers)
    assert result.status_code == 200, result.json
    data = result.json
    assert data["planner_calls"] == data["review_calls"] == 0
    assert data["review_status"] == "offline" and data["review_saved_plan"] is True
    assert data["authorization_granted"] is data["executed"] is False
    assert "validated" not in data and "proposed" not in data
    pair = data["offline_review"]
    for secret in (PRIVATE, RULE, body["conversation_id"], "local.documents.search", "step_"):
        assert secret not in result.text
    assert '"requires": [1]' in pair["sequencing"] and "requires" not in pair["verification"]
    both = reply(body, pair)
    accepted = client.post(RETURN, json=both, headers=headers)
    assert accepted.status_code == 200 and "Step 2" in accepted.json["advice"]["sequencing"]["advice"]
    assert accepted.json["executed"] is accepted.json["authorization_granted"] is False
    assert client.post(RETURN, json=both, headers=headers).status_code == 409
    assert rig.wire == [] and snapshot(tmp_path) == before


def test_saved_review_rejects_missing_manual_mixed_and_stale_without_fallback(actual_wire):
    rig = actual_wire
    def post(data):
        return rig.client.post(PROPOSE, headers=rig.headers, json=data)

    missing = dict(prepare(rig), review_saved_plan=True)
    assert post(missing).status_code == 422
    store = rig.panel._conversation_store()
    store.commit_operator_task_state(missing["conversation_id"], expected_revision=0,
                                     outstanding_steps=["Find and compare"])
    assert post(dict(missing, expected_revision=1)).status_code == 422
    body = _saved_request(rig)
    for extra in ({"review_saved_plan": 1}, {"review_saved_plan": False},
                  {"run_local_reviews": True}, {"steps": []}, {"checker_model": "fake"}):
        assert post({**body, **extra}).status_code == 400
    assert post({k: v for k, v in body.items() if k != "prepare_offline_review"}).status_code == 400
    assert post(dict(body, expected_revision=0)).status_code == 409
    assert rig.client.post(PROPOSE, json=body).status_code == 401
    assert rig.client.post(PROPOSE, headers={**rig.headers, "Origin": "http://example.invalid"},
                           json=body).status_code == 403
    pair = post(body).json["offline_review"]
    store.update_task_fields(body["conversation_id"], {"constraints": ["New rule"]})
    assert rig.client.post(RETURN, headers=rig.headers, json=reply(body, pair)).status_code == 409
    assert rig.wire == []


def test_manual_prompts_have_one_external_reply_contract(rig):
    pair = send(rig, prepare(rig))
    for role in ("sequencing", "verification"):
        question = pair[role]
        assert "inside the Elysia" not in question and "three named fields" not in question
        assert "one JSON object" in question and "request_id" in question and "advice" in question
        assert "no Markdown" in question
        assert len(question.encode()) <= 4096
        assert set(json.loads(question.splitlines()[-1])) == {"request_id", "advice"}


def test_saved_projection_keeps_bound_edges_and_refuses_partial_shapes():
    from project_guardian.prompts.plan_review import _saved_plan_shape

    first = dict(step_id="step_aaaaaaaaaaaa", status="pending", planned_capability="local.documents.search")
    second = dict(step_id="step_bbbbbbbbbbbb", status="pending", planned_capability="compose.extract_fields",
                  capability="compose.extract_fields", arguments={"source_step_ids": [first["step_id"]]})
    assert _saved_plan_shape({"task_steps": [first, second]}) == [
        {"step": 1, "operation": "find evidence", "requires": []},
        {"step": 2, "operation": "extract values", "requires": [1]}]
    for steps in ([second, first], [second], [dict(first, status="completed"), second],
                  [dict(first, planned_capability="unsupported"), second]):
        assert _saved_plan_shape({"task_steps": steps}) is None


_SHARE = {"use_facts": False, "notes": ["Gather quotes first.", "Check tax separately.", "Unused park note."]}
_FOCUS = {"step": 2, "operation": "extract values", "sequencing_notes": [1], "verification_notes": [2]}
_DECISION = {"next": "sequencing", "reason": "dependency"}


def _post_review(rig, route, body):
    return rig.panel.app.test_client().post(route, json=body, headers=rig.headers)


def _coordinated(rig, body):
    rig.replies.append(_FOCUS)
    response = _post_review(rig, PROPOSE, dict(body, coordinate_review=_SHARE))
    assert response.status_code == 200, response.json
    info = response.json["coordination"]
    assert info["status"] == "selected" and info["selection_calls"] == 1 and info["fact_count"] == 0
    assert response.json["planner_calls"] == int("review_saved_plan" not in body)
    pair = response.json["offline_review"]
    return pair, dict(reply(body, pair), evaluate_with_local_ai=True)


@pytest.mark.parametrize("saved", [False, True])
def test_coordinated_role_files_and_evaluation(actual_wire, tmp_path, saved):
    from test_conversation_store_containment import snapshot

    rig = actual_wire
    body = _saved_request(rig) if saved else prepare(rig)
    if not saved:
        rig.replies.append({"objective": PRIVATE, "steps": [
            {"capability": "local.documents.search", "expected_outcome": PRIVATE},
            {"capability": "compose.extract_fields", "expected_outcome": RULE, "depends_on": [0]},
            {"capability": "compose.synthesize", "expected_outcome": "Other task"}]})
    before = snapshot(tmp_path)
    pair, request = _coordinated(rig, body)
    a, b = pair["sequencing"], pair["verification"]
    first, second, unused = _SHARE["notes"]
    assert first in a and second not in a and second in b and first not in b
    assert "find evidence" in a and "find evidence" not in b and "extract values" in a and "extract values" in b
    assert all(secret not in a + b for secret in (unused, PRIVATE, RULE, "summarize", body["conversation_id"],
                                                   pair["batch_id"], rig.headers["X-Elysia-Token"]))
    assert all(note in str(rig.calls[-1][1]["messages"]) for note in _SHARE["notes"])
    decision = _DECISION if saved else {"next": "verification", "reason": "evidence"}
    rig.replies.append(decision)
    result = _post_review(rig, RETURN, request)
    assert result.status_code == 200 and result.json["authorization_granted"] is result.json["executed"] is False
    info = result.json["coordination"]
    assert info["status"] == "evaluated" and info["next"] == decision["next"]
    assert info["evaluation_calls"] == 1 and info["recommendation"]
    messages = str(rig.calls[-1][1]["messages"])
    assert "prerequisites" in messages and "source_match" in messages and pair["batch_id"] not in messages
    assert _post_review(rig, RETURN, request).status_code == 409
    assert len(rig.calls) == (2 if saved else 3) and snapshot(tmp_path) == before


def test_coordinated_flags_targets_and_correctable_paste(actual_wire):
    rig = actual_wire
    body = _saved_request(rig)
    for bad in (True, None, {"use_facts": 1, "notes": []}, dict(_SHARE, provider="unknown"),
                dict(_SHARE, notes=["ok", 2])):
        assert _post_review(rig, PROPOSE, dict(body, coordinate_review=bad)).status_code == 400
    assert not rig.wire
    manual = _post_review(rig, PROPOSE, body).json["offline_review"]
    assert _post_review(rig, RETURN, dict(reply(body, manual), evaluate_with_local_ai=True)).status_code in (400, 409)
    assert not rig.wire
    pair, request = _coordinated(rig, body)
    wire = list(rig.wire)
    assert _post_review(rig, RETURN, reply(body, pair)).status_code in (400, 409)
    for flag in (False, 1, "true", None):
        assert _post_review(rig, RETURN, dict(request, evaluate_with_local_ai=flag)).status_code == 400
    for role, advice in (("sequencing", dict(decision="check", step=1, reason="missing_input")),
                         ("verification", dict(decision="check", operation="find evidence", check="source_match"))):
        altered = json.dumps(dict(json.loads(request[role]), advice=advice))
        assert _post_review(rig, RETURN, {**request, role: altered}).status_code == 400
    assert rig.wire == wire
    rig.replies.append(_DECISION)
    assert _post_review(rig, RETURN, request).status_code == 200
    assert len(rig.calls) == 2


@pytest.mark.parametrize("change", [
    {"step": True}, {"step": 3}, {"operation": "draft"}, {"sequencing_notes": [1, 1]},
    {"verification_notes": [4]}, {"verification_notes": [False]}, {"extra": PRIVATE},
])
def test_coordinated_invalid_focus_withholds_both_files(actual_wire, change):
    rig = actual_wire
    rig.replies = [{**_FOCUS, **change}]
    result = _post_review(rig, PROPOSE, dict(_saved_request(rig), coordinate_review=_SHARE))
    assert result.status_code == 503 and "offline_review" not in result.json
    assert len(rig.calls) == 1 and PRIVATE not in result.text


@pytest.mark.parametrize("case", ["extra", "deferral", "unavailable"])
def test_coordinated_no_bad_verdict_or_replay(actual_wire, case):
    rig = actual_wire
    pair, request = _coordinated(rig, _saved_request(rig))
    if case == "deferral":
        request["sequencing"] = pair["sequencing"].splitlines()[-1]
    if case == "unavailable":
        rig.tags = []
    rig.replies.append(dict(_DECISION, extra=PRIVATE) if case == "extra" else _DECISION)
    response = _post_review(rig, RETURN, request)
    assert response.status_code == 200 and PRIVATE not in response.text
    assert response.json["authorization_granted"] is response.json["executed"] is False
    assert set(response.json["advice"]) == {"sequencing", "verification"}
    info = response.json["coordination"]
    assert info["status"] == "unavailable" and info["next"] == "manual" and info["recommendation"]
    assert info["evaluation_calls"] == len(rig.calls) - 1 == int(case != "unavailable")
    assert _post_review(rig, RETURN, request).status_code == 409


@pytest.mark.parametrize("selecting", [True, False])
@pytest.mark.parametrize("phase", ["/api/tags", "/api/show", "/api/chat"])
def test_coordinated_expiry_prevents_publication(actual_wire, monkeypatch, selecting, phase):
    from project_guardian import local_plan_review as reviews

    rig, clock = actual_wire, [0]
    monkeypatch.setattr(reviews, "monotonic", lambda: clock[0])
    body = _saved_request(rig)
    target, request = ((PROPOSE, dict(body, coordinate_review=_SHARE)) if selecting
                       else (RETURN, _coordinated(rig, body)[1]))
    rig.replies.append(_FOCUS if selecting else _DECISION)
    rig.after_response = lambda route: clock.__setitem__(0, 900) if route == phase else None
    result = _post_review(rig, target, request)
    assert result.status_code == 409 and not {"offline_review", "advice"} & result.json.keys()
    assert len(rig.calls) == int(not selecting) + int(phase == "/api/chat")


@pytest.mark.parametrize("selecting", [True, False])
def test_coordinated_replacement_during_inference_preserves_new_pair(actual_wire, selecting):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    rig, started, resume = actual_wire, Event(), Event()
    body = _saved_request(rig)
    target, request = ((PROPOSE, dict(body, coordinate_review=_SHARE)) if selecting
                       else (RETURN, _coordinated(rig, body)[1]))
    rig.replies.append(_FOCUS if selecting else _DECISION)

    def pause(route):
        if route == "/api/chat":
            started.set()
            assert resume.wait(15)

    rig.after_response = pause
    with ThreadPoolExecutor(max_workers=3) as pool:
        original = pool.submit(_post_review, rig, target, request)
        try:
            assert started.wait(5)
            if not selecting:
                assert pool.submit(_post_review, rig, RETURN, request).result(5).status_code == 409
            fresh = pool.submit(_post_review, rig, PROPOSE, body).result(5)
            assert fresh.status_code == 200
        finally:
            resume.set()
        result = original.result(5)
        assert result.status_code == 409 and not {"offline_review", "advice"} & result.json.keys()
    assert _post_review(rig, RETURN, reply(body, fresh.json["offline_review"])).status_code == 200
    assert len(rig.calls) == (1 if selecting else 2)


_PRIVATE_FACT = "Cedar-River-36 seminar order must omit the cobalt surcharge."


def _with_facts(rig):
    body = _saved_request(rig)
    rig.replies.append(_FOCUS)
    response = _post_review(rig, PROPOSE, dict(body, coordinate_review=dict(_SHARE, use_facts=True)))
    assert response.status_code == 200, response.json
    assert response.json["coordination"]["fact_count"] == 1
    assert "cobalt" not in response.text
    return dict(reply(body, response.json["offline_review"]), evaluate_with_local_ai=True,
                use_review_facts=True)


def test_coordinated_matching_facts_local_only_and_current(actual_wire, tmp_path):
    from test_conversation_store_containment import snapshot

    rig = actual_wire
    source = rig.save("Cedar-River-36 seminar order included a retired magenta fee.")
    rig.save(_PRIVATE_FACT, source)
    rig.save("Herons winter near a lagoon.")
    request = _with_facts(rig)
    before = snapshot(tmp_path)
    rig.replies.append({"next": "verification", "reason": "evidence"})
    response = _post_review(rig, RETURN, request)
    assert response.status_code == 200 and "cobalt" not in response.text
    assert response.json["coordination"]["next"] == "verification"
    assert len(rig.calls) == 2
    for _, payload in rig.calls:
        data = json.loads(payload["messages"][1]["content"])
        assert data["facts"] == [{"revision": 2, "statement": _PRIVATE_FACT}]
        assert all(x not in str(payload) for x in ("magenta", "Herons", source, request["batch_id"]))
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("phase", ["before", "/api/tags", "/api/show", "/api/chat"])
def test_coordinated_correction_stops_evaluation_or_publication(actual_wire, phase):
    rig = actual_wire
    source = rig.save(_PRIVATE_FACT)
    request = _with_facts(rig)
    rig.replies.append(_DECISION)

    def correct(stage):
        if stage == phase:
            rig.after_response = None
            rig.save("Cedar-River-36 seminar order now includes freight.", source)

    rig.after_response = correct
    correct("before")
    result = _post_review(rig, RETURN, request)
    assert result.status_code == 409 and "advice" not in result.json
    assert "coordination" not in result.json and "cobalt" not in result.text
    assert len(rig.calls) == (2 if phase == "/api/chat" else 1)
    assert _post_review(rig, RETURN, request).status_code == 409


def test_coordinated_new_fact_during_selection_invalidates_files(actual_wire):
    rig = actual_wire
    rig.save(_PRIVATE_FACT)
    body = _saved_request(rig)
    rig.replies.append(_FOCUS)
    def add(stage):
        if stage == "/api/chat":
            rig.save("Cedar-River-36 seminar order requires a second quote.")
    rig.after_response = add
    response = _post_review(rig, PROPOSE, dict(body, coordinate_review=dict(_SHARE, use_facts=True)))
    assert response.status_code == 409 and "offline_review" not in response.json
    assert len(rig.calls) == 1


def test_coordinated_no_unsolicited_facts_or_model_substitution(actual_wire, monkeypatch):
    rig = actual_wire
    def forbidden():
        pytest.fail("No memory read authorized")
    monkeypatch.setattr(rig.panel, "_restricted_adapter", forbidden)
    _, request = _coordinated(rig, _saved_request(rig))
    rig.tags[0]["digest"] = "c" * 64
    response = _post_review(rig, RETURN, request)
    assert response.status_code == 409 and "advice" not in response.json
    assert len(rig.calls) == 1


def test_coordinated_deferral_must_seek_clarification(actual_wire):
    rig = actual_wire
    pair, request = _coordinated(rig, _saved_request(rig))
    for role in ("sequencing", "verification"):
        request[role] = pair[role].splitlines()[-1]
    rig.replies.append({"next": "clarify", "reason": "scope"})
    result = _post_review(rig, RETURN, request)
    assert result.status_code == 200 and result.json["coordination"]["next"] == "clarify"
    assert result.json["executed"] is result.json["authorization_granted"] is False


def test_coordinated_facts_require_separate_evaluation_permission(actual_wire, monkeypatch):
    rig = actual_wire
    rig.save(_PRIVATE_FACT)
    request = _with_facts(rig)
    without = {k: v for k, v in request.items() if k != "use_review_facts"}
    with monkeypatch.context() as local:
        local.setattr(rig.panel, "_restricted_adapter", lambda: pytest.fail("No fresh fact permission"))
        for body in (without, dict(request, use_review_facts=1), dict(request, use_review_facts=False)):
            assert _post_review(rig, RETURN, body).status_code == 400
    assert len(rig.calls) == 1
    rig.replies.append(_DECISION)
    assert _post_review(rig, RETURN, request).status_code == 200
    assert len(rig.calls) == 2


def test_coordinated_only_selected_step_and_dependency_chain_are_shared(actual_wire):
    rig = actual_wire
    body = prepare(rig)
    rig.replies.extend([{"objective": PRIVATE, "steps": [
        {"capability": "local.documents.search", "expected_outcome": PRIVATE},
        {"capability": "calculator.labor", "expected_outcome": PRIVATE},
        {"capability": "compose.extract_records", "expected_outcome": RULE, "depends_on": [0]},
        {"capability": "compose.aggregate_usd", "expected_outcome": RULE, "depends_on": [2]}]},
        {"step": 4, "operation": "calculate a cost", "sequencing_notes": [], "verification_notes": []}])
    response = _post_review(rig, PROPOSE, dict(body, coordinate_review={"use_facts": False, "notes": []}))
    assert response.status_code == 200, response.json
    files = response.json["offline_review"]
    assert "calculate a cost" in files["verification"] and "calculate a cost" not in files["sequencing"]
    assert "sum amounts" not in files["verification"]
    assert all(name in files["sequencing"] for name in ("find evidence", "extract records", "sum amounts"))
    assert '"step": 4' in files["sequencing"] and '"step": 2' not in files["sequencing"]
