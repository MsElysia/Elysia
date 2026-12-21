"""Conversation envelope read admission, actual store and contained dashboard."""
import json
from pathlib import Path
from contextlib import contextmanager

import pytest

from project_guardian.conversation_continuity import (
    ContinuityError, ConversationStore, resolve_conversation_root,
)


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


def corrupt(a, b, kind):
    raw = json.dumps(a, ensure_ascii=True)
    if kind == "identity":
        return json.dumps(b).encode()
    if kind == "missing-id":
        return json.dumps({k: v for k, v in a.items() if k != "conversation_id"}).encode()
    if kind == "invalid-id":
        return json.dumps(dict(a, conversation_id=42)).encode()
    if kind == "schema":
        return json.dumps(dict(a, schema="unknown")).encode()
    if kind == "missing-schema":
        return json.dumps({k: v for k, v in a.items() if k != "schema"}).encode()
    if kind == "invalid-utf8":
        return raw.encode() + b"\xff"
    if kind == "invalid-json":
        return raw[:-1].encode()
    if kind == "root-array":
        return ("[" + raw + "]").encode()
    if kind == "root-null":
        return b"null"
    if kind == "duplicate-top-same":
        return ('{"schema":' + json.dumps(a["schema"]) + "," + raw[1:]).encode()
    if kind == "duplicate-top-conflict":
        return ('{"conversation_id":' + json.dumps(b["conversation_id"]) + "," + raw[1:]).encode()
    if kind == "duplicate-nested-same":
        return (raw[:-1] + ',"legacy_extra":{"x":[{"same":1,"same":1}]}}').encode()
    if kind == "duplicate-nested-conflict":
        return (raw[:-1] + ',"legacy_extra":{"x":[{"same":1,"same":2}]}}').encode()
    if kind == "duplicate-escaped":
        return (raw[:-1] + ',"legacy_extra":{"a":1,"\\u0061":1}}').encode()
    if kind in ("NaN", "Infinity", "-Infinity", "1e309", "-1e309"):
        return (raw[:-1] + ',"legacy_extra":{"x":[' + kind + ']}}').encode()
    raise AssertionError(kind)


KINDS = ("identity", "missing-id", "invalid-id", "schema", "missing-schema",
         "invalid-utf8", "invalid-json", "root-array", "root-null",
         "duplicate-top-same", "duplicate-top-conflict", "duplicate-nested-same",
         "duplicate-nested-conflict", "duplicate-escaped", "NaN", "Infinity",
         "-Infinity", "1e309", "-1e309")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("operation", ["get", "append", "update", "commit", "checkpoint"])
def test_envelope_refusal_no_side_effects(tmp_path, kind, operation):
    store = ConversationStore(resolve_conversation_root(tmp_path))
    a = store.create(objective="Synthetic A")
    b = store.create(objective="Synthetic B")
    cid = a["conversation_id"]
    # Existing feedback/index/archive and all other record bytes must survive.
    archive = store._conv_path(cid).parent / "messages_archive.jsonl"
    archive.write_bytes(b'{"content":"synthetic archived fixture"}\n')
    store._conv_path(cid).write_bytes(corrupt(a, b, kind))
    before = snapshot(tmp_path)
    guard_calls = []
    @contextmanager
    def guard():
        guard_calls.append(True)
        yield
    actions = {
        "get": lambda: store.get(cid),
        "append": lambda: store.append_message(cid, role="user", content="Synthetic message A", commit_guard=guard),
        "update": lambda: store.update_task_fields(cid, {"title": "Synthetic updated"}),
        "commit": lambda: store.commit_operator_task_state(cid, expected_revision=0,
                                                          outstanding_steps=["Synthetic step"]),
        "checkpoint": lambda: store.write_checkpoint(cid, reason="operator"),
    }
    with pytest.raises(ContinuityError) as error:
        actions[operation]()
    assert str(error.value) in ("malformed conversation record", "conversation identity mismatch")
    assert not guard_calls
    assert snapshot(tmp_path) == before
    assert store.get(b["conversation_id"]) == b


