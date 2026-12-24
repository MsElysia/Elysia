"""Manual, paired plan review with real disposable conversations, no providers."""
from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace

import pytest

from project_guardian import local_plan_review as reviews
from project_guardian.capability_composition import validate_proposed_plan
from project_guardian.conversation_continuity import ConversationStore
from test_plan_review_previews import MARKER, proposed


def _reply(batch, role, **advice):
    envelope = json.loads(batch[role].splitlines()[-1])
    if advice:
        envelope["advice"] = advice
    return json.dumps(envelope)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("unexpected network"))
    store = ConversationStore(tmp_path / "conversations")
    plan = proposed()
    constraints = ["Exclude freight."]
    valid = validate_proposed_plan(plan, [], constraints=constraints)
    cid = store.create(objective=MARKER, constraints=constraints)["conversation_id"]
    exchange = reviews.OfflinePlanExchange()

    def observe():
        with store._lock:
            return store._observe_plan_review_unlocked(cid)

    record, checkpoint = observe()
    batch = exchange.prepare(plan, valid, record, checkpoint)
    first = _reply(batch, "sequencing", decision="check", step=2, reason="prerequisites")
    second = _reply(batch, "verification", decision="check", operation="sum amounts", check="recalculate")
    return SimpleNamespace(store=store, cid=cid, plan=plan, valid=valid, observe=observe, batch=batch,
                           exchange=exchange, first=first, second=second,
                           receive=lambda: exchange.receive(batch["batch_id"], first, second, *observe()))


def test_two_independent_closed_views_and_one_host_advisory(rig):
    batch = rig.batch
    ids = [json.loads(text)["request_id"] for text in (rig.first, rig.second)]
    assert len({batch["batch_id"], *ids}) == 3
    assert set(batch) == {"batch_id", "sequencing", "verification"}
    for value in (MARKER, rig.cid, "Exclude freight", "local.documents.search", "source_id"):
        assert value not in str(batch)
    for role in ("sequencing", "verification"):
        assert batch["batch_id"] not in batch[role] and len(batch[role].encode()) <= 4096
    assert ids[1] not in batch["sequencing"] and ids[0] not in batch["verification"]
    assert '"requires"' in batch["sequencing"] and '"requires"' not in batch["verification"]
    before = rig.observe()
    advice = rig.receive()
    assert set(advice) == {"sequencing", "verification"}
    assert "Required steps: 1" in advice["sequencing"]["advice"]
    assert "Step 3 (sum amounts)" in advice["verification"]["advice"]
    assert rig.observe() == before
    assert all(v not in str(advice) for v in (*ids, batch["batch_id"], MARKER))
    with pytest.raises(reviews.PlanReviewStale):
        rig.receive()


def test_defer_and_new_preview_supersedes_the_old_pair(rig):
    pair = rig.exchange.prepare(rig.plan, rig.valid, *rig.observe())
    with pytest.raises(reviews.PlanReviewStale):
        rig.receive()
    first, second = (_reply(pair, role) for role in ("sequencing", "verification"))
    assert rig.exchange.receive(pair["batch_id"], first, second, *rig.observe()) == {
        "sequencing": {"status": "deferred"}, "verification": {"status": "deferred"}}


@pytest.mark.parametrize("damage", [
    lambda r: (r.second, r.first),
    lambda r: (r.first, r.first),
    lambda r: (r.first, r.second.replace("recalculate", MARKER)),
    lambda r: (r.first, r.second.replace("sum amounts", "find evidence")),
    lambda r: (r.first, r.second.replace('"advice":', '"authorization_granted":true, "advice":')),
    lambda r: (r.first, r.second.replace('"check":', '"check":null,"check":')),
    lambda r: (r.first, r.second.replace('"request_id":', '"request_id":null,"request_id":')),
    lambda r: (r.first, json.dumps(dict(json.loads(r.second), request_id="a" * 32))),
    lambda r: (r.first, r.second + " " * 768),
    lambda r: (r.first, None),
    lambda r: (r.first.replace('"step": 2', '"step": true'), r.second),
    lambda r: (r.first.replace('"step": 2', '"step": 1'), r.second),
    lambda r: (r.first, _reply(r.batch, "verification", decision="defer", step=None, reason=None)),
    lambda r: (r.first, '{"secret":"' + MARKER + '"}'),
    lambda r: (r.first, "\ud800"),
])
def test_bad_pair_withheld_without_consuming_valid_first_ticket(rig, damage):
    with pytest.raises(ValueError, match="^invalid offline review reply$"):
        rig.exchange.receive(rig.batch["batch_id"], *damage(rig), *rig.observe())
    assert rig.receive()["sequencing"]["status"] == "check"


def test_stale_task_without_revision_change_and_checkpoint_metadata(rig):
    rig.store.update_task_fields(rig.cid, {"completion_condition": "Revised."})
    assert rig.observe()[0]["checkpoint_revision"] == 0
    with pytest.raises(reviews.PlanReviewStale):
        rig.receive()
    rig.store.write_checkpoint(rig.cid, reason="operator")
    record, checkpoint = rig.observe()
    pair = rig.exchange.prepare(rig.plan, rig.valid, record, checkpoint)
    first, second = (_reply(pair, role) for role in ("sequencing", "verification"))
    with pytest.raises(reviews.PlanReviewStale):
        rig.exchange.receive(pair["batch_id"], first, second, record, dict(checkpoint, reason="changed"))


