"""A rejected chat must not commit task fields before checkpoint admission."""
import json

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.conversation_continuity import ConversationStore
from test_chat_constraint_propagation import ask, constraints_on_wire, circuit
from test_conversation_identity_gate import initialized
from test_conversation_store_containment import snapshot
from test_control_panel_restricted_runtime import _auth

MARKER = "Synthetic B private checkpoint marker"
UPDATE = {"title": "Synthetic new title", "objective": "Synthetic revised objective"}
STEPS = ["Keep operator step"]


def checkpoints(store, a, b):
    store.update_task_fields(b, {"objective": MARKER})
    for cid in (a, b):
        store.commit_operator_task_state(cid, expected_revision=0, outstanding_steps=STEPS,
                                         next_safe_action=STEPS[0])


def damage(store, a, b, fault):
    path = store._checkpoint_path(a)
    if fault == "foreign":
        path.write_bytes(store._checkpoint_path(b).read_bytes())
    elif fault == "foreign-later":
        store.write_checkpoint(b, reason="operator", force=True)
        path.write_bytes(store._checkpoint_path(b).read_bytes())
    else:
        prior = store.get_checkpoint(a)
        if fault == "foreign-same-digest":
            saved_hash = prior["content_sha256"]
            prior = store.get_checkpoint(b)
            prior["content_sha256"] = saved_hash
        elif fault == "missing-id":
            del prior["conversation_id"]
        elif fault == "schema":
            prior["schema"] = "synthetic.invalid"
        elif fault == "nonobject":
            prior = [prior]
        elif fault == "decoded-null":
            prior = None
        elif fault == "bad-json":
            path.write_text("{bad synthetic json", encoding="utf-8")
            return
        else:
            prior["conversation_id"] = {"null-id": None, "number-id": 42, "bool-id": True,
                                        "list-id": [a], "object-id": {"id": a},
                                        "empty-id": "", "invalid-id": "synthetic foreign"}[fault]
        path.write_text(json.dumps(prior), encoding="utf-8")


def forbid_transport(monkeypatch):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-task-admission:1")
    monkeypatch.setenv("ELYSIA_CONTEXT_BUDGET_TOKENS", "8192")
    calls = []
    def forbidden(*args, **kwargs):
        calls.append("transport or tool")
        raise AssertionError("rejected task update reached transport or tool")
    monkeypatch.setattr(chat.LocalOllama, "_request", forbidden)
    monkeypatch.setattr(chat, "calculate_local", forbidden)
    return calls


@pytest.mark.parametrize("fault", ["foreign", "foreign-later", "foreign-same-digest",
    "missing-id", "null-id", "number-id", "bool-id", "list-id", "object-id",
    "empty-id", "invalid-id", "schema", "nonobject", "decoded-null", "bad-json"])
def test_rejected_chat_preserves_all_storage(initialized, tmp_path, monkeypatch, fault):
    panel, store, a, b = initialized
    checkpoints(store, a, b)
    damage(store, a, b, fault)
    before = snapshot(tmp_path)
    calls = forbid_transport(monkeypatch)
    result = ask(panel, a, task_update=UPDATE)
    try:
        expected = ("malformed checkpoint" if fault in {"schema", "nonobject", "decoded-null"}
                    else "local model chat failed" if fault == "bad-json"
                    else "checkpoint identity mismatch")
        assert result.status_code == (500 if fault == "bad-json" else 400), result.get_json()
        body = result.get_json()
        assert body["success"] is False and body["error"] == expected
        assert body["reply"] is None and not body.get("tools_executed")
        assert not body.get("memory_written") and not body.get("authorization_inherited")
        assert MARKER not in result.get_data(as_text=True)
    finally:
        assert not calls
        assert snapshot(tmp_path) == before


