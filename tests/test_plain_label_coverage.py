"""Exact current plain-label coverage through authenticated Chat and durable history."""
import pytest

from test_intelligence_coordinator import rig
from test_ordinary_phrase_coverage import ask, abstained
from test_review_phrase_coverage import withheld, VALUE, RED

DIRECT = "What is the boathouse door color?"
ROTATED = "What is the color of the boathouse door?"
STATEMENTS = ("The boathouse door color is " + VALUE,
              "Boathouse door color: " + RED)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("selected", [0, 1])
@pytest.mark.parametrize("mode", ["ordinary", "guided"])
def test_partial_same_label_is_withheld(rig, reverse, selected, mode):
    statements = STATEMENTS[::-1] if reverse else STATEMENTS
    ids = [rig.save(text) for text in statements]
    if mode == "ordinary":
        response = ask(rig, [ids[selected]], DIRECT, statements[selected])
        assert {r["source_id"] for r in response.json["evidence_supplied"]} == set(ids)
        abstained(rig, response)
    else:
        # Both worker records have identical relevance; source id breaks ties.
        index = sorted(ids).index(ids[selected]) + 1
        rig.replies = [{"indices": [index]}] * 2
        response = rig.send("facts", DIRECT)
        assert len(rig.calls) == 2
        assert {r["text"] for r in rig.calls[0][1]["records"]} == set(statements)
        withheld(rig, response)
        assert "exact question-matched label" in response.json["error"]


@pytest.mark.parametrize("mode", ["ordinary", "guided"])
def test_rotated_complete_and_partial(rig, mode):
    ids = [rig.save(text) for text in STATEMENTS]
    if mode == "ordinary":
        abstained(rig, ask(rig, ids[:1], ROTATED, VALUE))
        rig.calls.clear()
        result = ask(rig, ids, ROTATED, VALUE + " " + RED)
    else:
        rig.replies = [{"indices": [1]}] * 2
        withheld(rig, rig.send("facts", ROTATED))
        rig.calls.clear()
        rig.replies = [{"indices": [1, 2]}] * 2
        result = rig.send("facts", ROTATED)
    assert result.status_code == 200, result.json
    assert {r["source_id"] for r in result.json["answer_sources"]} == set(ids)
    assert VALUE in result.json["reply"] and RED in result.json["reply"]
    assert all("recall_reasons" not in row for row in result.json["evidence_supplied"])
    saved = rig.reopen()._conversation_store().get(result.json["conversation_id"])
    assert saved["messages"][-1]["content"] == result.json["reply"]
    assert {r["source_id"] for r in saved["messages"][-1]["source_references"]} == set(ids)


@pytest.mark.parametrize("mode", ["ordinary", "guided"])
@pytest.mark.parametrize("other", ["none", "duplicate", "corrected", "longer", "mention", "named"])
def test_single_label_not_joined_to_other_evidence(rig, mode, other):
    first = rig.save(STATEMENTS[0])
    revision = 1
    if other == "duplicate":
        first = min(first, rig.save(STATEMENTS[0]))
    elif other == "corrected":
        rig.save(STATEMENTS[1], first)
        revision = 2
    elif other == "longer":
        rig.save("Boathouse door color chart is archived.")
    elif other == "mention":
        rig.save("Inspect the boathouse door color before ordering.")
    elif other == "named":
        rig.save("Lighthouse door color: " + RED)
    chosen_text = STATEMENTS[revision - 1]
    before = rig.path.read_bytes()
    if mode == "ordinary":
        rig.replies = [{"answer": chosen_text, "citations": [{"source_id": first, "revision": revision}]}]
        response = rig.send(None, DIRECT)
    else:
        from project_guardian.local_memory_chat import build_context_from_adapter
        bundle = build_context_from_adapter(rig.panel._restricted_adapter(), DIRECT, rig.headers,
                                            require_complete=True)
        index, = [i for i, row in enumerate(bundle["evidence"], 1) if row["source_id"] == first]
        rig.replies = [{"indices": [index]}] * 2
        response = rig.send("facts", DIRECT)
    assert response.status_code == 200, response.json
    source, = response.json["answer_sources"]
    assert source["source_id"] == first and source["revision"] == revision
    assert chosen_text in response.json["reply"]
    assert rig.path.read_bytes() == before