def test_only_exact_task_with_validated_closed_plan(rig):
    record, _ = rig.observe()
    for change in ({"objective": "Other"}, {"constraints": []}, {"checkpoint_revision": 1},
                   {"checkpoint_revision": False}, {"conversation_id": ""}, {"constraints": [1]}):
        with pytest.raises(reviews.PlanReviewStale):
            rig.exchange.prepare(rig.plan, rig.valid, dict(record, **change), None)
    with pytest.raises(reviews.PlanReviewStale):
        rig.exchange.prepare(dict(rig.plan, objective="Other"), rig.valid, record, None)
    assert rig.exchange.prepare(rig.plan, dict(rig.valid, executable=True), record, None) is None
    rig.plan["steps"][0]["capability"] = "unknown"
    assert rig.exchange.prepare(rig.plan, rig.valid, record, None) is None


def test_reject_reply_for_different_conversation_and_typed_snapshot_change(rig):
    record, checkpoint = rig.observe()
    other = dict(record, conversation_id="conv_aaaaaaaaaaaaaaaa")
    with pytest.raises(reviews.PlanReviewStale):
        rig.exchange.receive(rig.batch["batch_id"], rig.first, rig.second, other, checkpoint)
    # A changed value can compare equal in a Python dict and still be stale.
    changed = dict(record, advancement_needs_review=0)
    assert changed == record
    with pytest.raises(reviews.PlanReviewStale):
        rig.exchange.receive(rig.batch["batch_id"], rig.first, rig.second, changed, checkpoint)
    with pytest.raises(reviews.PlanReviewStale):
        rig.receive()


def test_unknown_expired_and_evicted_batches(rig, monkeypatch):
    record, checkpoint = rig.observe()
    with pytest.raises(reviews.PlanReviewStale):
        reviews.OfflinePlanExchange().receive(rig.batch["batch_id"], rig.first, rig.second, record, checkpoint)
    for index in range(32):
        rig.exchange.prepare(rig.plan, rig.valid, dict(record, conversation_id=f"conv_{index:016x}"), None)
    with pytest.raises(reviews.PlanReviewStale):
        rig.receive()
    monkeypatch.setattr(reviews, "monotonic", lambda: 30)
    batch = rig.exchange.prepare(rig.plan, rig.valid, record, checkpoint)
    monkeypatch.setattr(reviews, "monotonic", lambda: 930)
    with pytest.raises(reviews.PlanReviewStale):
        rig.exchange.receive(batch["batch_id"], _reply(batch, "sequencing"), _reply(batch, "verification"),
                             record, checkpoint)


def test_concurrent_redemption_is_atomic(rig):
    record, checkpoint = rig.observe()
    def redeem(_):
        try:
            rig.exchange.receive(rig.batch["batch_id"], rig.first, rig.second, record, checkpoint)
            return True
        except reviews.PlanReviewStale:
            return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(redeem, range(16))) == 1


def test_newer_reservation_wins_even_when_older_finishes_last(rig):
    record, checkpoint = rig.observe()
    older = rig.exchange.begin(record, checkpoint)
    newer = rig.exchange.begin(record, checkpoint)
    ready = rig.exchange.prepare(rig.plan, rig.valid, record, checkpoint, reservation=newer)
    with pytest.raises(reviews.PlanReviewStale):
        rig.exchange.prepare(rig.plan, rig.valid, record, checkpoint, reservation=older)
    assert rig.exchange.receive(ready["batch_id"], _reply(ready, "sequencing"),
                                _reply(ready, "verification"), record, checkpoint) == {
        "sequencing": {"status": "deferred"}, "verification": {"status": "deferred"}}


def test_committed_but_task_mismatched_checkpoint_is_not_admitted(rig):
    from project_guardian.conversation_continuity import _checkpoint_content_sha256
    rig.store.write_checkpoint(rig.cid, reason="operator")
    record, checkpoint = rig.observe()
    for key, value in (("objective", "Other"), ("constraints", ["Other"]),
                       ("completion_condition", "Other"), ("task_steps", [None])):
        bad = dict(checkpoint, **{key: value})
        bad["content_sha256"] = _checkpoint_content_sha256(bad)
        with pytest.raises(reviews.PlanReviewStale):
            rig.exchange.begin(record, bad)
    assert rig.exchange.prepare(rig.plan, rig.valid, record, checkpoint)


@pytest.mark.parametrize("rows", [[None],[42],[{"step_id":"bad","description":"fixture","status":"pending","order":0}],
    [{"step_id":"step_123456789abc","description":"fixture","status":"pending","order":0,
      "planned_capability":"local.documents.search","prerequisite_step_ids":["step_999999999999"]}]])
def test_direct_snapshot_admits_neither_matching_corrupt_record_nor_checkpoint(rig, rows):
    from project_guardian.conversation_continuity import _checkpoint_content_sha256
    rig.store.write_checkpoint(rig.cid, reason="operator")
    record, checkpoint = rig.observe()
    bad_record = {**record,"task_steps":rows}
    bad_checkpoint = {**checkpoint,"task_steps":rows}
    bad_checkpoint["content_sha256"] = _checkpoint_content_sha256(bad_checkpoint)
    with pytest.raises(reviews.PlanReviewStale):
        rig.exchange.begin(bad_record,bad_checkpoint)
    with pytest.raises(reviews.PlanReviewStale):
        rig.exchange.prepare(rig.plan,rig.valid,bad_record,bad_checkpoint)
    with pytest.raises(reviews.PlanReviewStale):
        rig.exchange.receive(rig.batch["batch_id"],rig.first,rig.second,bad_record,bad_checkpoint)
