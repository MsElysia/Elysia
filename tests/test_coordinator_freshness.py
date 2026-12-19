"""Use the authenticated dashboard, disposable memory and scripted local replies."""
import pytest

from test_intelligence_coordinator import A, B, rig
from project_guardian import local_memory_chat as chat


QUESTION = "List every Paloma depot door finish."
FIRST = "Paloma depot door 1 finish is green."
SECOND = "Paloma depot door 2 finish is red."


def assert_withheld(rig, response, status):
    assert response.status_code == status, response.json
    assert response.json["success"] is False and response.json["reply"] is None
    assert not response.json.get("answer_sources")
    assert FIRST not in response.text and SECOND not in response.text
    cid = response.json["conversation_id"]
    messages = rig.reopen()._conversation_store().get(cid)["messages"]
    assert not any(row["role"] == "assistant" for row in messages)


@pytest.mark.parametrize("count", [4, 5, 7])
def test_cross_check_cannot_agree_on_an_overflowing_set(rig, count):
    ids = [rig.save(f"Paloma depot door {i} finish is green.") for i in range(count)]
    before = rig.path.read_bytes()
    rig.replies = [{"indices": [1, 2, 3, 4]}] * 2
    result = rig.send("facts", QUESTION)
    assert rig.path.read_bytes() == before
    if count == 4:
        assert result.status_code == 200
        assert {r["source_id"] for r in result.json["answer_sources"]} == set(ids)
        assert [m for m, _ in rig.calls] == [A, B]
    else:
        assert_withheld(rig, result, 400)
        assert "narrow" in result.json["error"].lower()
        assert not rig.calls
        # Ordinary retrieval retains its existing best-four behavior.
        ordinary = chat.build_context_from_adapter(rig.panel._restricted_adapter(), QUESTION, rig.headers)
        assert len(ordinary["evidence"]) == 4
        assert "evidence_budget" not in ordinary


def test_cap_counts_distinct_eligible_rows_only(rig):
    for text in [FIRST, SECOND, FIRST, SECOND, FIRST, "Fictional orchid catalogue entry."]:
        rig.save(text)
    rig.replies = [{"indices": [1, 2]}] * 2
    response = rig.send("facts", QUESTION)
    assert response.status_code == 200
    assert len(response.json["answer_sources"]) == 2
    assert [len(body["records"]) for _, body in rig.calls] == [2, 2]


@pytest.mark.parametrize("stage", ["show", "first", "second", "commit"])
def test_late_matching_fact_blocks_dispatch_or_commit(rig, monkeypatch, stage):
    rig.save(FIRST)
    rig.replies = [{"indices": [1]}] * 2
    inserted = []
    def add():
        inserted.append(rig.save(SECOND))
    if stage == "show":
        wire = chat.LocalOllama._request
        def during_inventory(model, method, path, payload=None):
            if path == "/api/show" and not inserted:
                add()
            return wire(model, method, path, payload)
        monkeypatch.setattr(chat.LocalOllama, "_request", during_inventory)
    elif stage == "commit":
        store = type(rig.panel._conversation_store())
        append = store.append_message
        def before_commit(self, cid, **kwargs):
            if kwargs["role"] == "assistant" and not inserted:
                add()
            return append(self, cid, **kwargs)
        monkeypatch.setattr(store, "append_message", before_commit)
    else:
        rig.hook = lambda n: add() if n == (1 if stage == "first" else 2) else None

    response = rig.send("facts", QUESTION)
    assert len(inserted) == 1
    assert_withheld(rig, response, 503)
    assert len(rig.calls) == {"show": 0, "first": 1, "second": 2, "commit": 2}[stage]
    # A fresh attempt can see the update. Do not silently rerun the original turn.
    rig.hook = None
    rig.replies = [{"indices": [1, 2]}] * 2
    fresh = rig.send("facts", QUESTION)
    assert fresh.status_code == 200, fresh.json
    assert FIRST in fresh.json["reply"] and SECOND in fresh.json["reply"]


def test_unrelated_insert_does_not_cancel_a_valid_check(rig):
    source = rig.save(FIRST)
    rig.replies = [{"indices": [1]}] * 2
    rig.hook = lambda n: rig.save("Orchid catalogue entry.") if n == 1 else None
    response = rig.send("facts", QUESTION)
    assert response.status_code == 200, response.json
    assert [r["source_id"] for r in response.json["answer_sources"]] == [source]
    assert all("Orchid" not in str(body) for _, body in rig.calls)


def test_approved_project_becomes_ambiguous_between_workers(rig):
    def save(project, statement):
        result = rig.client.post("/api/restricted/v1/facts", headers=rig.headers, json={
            "statement": statement, "approved_semantic_links_v1": [{
                "concept": "surface_choice", "aliases": ["protective coating"],
                "project_id": project, "state": "selected_existing"}]})
        assert result.status_code == 201, result.json
    save("paloma", FIRST)
    rig.hook = lambda n: save("juniper", SECOND) if n == 1 else None
    rig.replies = [{"indices": [1]}] * 2
    response = rig.send("facts", "Which protective coating?")
    assert_withheld(rig, response, 503)
    assert len(rig.calls) == 1
    rig.hook = None
    rig.replies = [{"indices": [1]}] * 2
    specific = rig.send("facts", "Which protective coating for project paloma?")
    assert specific.status_code == 200, specific.json
    assert FIRST in specific.json["reply"] and SECOND not in specific.json["reply"]


@pytest.mark.parametrize("mode", ["facts", "draft"])
def test_final_model_configuration_change_withholds_review(rig, monkeypatch, mode):
    rig.save(FIRST)
    rig.replies = ([{"indices": [1]}] * 2 if mode == "facts" else [
        {"checks": ["Use plain language"]}, {"draft": "Fixture text."}, {"accept": True}])
    last = len(rig.replies)
    def change(n):
        if n == last:
            monkeypatch.setenv("ELYSIA_LOCAL_REVIEW_MODEL", "different:1")
    rig.hook = change
    result = rig.send(mode, QUESTION)
    assert_withheld(rig, result, 400)
    assert len(rig.calls) == last


@pytest.mark.parametrize("mode,stage", [("facts", 1), ("facts", 2), ("draft", 3)])
@pytest.mark.parametrize("digest,status", [
    ("sha256:" + "a" * 64, 400), ("bad", 503), ("d" * 64, 400)])
def test_changed_identity_only_in_worker_inventory(rig, monkeypatch, mode, stage, digest, status):
    """A later clean catalog must not erase an earlier reported change."""
    rig.save(FIRST)
    rig.replies = ([{"indices": [1]}] * 2 if mode == "facts" else [
        {"checks": ["Use plain language"]}, {"draft": "Fixture text."}, {"accept": True}])
    installed = chat.LocalOllama.installed_models
    observed = []

    def transient_catalog(worker):
        observed.append(worker)
        if len(observed) != stage:
            return installed(worker)
        original = rig.tags
        rig.tags = [original[0], {**original[1], "digest": digest}]
        try:
            return installed(worker)
        finally:
            rig.tags = original

    monkeypatch.setattr(chat.LocalOllama, "installed_models", transient_catalog)
    response = rig.send(mode, QUESTION)
    assert_withheld(rig, response, status)
    assert len(observed) == stage
    assert len(rig.calls) == stage - 1
    assert all(worker.catalog_guard is None for worker in observed)