def test_healthy_legacy_envelope_reopen_append_update_commit_checkpoint(tmp_path):
    root = resolve_conversation_root(tmp_path)
    store = ConversationStore(root)
    rec = store.create(objective="Synthetic healthy")
    cid = rec["conversation_id"]
    store.append_message(cid, role="user", content="First synthetic note")
    data = store.get(cid)
    for optional in ("operator_task_state", "task_steps", "advancement_needs_review"):
        data.pop(optional)
    # Unknown legacy extension with finite values, no nested domain migration.
    data["legacy_extra"] = {"nested": [1.25, -1e300, 0, {"same": "unicode \u2603"}]}
    path = store._conv_path(cid)
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()
    reopened = ConversationStore(root)
    assert reopened.get(cid) == data
    assert path.read_bytes() == before
    assert reopened.append_message(cid, role="assistant", content="Second synthetic note")["conversation_id"] == cid
    reopened.update_task_fields(cid, {"title": "Updated synthetic title"})
    reopened.commit_operator_task_state(cid, expected_revision=0, outstanding_steps=["Synthetic step"])
    checkpoint = reopened.write_checkpoint(cid, reason="operator")
    final = ConversationStore(root).get(cid)
    assert final["title"] == "Updated synthetic title"
    assert final["legacy_extra"] == data["legacy_extra"]
    assert len(final["messages"]) == 2
    assert final["outstanding_steps"] == ["Synthetic step"]
    assert checkpoint["conversation_id"] == cid
    assert reopened.get_checkpoint(cid)["conversation_id"] == cid


@pytest.mark.parametrize("kind", ["identity", "duplicate-nested-same", "1e309", "invalid-utf8"])
def test_contained_routes_refuse_corrupt_record_before_mutation_or_model(tmp_path, monkeypatch, kind):
    from project_guardian.contained_startup import build_contained_startup_config
    from project_guardian.local_memory_chat import LOCAL_MODEL_ENV, LocalOllama
    from test_control_panel_restricted_runtime import _auth, _memory, _panel

    config = build_contained_startup_config(tmp_path / "contained")
    panel = _panel(_memory(Path(config["memory_filepath"])), config=config)
    client = panel.app.test_client()
    auth = _auth(panel)
    a = client.post("/api/conversations", headers=auth, json={"objective": "Synthetic A"}).get_json()["conversation"]
    b = client.post("/api/conversations", headers=auth, json={"objective": "Synthetic B"}).get_json()["conversation"]
    cid = a["conversation_id"]
    store = panel._conversation_store()
    store._conv_path(cid).write_bytes(corrupt(a, b, kind))
    before = snapshot(tmp_path)
    model_calls = []
    def forbidden(*args, **kwargs):
        model_calls.append(True)
        raise AssertionError("model must not be instantiated")
    monkeypatch.setenv(LOCAL_MODEL_ENV, "synthetic-local")
    monkeypatch.setattr(LocalOllama, "__init__", forbidden)
    uri = f"/api/conversations/{cid}"
    requests = [
        ("get", uri, None),
        ("patch", uri, {"title": "Synthetic update"}),
        ("post", uri + "/task-state", {"expected_revision": 0, "outstanding_steps": ["Synthetic step"]}),
        ("post", uri + "/checkpoint", {}),
        ("post", "/api/chat", {"message": "Synthetic note", "conversation_id": cid, "use_local_model": True}),
    ]
    for method, url, payload in requests:
        kwargs = {"headers": auth}
        if payload is not None:
            kwargs["json"] = payload
        response = getattr(client, method)(url, **kwargs)
        assert response.status_code in (400, 404), (url, response.status_code, response.get_json())
        assert response.get_json()["success"] is False
        assert not model_calls
        assert snapshot(tmp_path) == before


def footprint(root):
    return {p.relative_to(root).as_posix(): ("dir",) if p.is_dir() else ("file", p.read_bytes())
            for p in root.rglob("*")}


