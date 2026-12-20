"""Ordinary chat coverage for already-retrieved labeled and approved facts."""
import pytest

from test_intelligence_coordinator import rig
from test_approved_phrase_variants import QUESTION
from test_review_phrase_coverage import ALIAS, DIRECT, RED, VALUE, save
from test_ordinary_phrase_coverage import ask, abstained


PLAIN = "The boathouse door color is " + RED


@pytest.mark.parametrize("question", [DIRECT, QUESTION])
@pytest.mark.parametrize("cite_plain", [False, True])
def test_either_partial_citation_is_withheld(rig, question, cite_plain):
    tagged = save(rig, VALUE, [ALIAS])
    plain = rig.save(PLAIN)
    response = ask(rig, [plain if cite_plain else tagged], question, RED if cite_plain else VALUE)
    assert {r["source_id"] for r in response.json["evidence_supplied"]} == {plain, tagged}
    abstained(rig, response)
    assert "review_peer_ids" not in str(rig.calls)


def test_complete_citations_do_not_transfer_approval(rig):
    tagged = save(rig, VALUE, [ALIAS])
    plain = rig.save(PLAIN)
    response = ask(rig, [tagged, plain], answer=f"{VALUE} {RED}")
    assert response.json["kind"] == "generated_local_model"
    assert {s["source_id"] for s in response.json["answer_sources"]} == {tagged, plain}
    row, = [r for r in response.json["evidence_supplied"] if r["source_id"] == plain]
    assert "recall_reasons" not in row and "review_peer_ids" not in response.text


def test_omitted_fifth_approval_still_covers_plain_label(rig):
    ids = [rig.save("Boathouse door color: " + color) for color in
           (RED + " North side pier timber matte finish sample.",
            "Charcoal grey. South bay window stone gloss test panel.",
            "Midnight blue. West wall siding metal satin brush coat.",
            "Yellow ochre. East gate rail enamel swatch board trim.")]
    tagged = save(rig, VALUE, [ALIAS])
    response = ask(rig, ids, answer=RED)
    assert {r["source_id"] for r in response.json["evidence_supplied"]} == set(ids)
    assert tagged not in response.text
    abstained(rig, response)


def test_distinct_opening_label_does_not_force_joint_citation(rig):
    first = save(rig, VALUE, [ALIAS])
    rig.save("Boathouse door color chart is archived.")
    response = ask(rig, [first])
    assert len(response.json["evidence_supplied"]) == 2
    assert response.json["kind"] == "generated_local_model"


def test_duplicate_approval_can_cover_plain_label(rig):
    aliases = {save(rig, VALUE, [alias]): alias for alias in (ALIAS, "boathouse door")}
    rig.save(aliases[max(aliases)] + ": " + RED)
    abstained(rig, ask(rig, [min(aliases)]))


@pytest.mark.parametrize("late_plain", [False, True])
def test_mixed_pair_added_at_commit_is_withheld(rig, monkeypatch, late_plain):
    first = save(rig, VALUE, [ALIAS]) if late_plain else rig.save(PLAIN)
    store = type(rig.panel._conversation_store())
    append = store.append_message

    def before_commit(self, cid, **kwargs):
        if kwargs["role"] == "assistant":
            if late_plain:
                rig.save(PLAIN)
            else:
                save(rig, VALUE, [ALIAS])
        return append(self, cid, **kwargs)

    monkeypatch.setattr(store, "append_message", before_commit)
    response = ask(rig, [first], answer=VALUE if late_plain else RED)
    assert response.status_code == 503 and response.json["reply"] is None
    saved = rig.reopen()._conversation_store().get(response.json["conversation_id"])
    assert not any(m["role"] == "assistant" for m in saved["messages"])


def test_new_tagged_duplicate_cannot_displace_plain_citation(rig):
    plain = rig.save(PLAIN)

    def insert(n):
        save(rig, PLAIN, [ALIAS])
        save(rig, VALUE, [ALIAS])

    rig.hook = insert
    abstained(rig, ask(rig, [plain], answer=RED))
