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
from project_guardian.conversation_continuity import ConversationStore, _json_write_text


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
        assert journal.read_text() == _json_write_text(original)
        result = _execute(ConversationStore(store.root), cid, sid, before, None,
                          execution_id=SYNTHESIS_ADMISSION_ID)
        assert result["outcome_feedback_status"] == "recorded"
        original["feedback_proof"]["prefix_count"] = True
        journal.write_text(_json_write_text(original), encoding="utf-8")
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


def _damage_proof(marker, raw, outcome_path, damage):
    from datetime import datetime, timedelta
    proof = marker["feedback_proof"]
    if damage == "bool":
        proof["prefix_count"] = True
    elif damage == "zero":
        proof["prefix_count"] = 0
    elif damage == "extra":
        proof["unrecognized"] = True
    elif damage == "missing-field":
        del proof["prefix_sha256"]
    elif damage == "invalid-time":
        proof["observed_updated_utc"] = "not-a-time"
    elif damage == "wrong-prefix":
        proof["prefix_sha256"] = "0"*64
    elif damage == "missing-proof":
        del marker["feedback_proof"]
    elif damage == "null-proof":
        marker["feedback_proof"] = None
    elif damage == "before-store":
        proof["observed_updated_utc"] = (
            datetime.fromisoformat(raw["created_utc"]) - timedelta(days=1)).isoformat()
    elif damage == "before-prefix":
        latest = max(datetime.fromisoformat(row["created_utc"])
                     for row in raw["entries"][:proof["prefix_count"]])
        proof["observed_updated_utc"] = (latest - timedelta(microseconds=1)).isoformat()
    elif damage == "future":
        proof["observed_updated_utc"] = (
            datetime.fromisoformat(raw["updated_utc"]) + timedelta(days=1)).isoformat()
    elif damage == "snapshot-stamp":
        # Same instant but not the exact captured writer timestamp.
        assert proof["observed_updated_utc"].endswith("Z")
        proof["observed_updated_utc"] = proof["observed_updated_utc"].replace("Z", "+00:00")
    elif damage == "target-in-prefix":
        # Even internally consistent hashes cannot certify a prefix which
        # already contains the receipt that was absent at capture.
        proof["prefix_count"] = len(raw["entries"])
        proof["prefix_sha256"] = feedback._outcome_prefix_digest(
            outcome_path.resolve(), raw, proof["prefix_count"])
        proof["observed_updated_utc"] = raw["updated_utc"]
    else:
        assert damage is None


_PROOF_DAMAGE = [None, "bool", "zero", "extra", "missing-field", "invalid-time",
                 "wrong-prefix", "missing-proof", "null-proof",
                 "before-store", "before-prefix", "future", "snapshot-stamp"]
_PROOF_CASES = [(retained, damage) for retained in (False, True) for damage in _PROOF_DAMAGE]
_PROOF_CASES += [(True, "target-in-prefix")]


def _assert_proof_replay(replay, done, call_count, store, eid, journal, root, stable, retained, damage):
    assert replay["receipt"] == done["receipt"] and replay["idempotent"]
    assert not replay["executed"] and not replay["advanced"] and call_count == 1
    count = len(store.read_receipt_entries(eid))
    if damage is not None:
        assert (replay["outcome_feedback_status"], count, journal.exists(), manifest(root) == stable) == (
            "unavailable", int(retained), True, True)
    else:
        assert replay["outcome_feedback_status"] == "recorded" and count == 1
        assert journal.exists() is retained
        if retained:
            assert manifest(root) == stable


@pytest.mark.parametrize("retained,damage", _PROOF_CASES)
def test_full_writer_proof_direct(tmp_path, monkeypatch, retained, damage):
    from test_synthesis_recovery import _interrupted_feedback
    store, cid, sid, before, model, done, _ = _interrupted_feedback(
        tmp_path, monkeypatch, planned=True, replace_fault=False)
    journal = _synthesis_journal(store, cid)
    marker = json.loads(journal.read_text())
    assert journal.read_text() == _json_write_text(marker)
    if retained:
        first = _execute(ConversationStore(store.root), cid, sid, before, model,
                         execution_id=SYNTHESIS_ADMISSION_ID)
        assert first["outcome_feedback_status"] == "recorded" and not journal.exists()
    outcome = store.outcome_store.path
    _damage_proof(marker, json.loads(outcome.read_text()), outcome, damage)
    journal.write_text(_json_write_text(marker), encoding="utf-8")
    stable = manifest(tmp_path)
    replay = _execute(ConversationStore(store.root), cid, sid, before, model,
                      execution_id=SYNTHESIS_ADMISSION_ID)
    _assert_proof_replay(replay, done, len(model.calls), store.outcome_store,
                         SYNTHESIS_ADMISSION_ID, journal, tmp_path, stable, retained, damage)