@pytest.fixture
def panel_session(tmp_path, monkeypatch):
    from project_guardian.contained_startup import build_contained_startup_config
    from project_guardian.local_memory_chat import LocalOllama, LOCAL_MODEL_ENV
    from test_control_panel_restricted_runtime import _auth, _memory, _panel
    root = tmp_path / "contained"
    config = build_contained_startup_config(root)
    panel = _panel(_memory(Path(config["memory_filepath"])), config=config)
    client = panel.app.test_client()
    auth = _auth(panel)
    monkeypatch.setenv(LOCAL_MODEL_ENV, "synthetic-local")
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("model transport forbidden")
    monkeypatch.setattr(LocalOllama, "_request", forbidden)
    monkeypatch.setattr(LocalOllama, "generate", forbidden)
    created = client.post("/api/conversations", headers=auth, json={"objective": "Synthetic goal"})
    assert created.status_code == 201
    cid = created.get_json()["conversation_id"]
    return root, panel, client, auth, cid, calls


def plan():
    return {"ok": True, "objective": "Synthetic goal", "steps": [
        {"capability": "calculator.labor", "expected_outcome": "Calculate synthetic amount"}]}


@pytest.mark.parametrize("raw", ["1e309", "-1e309", "NaN", "Infinity", "-Infinity", "1", "true", "[]", "{}"])
def test_replan_http_category_refused_before_write(panel_session, raw):
    root, panel, client, auth, cid, calls = panel_session
    before = footprint(root)
    body = json.dumps({"conversation_id": cid, "expected_revision": 0, "validated": plan(),
                       "evaluation": {"met": False, "category": "PLACEHOLDER"}}).replace('"PLACEHOLDER"', raw)
    reply = client.post("/api/composition/apply-replan", headers=auth, data=body, content_type="application/json")
    assert reply.status_code == 400 and reply.get_json()["success"] is False
    assert footprint(root) == before and not calls
    assert client.get("/api/conversations/" + cid, headers=auth).status_code == 200
    assert panel._conversation_store().get(cid)["checkpoint_revision"] == 0


@pytest.mark.parametrize("category", ["verification_failed", None, "absent"])
def test_replan_healthy_category_and_reopen(panel_session, category):
    root, panel, client, auth, cid, calls = panel_session
    evaluation = {"met": False}
    if category != "absent":
        evaluation["category"] = category
    reply = client.post("/api/composition/apply-replan", headers=auth,
                        json={"conversation_id": cid, "expected_revision": 0,
                              "validated": plan(), "evaluation": evaluation})
    assert reply.status_code == 200 and reply.get_json()["saved"] is True
    assert client.get("/api/conversations/" + cid, headers=auth).status_code == 200
    store = panel._conversation_store()
    assert store.get(cid)["adaptive_replan"]["latest_failure_category"] == evaluation.get("category")
    assert store.get_checkpoint(cid)["adaptive_replan"] == store.get(cid)["adaptive_replan"]
    assert not calls


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"),
                                  {"a": {1: "one", "1": "duplicate"}}, {"a": {5: "coerced"}},
                                  {"a": object()}, {"a": (1, 2)}])
def test_direct_replan_nested_nonroundtrippable_refusal(tmp_path, bad):
    store = ConversationStore(resolve_conversation_root(tmp_path))
    cid = store.create(objective="Synthetic goal")["conversation_id"]
    before = footprint(tmp_path)
    proposed = dict(plan(), selected_next_capability={"nested": [bad]})
    with pytest.raises(ContinuityError):
        store.apply_validated_replan(cid, expected_revision=0, validated_plan=proposed,
                                     evaluation={"met": False, "category": "verification_failed"})
    assert footprint(tmp_path) == before