def test_checkpoint_swap_after_route_snapshot_before_locked_update(initialized, tmp_path, monkeypatch):
    panel, store, a, b = initialized
    checkpoints(store, a, b)
    calls = forbid_transport(monkeypatch)
    original = ConversationStore.update_task_fields
    after_swap = []
    # Mimic a cooperating writer acquiring the same shared lock before
    # the route's writer. This is after route get(A), not before request.
    def interleave(self, cid, updates, **kwargs):
        assert cid == a
        assert not after_swap
        with store._lock:
            damage_without_recursive_lock = store._checkpoint_path(b).read_bytes()
            store._checkpoint_path(a).write_bytes(damage_without_recursive_lock)
        after_swap.append(snapshot(tmp_path))
        return original(self, cid, updates, **kwargs)
    monkeypatch.setattr(ConversationStore, "update_task_fields", interleave)
    response = ask(panel, a, task_update=UPDATE)
    assert len(after_swap) == 1
    assert response.status_code == 400
    assert response.get_json()["error"] == "checkpoint identity mismatch"
    assert not calls and MARKER not in response.get_data(as_text=True)
    assert snapshot(tmp_path) == after_swap[0]


@pytest.mark.parametrize("fault", ["foreign", "schema"])
def test_no_update_and_unrelated_patch_behavior(initialized, tmp_path, monkeypatch, fault):
    panel, store, a, b = initialized
    checkpoints(store, a, b)
    damage(store, a, b, fault)
    calls = forbid_transport(monkeypatch)
    before = snapshot(tmp_path)
    response = ask(panel, a)
    assert response.status_code == 400 and response.get_json()["success"] is False
    assert not calls and snapshot(tmp_path) == before
    path = store._checkpoint_path(a)
    old_checkpoint = path.read_bytes()
    # Direct host update and operator PATCH remain independent of the
    # chat's checkpoint admission policy.
    store.update_task_fields(a, {"title": "Host synthetic update"})
    assert store.get(a)["title"] == "Host synthetic update"
    response = panel.app.test_client().patch(f"/api/conversations/{a}", headers=_auth(panel),
                                             json={"title": "Operator synthetic update"})
    assert response.status_code == 200
    assert store.get(a)["title"] == "Operator synthetic update"
    assert path.read_bytes() == old_checkpoint


@pytest.mark.parametrize("has_checkpoint", [False, True])
def test_healthy_chat_update_preserves_constraints_and_operator_locks(circuit, has_checkpoint):
    reopen, captured = circuit
    panel = reopen()
    store = panel._conversation_store()
    a = store.create(objective="Synthetic original", constraints=["Keep fictional"])["conversation_id"]
    if has_checkpoint:
        store.commit_operator_task_state(a, expected_revision=0, outstanding_steps=STEPS,
                                         next_safe_action=STEPS[0])
    response = ask(panel, a, task_update={**UPDATE, "constraints": ["Keep fictional"],
        "outstanding_steps": ["Host proposed step"], "next_safe_action": "Host proposed step"})
    assert response.status_code == 200 and response.get_json()["success"] is True
    constraints_on_wire(captured, ["Keep fictional"])
    record = store.get(a)
    assert record["objective"] == UPDATE["objective"] and record["title"] == UPDATE["title"]
    assert record["outstanding_steps"] == (STEPS if has_checkpoint else ["Host proposed step"])
    assert record["next_safe_action"] == (STEPS[0] if has_checkpoint else "Host proposed step")
    assert record["messages"][-1]["role"] == "assistant"
    assert reopen()._conversation_store().get(a)["title"] == UPDATE["title"]
    assert MARKER not in json.dumps(captured)


def test_healthy_initial_send_and_early_denials(circuit, tmp_path):
    reopen, captured = circuit
    panel = reopen()
    assert ask(panel, headers={}, task_update=UPDATE).status_code == 401
    assert not captured
    response = ask(panel, task_update={**UPDATE, "constraints": ["Keep fictional"]})
    assert response.status_code == 200
    a = response.get_json()["conversation_id"]
    store = panel._conversation_store()
    assert store.get(a)["title"] == UPDATE["title"]
    assert store.get(a)["objective"] == UPDATE["objective"]
    constraints_on_wire(captured, ["Keep fictional"])
    before = snapshot(tmp_path)
    count = len(captured)
    assert ask(panel, a, headers={}, task_update=UPDATE).status_code == 401
    assert ask(panel, a, task_update={**UPDATE, "constraints": ["Stale"]}).status_code == 409
    assert snapshot(tmp_path) == before and len(captured) == count