def test_plain_fifth_eligible_row_cannot_be_hidden(rig):
    from project_guardian.local_memory_chat import build_context_from_adapter
    ids = [rig.save("Boathouse door color: " + value) for value in
           (VALUE, RED, "Yellow ochre.", "Charcoal grey.", "Midnight blue.")]
    bundle = build_context_from_adapter(rig.panel._restricted_adapter(), DIRECT, rig.headers)
    supplied = [r["source_id"] for r in bundle["evidence"]]
    assert len(supplied) == 4 and set(supplied) < set(ids)
    abstained(rig, ask(rig, supplied, DIRECT, VALUE))


@pytest.mark.parametrize("mode", ["ordinary", "guided"])
@pytest.mark.parametrize("when", ["inference", "commit"])
def test_new_competing_fact_at_final_boundaries(rig, monkeypatch, mode, when):
    first = rig.save(STATEMENTS[0])
    inserted = []

    def insert():
        if not inserted:
            inserted.append(rig.save(STATEMENTS[1]))

    if when == "inference":
        rig.hook = lambda n: insert()
    else:
        store = type(rig.panel._conversation_store())
        append = store.append_message

        def late(self, cid, **kwargs):
            if kwargs["role"] == "assistant":
                insert()
            return append(self, cid, **kwargs)
        monkeypatch.setattr(store, "append_message", late)
    if mode == "ordinary":
        response = ask(rig, [first], DIRECT, VALUE)
        if when == "inference":
            abstained(rig, response)
        else:
            assert response.status_code == 503 and response.json["reply"] is None
    else:
        rig.replies = [{"indices": [1]}] * 2
        response = rig.send("facts", DIRECT)
        withheld(rig, response, 503)
        assert len(rig.calls) == (1 if when == "inference" else 2)
    assert len(inserted) == 1
    history = rig.reopen()._conversation_store().get(response.json["conversation_id"])["messages"]
    assert all(VALUE not in row["content"] and RED not in row["content"] for row in history)
    assert not any(row.get("source_references") for row in history if row["role"] == "assistant")


@pytest.mark.parametrize("mode", ["ordinary", "guided"])
def test_scope_separation(rig, mode):
    from test_approved_phrase_variants import payload
    first = rig.save(STATEMENTS[0])
    data = dict(payload(alias="archive inventory", project="paloma"), statement=STATEMENTS[1])
    other = rig.client.post("/api/restricted/v1/facts", headers=rig.headers, json=data)
    assert other.status_code == 201
    if mode == "ordinary":
        response = ask(rig, [first], DIRECT, VALUE)
    else:
        from project_guardian.local_memory_chat import build_context_from_adapter
        bundle = build_context_from_adapter(rig.panel._restricted_adapter(), DIRECT, rig.headers,
                                             require_complete=True)
        index, = [i for i, row in enumerate(bundle["evidence"], 1) if row["source_id"] == first]
        rig.replies = [{"indices": [index]}] * 2
        response = rig.send("facts", DIRECT)
    assert response.status_code == 200, response.json
    assert len(response.json["evidence_supplied"]) == 2
    assert [r["source_id"] for r in response.json["answer_sources"]] == [first]