@pytest.mark.parametrize("missing", ["index", "outcome", "both"])
@pytest.mark.parametrize("damaged", [True, False])
def test_incomplete_metadata_refuses_actual_routes_and_constructor(panel_session, missing, damaged):
    root, panel, client, auth, cid, calls = panel_session
    store = panel._conversation_store()
    if damaged:
        store._conv_path(cid).write_bytes(b'{"schema":')
    if missing in ("index", "both"):
        store._index_path().unlink()
    if missing in ("outcome", "both"):
        store.outcome_store.path.unlink()
        assert not store.outcome_store.path.with_suffix(".json.bak").exists()
    before = footprint(root)
    uri = "/api/conversations/" + cid
    for method, path, data in [
        ("get", uri, None), ("patch", uri, {"title": "Synthetic change"}),
        ("post", uri + "/task-state", {"expected_revision": 0, "outstanding_steps": ["Synthetic step"]}),
        ("post", uri + "/checkpoint", {}),
        ("post", "/api/chat", {"message": "Synthetic note", "conversation_id": cid, "use_local_model": True}),
    ]:
        kwargs = {"headers": auth}
        if data is not None:
            kwargs["json"] = data
        result = getattr(client, method)(path, **kwargs)
        assert 400 <= result.status_code < 500 and result.get_json()["success"] is False
        assert "reconciliation" in result.get_json()["error"]
        assert footprint(root) == before and not calls
    with pytest.raises(ContinuityError, match="reconciliation"):
        ConversationStore(resolve_conversation_root(root))
    assert footprint(root) == before


def test_fresh_store_backup_and_custom_outcome_policy(tmp_path):
    root = resolve_conversation_root(tmp_path / "fresh")
    store = ConversationStore(root)
    assert store.list_conversations() == []
    cid = store.create(objective="Synthetic goal")["conversation_id"]
    feedback = store.outcome_store.path
    backup = feedback.with_suffix(".json.bak")
    feedback.rename(backup)
    before = footprint(tmp_path)
    reopened = ConversationStore(root)
    assert reopened.get(cid)["conversation_id"] == cid
    assert footprint(tmp_path) == before and not feedback.exists()
    # Supplied outcome store must not initialize or require default feedback.
    backup.unlink()
    marker = object()
    before = footprint(tmp_path)
    custom = ConversationStore(root, outcome_store=marker)
    assert custom.outcome_store is marker and custom.get(cid)["conversation_id"] == cid
    assert footprint(tmp_path) == before


@pytest.mark.parametrize("which", ["record", "checkpoint"])
def test_operator_pair_preflight_refuses_invalid_final_payload(tmp_path, monkeypatch, which):
    store = ConversationStore(resolve_conversation_root(tmp_path))
    cid = store.create(objective="Synthetic goal")["conversation_id"]
    store.write_checkpoint(cid, reason="operator")
    before = footprint(tmp_path)
    original = store._fit_checkpoint_unlocked
    def inject(record, checkpoint):
        original(record, checkpoint)
        (record if which == "record" else checkpoint)["synthetic_extension"] = {"bad": float("inf")}
    monkeypatch.setattr(store, "_fit_checkpoint_unlocked", inject)
    with pytest.raises(ContinuityError):
        store.commit_operator_task_state(cid, expected_revision=1, outstanding_steps=["Synthetic step"])
    assert footprint(tmp_path) == before


@pytest.mark.parametrize("kind", ["duplicate-escaped", "-1e309", "identity", "deep-duplicate"])
def test_corrupt_record_extended_routes_no_transport(panel_session, kind):
    root, panel, client, auth, cid, calls = panel_session
    store = panel._conversation_store()
    rec = store.get(cid)
    other = store.create(objective="Synthetic other")
    if kind == "deep-duplicate":
        raw = (json.dumps(rec)[:-1] + ',"extra":{"a":[{"nested":{"d":1,"d":2}}]}}').encode()
    else:
        raw = corrupt(rec, other, kind)
    store._conv_path(cid).write_bytes(raw)
    before = footprint(root)
    uri = "/api/conversations/" + cid
    step = "step_0123456789ab"
    step_uri = uri + "/task-steps/" + step
    for route, data in [
        (uri + "/resume", {}), (step_uri + "/complete", {"expected_revision": 0}),
        (step_uri + "/reopen", {"expected_revision": 0}),
        (step_uri + "/bind", {"expected_revision": 0, "capability": "calculator.labor", "arguments": {}}),
        (step_uri + "/execute", {"expected_revision": 0, "authorize_calculator": True}),
        ("/api/composition/propose-replan", {"conversation_id": cid, "step_id": step}),
        (step_uri + "/execute", {"expected_revision": 0, "authorize_compose_synthesize": True}),
    ]:
        result = client.post(route, headers=auth, json=data)
        assert 400 <= result.status_code < 500 and result.get_json()["success"] is False
        assert footprint(root) == before and not calls
