"""Committed synthesis must recover once and reject malformed competing writer rows."""
import json
from pathlib import Path

import pytest

from test_synthesis_recovery import (
    _prepared, _execute, _valid_draft, ScriptedModel, _synthesis_journal,
    SYNTHESIS_ADMISSION_ID,
)
from test_synthesis_dashboard_recovery import _prepare, _request, _reload, session, SYNTH_AUTH
from test_pending_execution_identity_fence import manifest
from project_guardian import composition_outcome_feedback as feedback
from project_guardian.conversation_continuity import ConversationStore


def _append_competing(store, cid, field, damage):
    # Writer-generated incomplete-context observation; both field values are
    # actually truncated at 80, not hand-constructed or rehashed history.
    outcome = {"success": False, "failure_category": "custom_failure_" + "x"*90,
               "recovery": "r"*90}
    receipt = {"execution_id": "exec_000000000000abcd",
               "capability": "custom.synthetic", "verified": False, "outcome": outcome}
    result = store.ingest_receipt(receipt, conversation_id=cid)
    assert result["ingested"] and result["entry"]["strategy_context"]["context_complete"] is False
    assert len(result["entry"][field]) == 80
    raw = json.loads(store.path.read_text())
    row = raw["entries"][-1]
    assert row == result["entry"]
    if damage == "length":
        row[field] += "x"
    elif damage == "type":
        row[field] = []
    elif damage == "duplicate":
        raw["entries"].append(dict(row))
    elif damage == "nonfinite":
        row["duration_ms"] = float("nan")
    if damage:
        store.path.write_text(json.dumps(raw, indent=2) + "\n")
    return raw


