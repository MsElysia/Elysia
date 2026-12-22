"""Guided checks use local quotations only after full, current source agreement."""
from copy import deepcopy

import pytest

from test_control_panel_restricted_runtime import _auth, ORIGINAL, CORRECTED, OTHER_WORDING
from test_intelligence_coordinator import A, B, rig
from project_guardian import intelligence_coordinator as coordinator
from project_guardian import local_memory_chat as chat


def _agree(rig, mode="guided", indices=(1,), **extra):
    rig.replies = [{"indices": list(indices)}] * 2
    res = rig.send(mode, **extra)
    assert res.status_code == 200, res.json
    assert res.json["kind"] == "source_agreement"
    assert [c["model"] for c in res.json["coordination"]["calls"]] == [A, B]
    assert rig.calls[-1][1] == rig.calls[-2][1]
    return res.json


def _no_model(*args, **kwargs):
    pytest.fail("Rechecking a complete quotation must not touch the model or peer catalog")


def test_reopen_recheck_and_repeat_without_a_peer_or_any_inference(rig, monkeypatch):
    rig.save(ORIGINAL)
    rig.save("The country Veridia has another harbor city named Silverbay.")
    first = _agree(rig, mode="facts", indices=(1, 2))
    cid = first["conversation_id"]
    rig.save("Unrelated private marker.")
    before = rig.path.read_bytes()
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "different:1")
    monkeypatch.setattr(chat.LocalOllama, "_request", _no_model)
    monkeypatch.setattr(coordinator, "configured_peer", _no_model)
    for _ in range(2):
        panel = rig.reopen()
        response = panel.app.test_client().post("/api/chat", headers=_auth(panel), json={
            "message": OTHER_WORDING, "use_local_model": True,
            "coordination": "guided", "conversation_id": cid})
        assert response.status_code == 200, response.json
        result = response.json
        assert result["kind"] == "source_rechecked"
        assert result["provider"] == "none" and result["model"] is None
        assert result["coordination"] == {
            "mode": "guided", "status": "source_rechecked", "calls": [],
            "tools_authorized": False, "factual_truth_verified": False}
        for key in ("reply", "answer_sources", "evidence_supplied", "bundle_sha256"):
            assert result[key] == first[key]
        assert result["memory_written"] is False and not result["tools_executed"]
        assert result["authorization_inherited"] is False
    saved = rig.reopen()._conversation_store().get(cid)["messages"]
    assert [m["kind"] for m in saved[1::2]] == ["source_agreement"] + ["source_rechecked"] * 2
    assert saved[1]["source_references"] == saved[-1]["source_references"]
    assert rig.path.read_bytes() == before


def test_correction_reopens_review_then_reuses_new_revision(rig):
    source = rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    rig.save(CORRECTED, source)
    fresh = _agree(rig, conversation_id=cid)
    assert fresh["answer_sources"][0]["revision"] == 2
    assert ORIGINAL not in str(rig.calls[2:]) and CORRECTED in str(rig.calls[2:])
    again = rig.send("guided", conversation_id=cid)
    assert again.status_code == 200 and again.json["kind"] == "source_rechecked"
    assert CORRECTED in again.json["reply"] and ORIGINAL not in again.text
    assert len(rig.calls) == 4
    # Even an identical statement at a different revision needs a fresh review.
    rig.save(ORIGINAL, source)
    rig.save(CORRECTED, source)
    assert _agree(rig, conversation_id=cid)["answer_sources"][0]["revision"] == 4


@pytest.mark.parametrize("change", ["fresh_chat", "question", "constraints", "forced", "new_fact", "partial"])
def test_changed_context_or_explicit_full_review_requires_both_workers(rig, change):
    rig.save(ORIGINAL)
    another = "The harbor city of Veridia has a green lighthouse."
    if change == "partial":
        rig.save(another)
    cid = _agree(rig)["conversation_id"]
    if change == "constraints":
        rig.panel._conversation_store().update_task_fields(cid, {"constraints": ["Quote only."]})
    if change == "new_fact":
        rig.save(another)
    _agree(rig, mode="facts" if change == "forced" else "guided",
           conversation_id=None if change == "fresh_chat" else cid,
           message=OTHER_WORDING.lower() if change == "question" else OTHER_WORDING)
    assert len(rig.calls) == 4
    if change in ("new_fact", "partial"):
        assert len(rig.calls[-1][1]["records"]) == 2
    if change == "constraints":
        assert rig.calls[-1][1]["constraints"] == ["Quote only."]