@pytest.mark.parametrize("retained,damage", _PROOF_CASES)
def test_full_writer_proof_http(session, tmp_path, monkeypatch, retained, damage):
    client, replies, calls = session
    _, execute, before = _prepare(client)
    eid = "exec_000000000000f001"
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
    marker = json.loads(journal.read_text())
    assert journal.read_text() == _json_write_text(marker)
    if retained:
        first = _request(_reload(tmp_path), execute, body)
        assert first["outcome_feedback_status"] == "recorded" and not journal.exists()
    _damage_proof(marker, json.loads(outcome.read_text()), outcome, damage)
    journal.write_text(_json_write_text(marker), encoding="utf-8")
    client = _reload(tmp_path)
    stable = manifest(tmp_path)
    replay = _request(client, execute, body)
    _assert_proof_replay(replay, done, len(calls),
                         feedback.OutcomeFeedbackStore(outcome.parent, initialize=False),
                         eid, journal, tmp_path, stable, retained, damage)


@pytest.mark.parametrize("retained", [False, True])
def test_proof_prefix_survives_multiple_healthy_appends(tmp_path, monkeypatch, retained):
    from test_synthesis_recovery import _interrupted_feedback
    store, cid, sid, before, model, done, sibling = _interrupted_feedback(
        tmp_path, monkeypatch, planned=True, replace_fault=False)
    journal = _synthesis_journal(store, cid)
    marker = journal.read_bytes()
    if retained:
        first = _execute(ConversationStore(store.root), cid, sid, before, model,
                         execution_id=SYNTHESIS_ADMISSION_ID)
        assert first["outcome_feedback_status"] == "recorded" and not journal.exists()
        journal.write_bytes(marker)
    for i in range(2):
        assert store.outcome_store.ingest_receipt({
            "execution_id": f"exec_{0xabcde+i:016x}", "capability": "custom.synthetic",
            "verified": False, "outcome": {"success": False}},
            conversation_id=sibling["conversation_id"])["ingested"]
    stable = manifest(tmp_path)
    replay = _execute(ConversationStore(store.root), cid, sid, before, model,
                      execution_id=SYNTHESIS_ADMISSION_ID)
    _assert_proof_replay(replay, done, len(model.calls), store.outcome_store,
                         SYNTHESIS_ADMISSION_ID, journal, tmp_path, stable, retained, None)


@pytest.mark.parametrize("damaged", [False, True])
def test_resumed_temp_credit_cannot_predate_capture(tmp_path, monkeypatch, damaged):
    """A real earlier ordinary append makes capture later than receipt creation."""
    from datetime import datetime, timedelta
    from project_guardian import conversation_continuity as continuity
    store, cid, _, sid, before, sibling = _prepared(tmp_path, planned=True)
    outcome = store.outcome_store.path
    capture = feedback.OutcomeFeedbackStore.capture_synthesis_feedback_proof
    replace = continuity.os.replace
    captured = False

    def capture_after_competing_append(self, **kwargs):
        nonlocal captured
        # Explicit synthetic clock: receipt creation precedes capture, and the
        # ordinary writer actually appends a valid observation in that gap.
        stamp = (datetime.fromisoformat(kwargs["receipt"]["created_utc"])
                 + timedelta(seconds=2)).isoformat().replace("+00:00", "Z")
        monkeypatch.setattr(feedback, "_utc_now", lambda: stamp)
        assert self.ingest_receipt({
            "execution_id": "exec_000000000000abcd", "capability": "custom.synthetic",
            "verified": False, "outcome": {"success": False}},
            conversation_id=sibling["conversation_id"])["ingested"]
        proof = capture(self, **kwargs)
        captured = True
        return proof

    def fail_replace(src, dst):
        if captured and Path(dst) == outcome:
            raise OSError("synthetic outcome replace interruption")
        return replace(src, dst)

    model = ScriptedModel(_valid_draft())
    with monkeypatch.context() as m:
        m.setattr(feedback.OutcomeFeedbackStore, "capture_synthesis_feedback_proof", capture_after_competing_append)
        m.setattr(continuity.os, "replace", fail_replace)
        done = _execute(store, cid, sid, before, model, execution_id=SYNTHESIS_ADMISSION_ID)
    assert done["verified"] and done["outcome_feedback_status"] == "pending"
    journal = _synthesis_journal(store, cid)
    marker = json.loads(journal.read_text())
    temporary = outcome.with_suffix(".json.tmp")
    pending = json.loads(temporary.read_text())
    proof_time = marker["feedback_proof"]["observed_updated_utc"]
    assert datetime.fromisoformat(done["receipt"]["created_utc"]) < datetime.fromisoformat(proof_time)
    assert pending["entries"][-1]["created_utc"] == proof_time
    if damaged:
        pending["entries"][-1]["created_utc"] = done["receipt"]["created_utc"]
        temporary.write_text(json.dumps(pending, indent=2, ensure_ascii=True)+"\n", encoding="utf-8")
    stable = manifest(tmp_path)
    replay = _execute(ConversationStore(store.root), cid, sid, before, model,
                      execution_id=SYNTHESIS_ADMISSION_ID)
    _assert_proof_replay(replay, done, len(model.calls), store.outcome_store,
                         SYNTHESIS_ADMISSION_ID, journal, tmp_path, stable, False,
                         "pending-before-capture" if damaged else None)
