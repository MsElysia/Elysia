"""Strict persisted checkpoint read boundary, using disposable real writer data."""
import hashlib
import json
from pathlib import Path

import pytest

from project_guardian.conversation_continuity import (
    ConversationStore, ContinuityError, _canonical, resolve_conversation_root,
)

GOAL = "Review fictional inventory"
MARKER = "CORRUPTED-CONTEXT-FIXTURE"
CASES = [
    "truncated", "truncated_rehashed", "missing_hash", "bad_hash", "changed_content",
    "duplicate_root", "duplicate_nested", "nan", "infinity", "overflow",
    "malformed_json", "invalid_utf8", "null", "missing_file", "directory",
    "revision_bool", "revision_float", "revision_negative", "revision_mismatch",
    "revision_missing", "identity", "schema", "wrong_list", "wrong_steps",
    "wrong_auth", "wrong_operator", "wrong_timestamp", "record_bool", "record_float",
    "record_negative", "record_missing_revision", "record_duplicate", "record_identity",
    "record_missing", "record_malformed_shape", "record_truncated",
]


def seal(value):
    fields = {k: v for k, v in value.items()
              if k not in {"created_utc", "revision", "reason", "content_sha256"}}
    value["content_sha256"] = hashlib.sha256(_canonical(fields).encode()).hexdigest()
    return value


def damage(store, cid, case):
    cp = store._checkpoint_path(cid)
    rp = store._conv_path(cid)
    data = json.loads(cp.read_text())
    if case == "missing_file":
        cp.unlink(); return
    if case == "directory":
        cp.unlink(); cp.mkdir(); return
    if case == "invalid_utf8":
        cp.write_bytes(b'\xff'); return
    if case == "malformed_json":
        cp.write_text("{"); return
    if case == "null":
        cp.write_text("null"); return
    if case == "duplicate_root":
        cp.write_text('{"revision":99,' + json.dumps(data)[1:]); return
    if case == "duplicate_nested":
        raw = json.dumps(data)
        value = json.dumps(data["operator_authored"]["outstanding_steps"])
        cp.write_text(raw.replace('"outstanding_steps": ' + value,
                      '"outstanding_steps": false, "outstanding_steps": ' + value)); return
    if case.startswith("record_"):
        record = json.loads(rp.read_text())
        if case == "record_missing":
            rp.unlink(); return
        if case == "record_malformed_shape":
            record["task_steps"] = [1]
        elif case == "record_truncated":
            record = {k: record[k] for k in ("schema", "conversation_id", "checkpoint_revision")}
        elif case == "record_duplicate":
            rp.write_text('{"checkpoint_revision":99,' + json.dumps(record)[1:]); return
        elif case == "record_missing_revision":
            del record["checkpoint_revision"]
        elif case == "record_identity":
            record["conversation_id"] = "conv_0000000000000000"
        else:
            record["checkpoint_revision"] = {"record_bool": True, "record_float": 1.0,
                                               "record_negative": -1}[case]
        rp.write_text(json.dumps(record)); return
    if case in ("truncated", "truncated_rehashed"):
        data = {k: data[k] for k in ("schema", "conversation_id", "revision")}
        if case == "truncated_rehashed":
            seal(data)
    elif case == "missing_hash":
        del data["content_sha256"]
    elif case == "bad_hash":
        data["content_sha256"] = "0" * 64
    elif case == "changed_content":
        data["next_safe_action"] = MARKER
    elif case in ("nan", "infinity", "overflow"):
        data["confirmed_facts"] = [float("nan") if case == "nan" else float("inf")]
        seal(data)
        raw = json.dumps(data)
        cp.write_text(raw.replace("Infinity", "1e999") if case == "overflow" else raw); return
    elif case == "revision_missing":
        del data["revision"]
    elif case.startswith("revision_"):
        data["revision"] = {"revision_bool": True, "revision_float": 1.0,
                            "revision_negative": -1, "revision_mismatch": 2}[case]
    else:
        key, value = {
            "identity": ("conversation_id", "conv_0000000000000000"),
            "schema": ("schema", "incorrect"),
            "wrong_list": ("confirmed_facts", {}),
            "wrong_steps": ("task_steps", [1]),
            "wrong_auth": ("authorization_state", "granted"),
            "wrong_operator": ("operator_authored", {"outstanding_steps": 1, "next_safe_action": False}),
            "wrong_timestamp": ("created_utc", "invalid"),
        }[case]
        data[key] = value
        seal(data)
    cp.write_text(json.dumps(data), encoding="utf-8")


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("case", CASES)
def test_damaged_checkpoint_refused_without_rewrite(tmp_path, case):
    store = ConversationStore(resolve_conversation_root(tmp_path))
    cid = store.create(objective=GOAL)["conversation_id"]
    store.write_checkpoint(cid, reason="operator")
    damage(store, cid, case)
    before = snapshot(tmp_path)
    # For a non-file destination the store constructor may itself refuse the unsafe layout.
    for read in (lambda s: s.get_checkpoint(cid), lambda s: s.assemble_model_context(
            cid, "Summarize fictional inventory", budget_tokens=8192)):
        with pytest.raises(ContinuityError) as exc:
            read(ConversationStore(resolve_conversation_root(tmp_path)))
        assert MARKER not in str(exc.value)
        assert str(tmp_path) not in str(exc.value)
        assert snapshot(tmp_path) == before


@pytest.mark.parametrize("reason", ["operator", "rollover", "shutdown"])
def test_real_checkpoint_reopen_and_historical_projection(tmp_path, reason):
    store = ConversationStore(resolve_conversation_root(tmp_path))
    cid = store.create(objective=GOAL, constraints=["No purchases"])["conversation_id"]
    assert store.get_checkpoint(cid) is None
    store.append_message(cid, role="user", content="Fictional stock note")
    old = store.write_checkpoint(cid, reason=reason)
    assert old == seal(dict(old))
    # A same-revision record may legitimately have newer ordinary fields.
    store.update_task_fields(cid, {"constraints": ["No delivery"], "next_safe_action": "Count boxes"})
    again = ConversationStore(resolve_conversation_root(tmp_path))
    before = snapshot(tmp_path)
    assert again.get_checkpoint(cid) == old
    context = again.assemble_model_context(cid, "What next?", budget_tokens=8192)
    assert context["checkpoint"]["revision"] == old["revision"]
    assert context["checkpoint"]["constraints"] == ["No delivery"]
    assert context["checkpoint"]["authorization_state"] == "none"
    assert context["next_safe_action"] == "Count boxes"
    assert snapshot(tmp_path) == before
