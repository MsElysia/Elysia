"""Single-model coverage of approved phrases and plain saved values."""
import pytest

from test_intelligence_coordinator import rig
from test_approved_phrase_variants import QUESTION, ALIAS, VALUE, payload
from test_review_phrase_coverage import save, RED
from test_ordinary_phrase_coverage import ask, abstained


@pytest.mark.parametrize("label", ["The boathouse door color is ", "BOATHOUSE DOOR COLOR: ",
                                   "Boathouse door color = ", "Boathouse door color are "])
@pytest.mark.parametrize("index", [0, 1])
def test_partial_either_way(rig, label, index):
    ids = [save(rig, VALUE, [ALIAS]), rig.save(label + RED)]
    response = ask(rig, [ids[index]], QUESTION, (VALUE, RED)[index])
    assert len(response.json["evidence_supplied"]) == 2
    assert "review_peer_ids" not in str(rig.calls)
    abstained(rig, response)


def test_both_allowed_without_transferring_approval(rig):
    ids = [save(rig, VALUE, [ALIAS]), rig.save("Boathouse door color is " + RED)]
    response = ask(rig, ids, QUESTION, VALUE + " " + RED)
    assert {row["source_id"] for row in response.json["answer_sources"]} == set(ids)
    plain, = [r for r in response.json["evidence_supplied"] if r["source_id"] == ids[1]]
    assert "recall_reasons" not in plain and "review_peer_ids" not in response.text


def test_plain_label_beyond_prompt(rig):
    first = save(rig, VALUE, [ALIAS])
    labels = {rig.save("Boathouse door color is " + color) for color in
              (RED, "Yellow ochre.", "Charcoal grey.", "Midnight blue.")}

    def cite_prompt(n):
        rows = rig.calls[-1][1]["context_bundle"]["evidence"]
        assert len(rows) == 4
        assert {r["source_id"] for r in rows} < labels | {first}
        rig.replies[0]["citations"] = [{"source_id": r["source_id"], "revision": 1} for r in rows]

    rig.hook = cite_prompt
    response = ask(rig, [first])
    abstained(rig, response)


def test_mention_is_not_a_value(rig):
    first = save(rig, VALUE, [ALIAS])
    rig.save("Boathouse door color chart is archived.")
    assert ask(rig, [first]).json["kind"] == "generated_local_model"


def test_explicit_project_excludes_unscoped_label(rig):
    response = rig.client.post("/api/restricted/v1/facts", headers=rig.headers,
                               json=payload(project="paloma"))
    first = response.json["fact"]["fact_id"]
    rig.save("Boathouse door color is " + RED)
    assert ask(rig, [first], "Which boathouse door color for project paloma?").json[
        "kind"] == "generated_local_model"
    assert RED not in str(rig.calls)


def test_approval_arriving_after_plain_citation(rig):
    plain = rig.save("Boathouse door color is " + RED)
    rig.hook = lambda n: save(rig, VALUE, [ALIAS])
    abstained(rig, ask(rig, [plain], answer=RED))


def test_label_arriving_at_append(rig, monkeypatch):
    first = save(rig, VALUE, [ALIAS])
    store = type(rig.panel._conversation_store())
    append = store.append_message

    def before_commit(self, cid, **kwargs):
        if kwargs["role"] == "assistant":
            rig.save("Boathouse door color is " + RED)
        return append(self, cid, **kwargs)

    monkeypatch.setattr(store, "append_message", before_commit)
    response = ask(rig, [first])
    assert response.status_code == 503 and response.json["reply"] is None
    saved = rig.reopen()._conversation_store().get(response.json["conversation_id"])
    assert not any(m["role"] == "assistant" for m in saved["messages"])


def test_late_duplicate_must_not_hide_plain_citation(rig):
    statement = "Boathouse door color is " + RED
    plain = rig.save(statement)
    rig.hook = lambda n: (save(rig, statement, [ALIAS]), save(rig, VALUE, [ALIAS]))
    abstained(rig, ask(rig, [plain], answer=RED))
