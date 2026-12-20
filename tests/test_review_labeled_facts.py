"""Mixed approved aliases and plain labeled facts, with scripted local workers."""
from types import SimpleNamespace

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian import restricted_runtime_adapter as runtime
from test_intelligence_coordinator import rig
from test_approved_phrase_variants import ALIAS, QUESTION, VALUE
from test_review_phrase_coverage import DIRECT, RED, save, withheld


@pytest.mark.parametrize("index", [1, 2])
@pytest.mark.parametrize("question,label", [
    (DIRECT, "Boathouse door color is "),
    (QUESTION, "The boathouse door color is "),
    (DIRECT, "BOATHOUSE DOOR COLOR: "),
    (QUESTION, "Boathouse door color = "),
])
def test_plain_label_and_approved_phrase_need_joint_coverage(rig, question, label, index):
    save(rig, VALUE, [ALIAS])
    rig.save(label + RED)
    rig.replies = [{"indices": [index]}] * 2
    response = rig.send("facts", question)
    assert len(rig.calls) == 2
    for _, body in rig.calls:
        assert len(body["records"]) == 2
        assert all(set(row) == {"index", "text", "revision"} for row in body["records"])
    withheld(rig, response)


def test_quote_both_without_transferring_an_approval(rig):
    approved = save(rig, VALUE, [ALIAS])
    plain = rig.save("Boathouse door color is " + RED)
    rig.replies = [{"indices": [1, 2]}] * 2
    response = rig.send("facts", QUESTION)
    assert response.status_code == 200, response.json
    assert {row["source_id"] for row in response.json["answer_sources"]} == {approved, plain}
    row, = [r for r in response.json["evidence_supplied"] if r["source_id"] == plain]
    assert "recall_reasons" not in row
    assert VALUE in response.json["reply"] and RED in response.json["reply"]
    ordinary = chat.build_context_from_adapter(rig.reopen()._restricted_adapter(), QUESTION, rig.headers)
    assert all("review_peer_ids" not in item for item in ordinary["evidence"])


@pytest.mark.parametrize("statement", [
    "Boathouse door color chart is archived.",
    "The old boathouse door color is archived.",
    "Inspect the boathouse door color before ordering.",
    "Boathouse door colorant is unavailable.",
])
def test_mention_or_different_label_is_not_an_assignment(rig, statement):
    save(rig, VALUE, [ALIAS])
    rig.save(statement)
    rig.replies = [{"indices": [1]}] * 2
    response = rig.send("facts", DIRECT)
    assert len(rig.calls[0][1]["records"]) == 2
    assert response.status_code == 200, response.json


def test_losing_duplicate_still_links_to_plain_label(rig):
    ids = {save(rig, VALUE, [alias]): alias for alias in (ALIAS, "boathouse door")}
    rig.save(ids[max(ids)] + ": " + RED)
    rig.replies = [{"indices": [1]}] * 2
    withheld(rig, rig.send("facts", DIRECT))


def test_plain_label_does_not_expand_named_project_scope(rig):
    from test_approved_phrase_variants import payload

    result = rig.client.post("/api/restricted/v1/facts", headers=rig.headers,
                             json=payload(project="paloma"))
    assert result.status_code == 201
    rig.save("Boathouse door color: " + RED)
    rig.replies = [{"indices": [1]}] * 2
    response = rig.send("facts", "Which boathouse door color for project paloma?")
    assert response.status_code == 200 and VALUE in response.json["reply"]
    assert RED not in str(rig.calls)


def test_duplicate_creating_late_label_overlap_stops_review(rig, monkeypatch):
    save(rig, VALUE, ["boathouse door"])
    rig.save("Boathouse door color is " + RED)

    def insert_duplicate(n):
        if n == 1:
            with monkeypatch.context() as patch:
                patch.setattr(runtime, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="f" * 32)))
                save(rig, VALUE, [ALIAS])

    rig.hook = insert_duplicate
    rig.replies = [{"indices": [1]}] * 2
    withheld(rig, rig.send("facts", DIRECT), 503)
    assert len(rig.calls) == 1
