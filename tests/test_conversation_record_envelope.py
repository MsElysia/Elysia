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
