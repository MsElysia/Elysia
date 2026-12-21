"""Contained chat failure diagnostics never publish private dependency details."""
import logging

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.conversation_continuity import (
    ConversationStore, ContinuityError, ConstraintConflict,
)
from project_guardian.restricted_runtime_adapter import RestrictedRuntimeAdapter
from test_chat_constraint_propagation import ask, circuit
from test_chat_objective_freshness import seed
from test_control_panel_restricted_runtime import _auth
from test_conversation_store_containment import snapshot

MARKERS = ("SYNTHETIC_PRIVATE_PATH", "SYNTHETIC_PRIVATE_RECORD",
           "SYNTHETIC_PRIVATE_CAUSE", "SYNTHETIC_PRIVATE_REPR")


class PrivateFault(OSError):
    def __str__(self):
        return MARKERS[0]
    def __repr__(self):
        return MARKERS[3]


def fail(*args, **kwargs):
    try:
        raise RuntimeError(MARKERS[2])
    except RuntimeError as cause:
        raise PrivateFault(MARKERS[1]) from cause


def assert_private(response, caplog, capsys):
    output = capsys.readouterr()
    formatted = "\n".join(logging.Formatter("%(levelname)s:%(message)s").format(r)
                           for r in caplog.records)
    observed = "\n".join((response.get_data(as_text=True), formatted, output.out, output.err))
    assert not any(marker in observed for marker in MARKERS), observed
    assert "Traceback (most recent call last)" not in observed
    assert all(r.exc_info is None and not r.stack_info for r in caplog.records)


@pytest.mark.parametrize("phase,status,diagnostic,local", [
    ("attach_plain", 503, "Contained chat could not attach restricted runtime", False),
    ("attach_model", 503, "Local model chat could not attach restricted runtime", True),
    ("retrieve_plain", 500, "Contained chat failed", False),
    ("store", 500, "Contained chat failed", True),
    ("record", 500, "Contained chat failed", True),
    ("checkpoint", 500, "Local model chat failed", True),
    ("context", 500, "Local model chat failed", True),
    ("transport", 500, "Local model chat failed", True),
    ("error_append", 500, "Contained chat failed", True),
    ("persist", 503, "Could not persist conversation turn", True),
])
def test_unexpected_endpoint_failure(circuit, monkeypatch, caplog, capsys,
                                     phase, status, diagnostic, local):
    reopen, captured = circuit
    panel = reopen()
    store, a, b = seed(panel)
    before = snapshot(store._conv_dir(a))
    other = snapshot(store._conv_dir(b))
    caplog.set_level(logging.ERROR)
    caplog.clear()
    capsys.readouterr()
    with monkeypatch.context() as patch:
        if phase.startswith("attach"):
            patch.setattr(panel, "_restricted_adapter", fail)
        elif phase == "retrieve_plain":
            patch.setattr(RestrictedRuntimeAdapter, "handle", fail)
        elif phase == "store":
            patch.setattr(panel, "_conversation_store", fail)
        elif phase == "record":
            patch.setattr(ConversationStore, "get", fail)
        elif phase == "checkpoint":
            patch.setattr(ConversationStore, "_get_checkpoint_unlocked", fail)
        elif phase == "context":
            patch.setattr(ConversationStore, "assemble_model_context", fail)
        elif phase in ("transport", "error_append"):
            original = chat.LocalOllama._request
            def request(model, method, route, payload=None):
                if route == "/api/show":
                    if phase == "error_append":
                        raise chat.ChatBoundaryError("local model unavailable or malformed response")
                    fail()
                return original(model, method, route, payload)
            patch.setattr(chat.LocalOllama, "_request", request)
            if phase == "error_append":
                patch.setattr(ConversationStore, "append_message", fail)
        elif phase == "persist":
            patch.setattr(ConversationStore, "append_message", fail)
        response = ask(panel, a, use_local_model=local)
    assert response.status_code == status, response.get_json()
    assert_private(response, caplog, capsys)
    assert any(r.getMessage() == diagnostic for r in caplog.records)
    result = response.get_json()
    assert not result.get("success") and not result.get("tools_executed")
    assert not result.get("authorization_inherited")
    if phase == "persist":
        assert result["conversation_saved"] is False
        assert result["reply"] == "Synthetic reply."
    else:
        assert result.get("reply") is None
    if phase != "persist":
        assert not captured
    assert snapshot(store._conv_dir(a)) == before
    assert snapshot(store._conv_dir(b)) == other
    assert ask(reopen(), a).status_code == 200
    assert reopen()._conversation_store().get(a)["messages"][-1]["role"] == "assistant"


