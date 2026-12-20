"""Ordinary chat must account for every answer to a cited approved phrase."""
import pytest

from test_intelligence_coordinator import rig
from test_approved_phrase_variants import QUESTION
from test_review_phrase_coverage import save, RED, VALUE, DIRECT, ALIAS


def ask(rig, ids, question=DIRECT, answer=VALUE):
    rig.replies = [{"answer": answer, "citations": [
        {"source_id": source, "revision": 1} for source in ids]}]
    response = rig.send(None, question)
    assert len(rig.calls) == 1
    assert not response.json.get("tools_executed")
    return response


def abstained(rig, response):
    assert response.status_code == 200, response.json
    assert response.json["kind"] == "memory_abstention"
    assert not response.json["answer_sources"]
    saved = rig.reopen()._conversation_store().get(response.json["conversation_id"])
    replies = [m["content"] for m in saved["messages"] if m["role"] == "assistant"]
    assert replies == [response.json["reply"]]
    assert VALUE not in replies[0] and RED not in replies[0]


@pytest.mark.parametrize("question", [DIRECT, QUESTION])
def test_only_one_of_two_cited(rig, question):
    first = save(rig, VALUE, [ALIAS])
    save(rig, RED, [ALIAS])
    abstained(rig, ask(rig, [first], question))


def test_both_cited(rig):
    ids = [save(rig, text, [ALIAS]) for text in (VALUE, RED)]
    response = ask(rig, ids, answer=f"{VALUE} {RED}")
    assert response.json["kind"] == "generated_local_model"
    assert {s["source_id"] for s in response.json["answer_sources"]} == set(ids)


def test_hidden_duplicate_overlap(rig):
    aliases = {save(rig, VALUE, [alias]): alias for alias in ("door color", "boathouse door")}
    kept, hidden = sorted(aliases)
    save(rig, RED, [aliases[hidden]])
    response = ask(rig, [kept])
    abstained(rig, response)
    assert hidden not in response.text and "review_peer_ids" not in response.text


def test_unrelated_matches_above_cap(rig):
    first = save(rig, VALUE, [ALIAS])
    for color in ("blue", "orange", "violet", "yellow", "black"):
        rig.save(f"The door is {color}.")
    assert ask(rig, [first]).json["kind"] == "generated_local_model"


def test_matching_fact_added_during_inference(rig):
    first = save(rig, VALUE, [ALIAS])
    rig.hook = lambda n: save(rig, RED, [ALIAS])
    abstained(rig, ask(rig, [first]))


def test_matching_fact_added_at_commit(rig, monkeypatch):
    first = save(rig, VALUE, [ALIAS])
    store = type(rig.panel._conversation_store())
    append = store.append_message

    def before_commit(self, cid, **kwargs):
        if kwargs["role"] == "assistant":
            save(rig, RED, [ALIAS])
        return append(self, cid, **kwargs)

    monkeypatch.setattr(store, "append_message", before_commit)
    response = ask(rig, [first])
    assert response.status_code == 503 and response.json["reply"] is None
    saved = rig.reopen()._conversation_store().get(response.json["conversation_id"])
    assert not any(m["role"] == "assistant" for m in saved["messages"])


def test_one_more_shared_answer_than_prompt_slots(rig):
    ids = sorted(save(rig, color, [ALIAS]) for color in
                 (VALUE, RED, "Yellow ochre.", "Charcoal grey.", "Midnight blue."))
    response = ask(rig, ids[:4])
    assert {row["source_id"] for row in response.json["evidence_supplied"]} == set(ids[:4])
    abstained(rig, response)


def test_distinct_matching_phrases_do_not_require_each_other(rig):
    first = save(rig, VALUE, [ALIAS, "unused alias"])
    save(rig, RED, ["walkway gate", "unused alias"])
    response = ask(rig, [first], "Which boathouse door color and walkway gate?")
    assert response.json["kind"] == "generated_local_model"
    assert len(response.json["evidence_supplied"]) == 2