def test_large_unlinked_history_avoids_ranking_except_possible_peer(monkeypatch):
    from project_guardian import local_memory_chat as chat
    from scripts.benchmark_citation_coverage import QUESTION, snapshot
    rows = snapshot(5000, "plain")
    refs = [{"source_id": rows[0]["fact_id"]}]
    real_rank = chat._rank_context
    calls = []

    def counted_rank(*args, **kwargs):
        calls.append(kwargs)
        return real_rank(*args, **kwargs)

    monkeypatch.setattr(chat, "_rank_context", counted_rank)
    chat.verify_cited_phrase_coverage(rows, QUESTION, refs, refs)
    rows[-1]["statement"] = rows[0]["statement"]
    chat.verify_cited_phrase_coverage(rows, QUESTION, refs, refs)
    rows[-1]["statement"] = "Boathouse door color chart: red."
    chat.verify_cited_phrase_coverage(rows, QUESTION, refs, refs)
    assert not calls
    rows[-1]["statement"] = "The boathouse door color: red."
    with pytest.raises(chat.ChatBoundaryError, match="matching facts together"):
        chat.verify_cited_phrase_coverage(rows, QUESTION, refs, refs)
    assert len(calls) == 1 and calls[0]["cited_ids"] == {rows[0]["fact_id"]}
    all_refs = refs + [{"source_id": rows[-1]["fact_id"]}]
    chat.verify_cited_phrase_coverage(rows, QUESTION, all_refs, all_refs)
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["ordinary", "guided"])
def test_explicit_scope_retains_only_linked_facts(rig, mode):
    from test_approved_phrase_variants import payload
    question = "Which boathouse door color for project paloma?"
    first = rig.client.post("/api/restricted/v1/facts", headers=rig.headers,
                            json=dict(payload(alias="archive inventory", project="paloma"),
                                      statement=STATEMENTS[0]))
    assert first.status_code == 201
    source = first.json["fact"]["fact_id"]
    rig.save(STATEMENTS[1])
    for name, text in [("juniper", "Boathouse door color: Blue."), ("paloma", STATEMENTS[1])]:
        resp = rig.client.post("/api/restricted/v1/facts", headers=rig.headers,
                               json=dict(payload(alias="archive inventory", project=name), statement=text))
        assert resp.status_code == 201
        if name == "paloma":
            peer = resp.json["fact"]["fact_id"]
    if mode == "ordinary":
        response = ask(rig, [source], question, VALUE)
        assert {r["source_id"] for r in response.json["evidence_supplied"]} == {source, peer}
        abstained(rig, response)
    else:
        rig.replies = [{"indices": [1]}] * 2
        response = rig.send("facts", question)
        assert len(rig.calls[0][1]["records"]) == 2
        assert {r["text"] for r in rig.calls[0][1]["records"]} == set(STATEMENTS)
        withheld(rig, response)


@pytest.mark.parametrize("mode", ["ordinary", "guided"])
def test_selected_revision_changed_during_inference(rig, mode):
    first = rig.save(STATEMENTS[0])
    rig.hook = lambda n: rig.save(STATEMENTS[1], first) if n == 1 else None
    if mode == "ordinary":
        withheld(rig, ask(rig, [first], DIRECT, VALUE), 503)
    else:
        rig.replies = [{"indices": [1]}] * 2
        withheld(rig, rig.send("facts", DIRECT), 503)
        assert len(rig.calls) == 1
    current = rig.reopen()._restricted_adapter().current_fact_snapshots(verify_primary=True)
    assert len(current) == 1 and current[0]["revision"] == 2


@pytest.mark.parametrize("mode", ["ordinary", "guided"])
def test_late_scope_drift_requires_project_clarification(rig, mode):
    from test_approved_phrase_variants import payload
    resp = rig.client.post("/api/restricted/v1/facts", headers=rig.headers,
                           json=dict(payload(alias="archive inventory", project="paloma"),
                                     statement=STATEMENTS[0]))
    assert resp.status_code == 201
    first = resp.json["fact"]["fact_id"]

    def add_project(n):
        if n == 1:
            res = rig.client.post("/api/restricted/v1/facts", headers=rig.headers,
                                  json=dict(payload(alias="archive inventory", project="juniper"),
                                            statement=STATEMENTS[1]))
            assert res.status_code == 201
    rig.hook = add_project
    if mode == "ordinary":
        abstained(rig, ask(rig, [first], DIRECT, VALUE))
    else:
        rig.replies = [{"indices": [1]}] * 2
        withheld(rig, rig.send("facts", DIRECT), 503)
        assert len(rig.calls) == 1