@pytest.mark.parametrize("error_kind,status", [
    ("continuity", 400), ("conflict", 409), ("model", 400), ("unavailable", 503),
])
def test_unrecognized_typed_detail_is_not_public(circuit, monkeypatch, caplog, capsys,
                                               error_kind, status):
    reopen, captured = circuit
    panel = reopen()
    store, a, _ = seed(panel)
    before = snapshot(store._conv_dir(a))
    def fault(*args, **kwargs):
        try:
            raise RuntimeError(MARKERS[2])
        except RuntimeError as cause:
            cls = {"continuity": ContinuityError, "conflict": ConstraintConflict,
                   "model": chat.ChatBoundaryError, "unavailable": chat.ChatBoundaryError}[error_kind]
            raise cls(MARKERS[0] + (" unavailable" if error_kind == "unavailable" else "")) from cause
    caplog.clear()
    capsys.readouterr()
    with monkeypatch.context() as patch:
        if error_kind in ("continuity", "conflict"):
            patch.setattr(ConversationStore, "assemble_model_context", fault)
        else:
            patch.setattr(chat.LocalOllama, "_request", fault)
        response = ask(panel, a)
    assert response.status_code == status
    assert_private(response, caplog, capsys)
    assert response.get_json()["success"] is False and response.get_json()["reply"] is None
    record = reopen()._conversation_store().get(a)
    if error_kind in ("model", "unavailable"):
        assert [m["role"] for m in record["messages"]] == ["user"]
    else:
        assert snapshot(store._conv_dir(a)) == before
    assert not captured


def test_authentication_dependency_failure_stays_closed(circuit, monkeypatch, caplog, capsys):
    reopen, captured = circuit
    panel = reopen()
    store, a, _ = seed(panel)
    headers = _auth(panel)
    before = snapshot(store._conv_dir(a))
    with monkeypatch.context() as patch:
        patch.setattr(panel, "_dashboard_operator_token", fail)
        patch.setattr(panel, "_conversation_store", lambda: pytest.fail("unauthorized store read"))
        response = ask(panel, a, headers=headers)
    assert response.status_code == 500
    assert_private(response, caplog, capsys)
    assert not response.get_json().get("success") and not captured
    assert snapshot(store._conv_dir(a)) == before


def test_coordination_failure_stays_private(circuit, monkeypatch, caplog, capsys):
    from project_guardian import intelligence_coordinator
    reopen, captured = circuit
    panel = reopen()
    store, a, _ = seed(panel)
    before = snapshot(store._conv_dir(a))
    monkeypatch.setattr(intelligence_coordinator, "coordinate", fail)
    response = ask(panel, a, coordination="draft")
    assert response.status_code == 500
    assert_private(response, caplog, capsys)
    assert not response.get_json().get("success") and not captured
    assert snapshot(store._conv_dir(a)) == before


def test_unknown_model_detail_does_not_reach_capability_telemetry(circuit, monkeypatch):
    from project_guardian.capability_awareness import get_execution_evidence_store
    reopen, captured = circuit
    panel = reopen()
    store, a, _ = seed(panel)
    def fault(*args, **kwargs):
        raise chat.ChatBoundaryError(MARKERS[1])
    monkeypatch.setattr(chat.LocalOllama, "_request", fault)
    response = ask(panel, a)
    assert response.status_code == 400
    evidence = get_execution_evidence_store().get("intelligence.ollama.chat")
    assert evidence is not None and evidence.success is False
    assert evidence.failure_reason == "local model request failed"


def test_known_model_unavailable_and_no_model_healthy(circuit, monkeypatch, caplog, capsys):
    reopen, captured = circuit
    panel = reopen()
    store, a, _ = seed(panel)
    with monkeypatch.context() as patch:
        def fault(*args, **kwargs):
            raise chat.ChatBoundaryError("local model unavailable or malformed response") from OSError(MARKERS[2])
        patch.setattr(chat.LocalOllama, "_request", fault)
        response = ask(panel, a)
    assert response.status_code == 503
    assert response.get_json()["error"] == "local model unavailable or malformed response"
    assert_private(response, caplog, capsys)
    assert [m["role"] for m in store.get(a)["messages"]] == ["user"]
    fact = panel.app.test_client().post("/api/restricted/v1/facts", headers=_auth(panel),
        json={"statement": "The fictional sample is cobalt."})
    assert fact.status_code == 201
    response = ask(reopen(), a, use_local_model=False)
    assert response.status_code == 200
    assert response.get_json()["success"] and "cobalt" in response.get_json()["reply"]
    assert not captured