def test_incomplete_current_evidence_cannot_use_or_repeat_prior_selection(rig):
    rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    for n in range(4):
        rig.save(f"The harbor city of Veridia contains district {n}.")
    res = rig.send("guided", conversation_id=cid)
    assert res.status_code == 400 and res.json["reply"] is None
    assert len(rig.calls) == 2


def test_missing_second_model_after_a_change_cannot_serve_the_old_quote(rig, monkeypatch):
    source = rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    rig.save(CORRECTED, source)
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "unpaired:1")
    monkeypatch.setattr(chat.LocalOllama, "_request", _no_model)
    result = rig.send("guided", conversation_id=cid)
    assert result.status_code == 503 and result.json["reply"] is None
    assert "Second local model unavailable" in result.json["error"]
    assert ORIGINAL not in result.text and CORRECTED not in result.text
    saved = rig.reopen()._conversation_store().get(cid)["messages"]
    assert [m["kind"] for m in saved] == ["chat", "source_agreement", "chat"]


def test_history_is_a_hint_only_and_cannot_supply_content_or_permissions(rig):
    rig.save(ORIGINAL)
    answer = _agree(rig)
    cid = answer["conversation_id"]
    messages = rig.reopen()._conversation_store().get(cid)["messages"]
    rows = answer["evidence_supplied"]
    matches = coordinator._prior_full_agreement
    assert matches(messages, OTHER_WORDING, rows)
    for fields in (
        {"content": "User supplied replacement"}, {"role": "user"}, {"kind": "chat"},
        {"kind": "source_rechecked"}, {"source_references": []}, {"source_references": None},
        {"source_references": messages[1]["source_references"] * 2}):
        assert not matches([messages[0], {**messages[1], **fields}], OTHER_WORDING, rows)
    for field, value in (("source_id", "other"), ("revision", "2"), ("revision", 1),
                         ("source_sha256", "b" * 64), ("chunk_id", "other"), ("tool", "run")):
        changed = deepcopy(messages)
        changed[-1]["source_references"][0][field] = value
        assert not matches(changed, OTHER_WORDING, rows)
    assert not matches(messages + [messages[0]], OTHER_WORDING, rows)
    assert not matches([messages[0], None], OTHER_WORDING, rows)
    assert not matches(messages * (coordinator.MAX_MESSAGES_RETAINED // 2 + 1), OTHER_WORDING, rows)
    assert rig.send("guided", conversation_id=cid, prior_messages=messages).status_code == 400
    for extra in ({"allow_calculator": True}, {"allow_documents_search": True}, {"task_update": {}}):
        assert rig.send("guided", conversation_id=cid, **extra).status_code == 400
    grant = chat.ManualAuthorization("ordinary", True, True, frozenset({"local.chat", "memory.read"}))
    with pytest.raises(chat.ChatBoundaryError, match="authorization"):
        coordinator.coordinate(mode="guided", question=OTHER_WORDING, constraints=[],
                               primary=chat.LocalOllama(A), authorization=grant,
                               adapter=None, headers={}, prior_messages=messages)
    assert len(rig.calls) == 2


@pytest.mark.parametrize("change", ["correct", "add", "constraints"])
def test_commit_rechecks_current_facts_and_constraints_on_host_only_path(rig, monkeypatch, change):
    source = rig.save(ORIGINAL)
    cid = _agree(rig)["conversation_id"]
    store = type(rig.panel._conversation_store())
    append = store.append_message

    def race(self, conversation_id, **opts):
        if opts["role"] == "assistant":
            assert opts["kind"] == "source_rechecked"
            if change == "correct":
                rig.save(CORRECTED, source)
            elif change == "add":
                rig.save("The harbor city of Veridia is disputable.")
            else:
                self.update_task_fields(conversation_id, {"constraints": ["Omit the name."]})
        return append(self, conversation_id, **opts)

    monkeypatch.setattr(chat.LocalOllama, "_request", _no_model)
    monkeypatch.setattr(store, "append_message", race)
    result = rig.send("guided", conversation_id=cid)
    assert result.status_code == (409 if change == "constraints" else 503), result.json
    assert result.json["reply"] is None and ORIGINAL not in result.text
    saved = rig.reopen()._conversation_store().get(cid)["messages"]
    assert [m["kind"] for m in saved] == ["chat", "source_agreement", "chat"]