@pytest.mark.parametrize("field,damage", [
    (None, None), ("recovery", None), ("failure_category", None),
    ("recovery", "length"), ("failure_category", "length"),
    ("recovery", "type"), ("failure_category", "type"),
    ("recovery", "duplicate"), ("recovery", "nonfinite"),
])
def test_post_proof_competing_writer_direct(tmp_path, monkeypatch, field, damage):
    store, cid, _, sid, before, sibling = _prepared(tmp_path, planned=True)
    outcome = store.outcome_store.path
    journal = _synthesis_journal(store, cid)
    initial = outcome.read_bytes()
    original = feedback._atomic_write_json
    def fail(path, payload):
        if Path(path) == outcome:
            raise OSError("synthetic feedback interruption")
        return original(path, payload)
    model = ScriptedModel(_valid_draft())
    with monkeypatch.context() as m:
        m.setattr(feedback, "_atomic_write_json", fail)
        done = _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert done["verified"] and len(model.calls) == 1 and journal.is_file()
    assert initial == outcome.read_bytes()
    if field:
        _append_competing(store.outcome_store, sibling["conversation_id"], field, damage)
    stable = manifest(tmp_path)
    reopened = ConversationStore(store.root)
    replay = _execute(reopened, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["receipt"] == done["receipt"] and replay["idempotent"]
    assert not replay["executed"] and not replay["advanced"] and len(model.calls) == 1
    if damage:
        assert replay.get("outcome_feedback_status") == "unavailable"
        assert manifest(tmp_path) == stable and journal.is_file()
    else:
        assert replay.get("outcome_feedback_status") == "recorded"
        assert len(reopened.outcome_store.read_receipt_entries(SYNTHESIS_ADMISSION_ID)) == 1
        assert not journal.exists()
        final = manifest(tmp_path)
        again = _execute(ConversationStore(store.root), cid, sid, before, model,
                         execution_id=SYNTHESIS_ADMISSION_ID)
        assert again.get("outcome_feedback_status") == "recorded"
        assert manifest(tmp_path) == final and len(model.calls) == 1


@pytest.mark.parametrize("field,damage", [
    ("recovery", None), ("failure_category", None),
    ("recovery", "length"), ("failure_category", "length"),
    ("recovery", "type"), ("failure_category", "type"),
    ("recovery", "duplicate"), ("recovery", "nonfinite"),
])
def test_post_proof_competing_writer_http(session, tmp_path, monkeypatch, field, damage):
    client, replies, calls = session
    _, execute, before = _prepare(client)
    eid = "exec_000000000000d0c1"
    body = {"expected_revision": before["checkpoint_revision"], "execution_id": eid, **SYNTH_AUTH}
    outcome = tmp_path / "data" / "composition_outcome_feedback" / "store.json"
    journal = tmp_path / "conversations" / before["conversation_id"] / (eid + ".pending.json")
    original = feedback._atomic_write_json
    def fail(path, payload):
        if Path(path) == outcome:
            raise OSError("synthetic feedback interruption")
        return original(path, payload)
    replies.append({"draft":"DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY\nVerified labor: USD 1680.00"})
    with monkeypatch.context() as m:
        m.setattr(feedback, "_atomic_write_json", fail)
        done = _request(client, execute, body)
    assert done["verified"] and len(calls) == 1 and journal.exists()
    store = feedback.OutcomeFeedbackStore(outcome.parent, initialize=False)
    _append_competing(store, before["conversation_id"], field, damage)
    client = _reload(tmp_path)
    stable = manifest(tmp_path)
    replay = _request(client, execute, body)
    assert replay["receipt"] == done["receipt"] and replay["idempotent"]
    assert not replay["executed"] and not replay["advanced"] and len(calls) == 1
    if damage:
        assert replay.get("outcome_feedback_status") == "unavailable"
        assert manifest(tmp_path) == stable and journal.is_file()
    else:
        assert replay.get("outcome_feedback_status") == "recorded"
        assert len(store.read_receipt_entries(eid)) == 1 and not journal.exists()
        final = manifest(tmp_path)
        again = _request(_reload(tmp_path), execute, body)
        assert again.get("outcome_feedback_status") == "recorded"
        assert manifest(tmp_path) == final and len(calls) == 1

@pytest.mark.parametrize("damage", ["backup-missing", "backup-alias", "temp-alias", "primary-alias", "proof-shape"])
def test_ambiguous_alternative_preserves_manifest(tmp_path, monkeypatch, damage):
    from test_synthesis_recovery import _interrupted_feedback
    store, cid, sid, before, model, done, _ = _interrupted_feedback(
        tmp_path, monkeypatch, planned=True, replace_fault=False)
    outcome = store.outcome_store.path
    journal = _synthesis_journal(store, cid)
    backup = outcome.with_suffix(".json.bak")
    if damage == "backup-missing":
        backup.unlink()
    elif damage in ("backup-alias", "temp-alias", "primary-alias"):
        name = {"backup-alias": "STORE.JSON.BAK", "temp-alias": "STORE.JSON.TMP",
                "primary-alias": "STORE.JSON"}[damage]
        path = outcome.with_name(name)
        if path.exists():  # case-insensitive host: same underlying canonical file
            if damage != "temp-alias":
                pytest.skip("case-insensitive filesystem cannot hold competing alias")
        path.write_text("uncertain alternate evidence", encoding="utf-8")
    else:
        # Recover the real entry, then retain a journal with an invalid proof
        # envelope. Merely matching its credit digest cannot make it valid.
        original = json.loads(journal.read_text())
        result = _execute(ConversationStore(store.root), cid, sid, before, None,
                          execution_id=SYNTHESIS_ADMISSION_ID)
        assert result["outcome_feedback_status"] == "recorded"
        original["feedback_proof"]["prefix_count"] = True
        journal.write_text(json.dumps(original), encoding="utf-8")
    stable = manifest(tmp_path)
    result = _execute(ConversationStore(store.root), cid, sid, before, model,
                      execution_id=SYNTHESIS_ADMISSION_ID)
    assert result["outcome_feedback_status"] == "unavailable" and not result["executed"]
    assert result["receipt"] == done["receipt"] and journal.exists()
    assert manifest(tmp_path) == stable and len(model.calls) == 1


def test_actual_ordinary_writer_cap_classification_and_distinct_scopes(tmp_path, monkeypatch):
    from test_synthesis_recovery import _interrupted_feedback
    store, cid, sid, before, model, done, sibling = _interrupted_feedback(
        tmp_path, monkeypatch, planned=True, replace_fault=False)
    outcome = store.outcome_store
    # Classification uses the pre-truncation category. The persisted 80 spaces
    # do not expose its suffix; the canonical ordinary helper allows the
    # genuinely possible classification instead of guessing from the prefix.
    receipt = {"execution_id": "exec_000000000000abcd",
               "capability": "custom.synthetic", "verified": True,
               "outcome": {"success": True, "failure_category": " "*80 + "unauthorized"}}
    first = outcome.ingest_receipt(receipt, conversation_id=sibling["conversation_id"],
                                   task_class="first")
    second = outcome.ingest_receipt(receipt, conversation_id=sibling["conversation_id"],
                                    task_class="second")
    assert first["ingested"] and second["ingested"]
    assert first["entry"]["failure_category"] == " "*80
    assert first["entry"]["failure_class"] == feedback.FAILURE_CLASS_UNAUTHORIZED
    assert first["entry"]["counts_toward_reliability"] is False
    assert first["entry"]["entry_id"] != second["entry"]["entry_id"]
    original = json.loads(outcome.path.read_text())["entries"]
    replay = _execute(ConversationStore(store.root), cid, sid, before, model,
                      execution_id=SYNTHESIS_ADMISSION_ID)
    assert replay["outcome_feedback_status"] == "recorded" and not replay["executed"]
    assert replay["receipt"] == done["receipt"] and len(model.calls) == 1
    assert json.loads(outcome.path.read_text())["entries"][:-1] == original
