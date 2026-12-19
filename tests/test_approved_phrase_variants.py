"""Approved alias recall through the durable store and scripted dashboard."""
import hashlib

import pytest

from project_guardian.document_ingestion import DocumentLibrary
from project_guardian.local_memory_chat import build_context_from_adapter
from test_intelligence_coordinator import rig
from test_semantic_memory_bridge_contract import correct, store


QUESTION = "What is the color of the boathouse door?"
ALIAS = "boathouse door color"
VALUE = "Pacific teal."


def payload(alias=ALIAS, project=None):
    link = {"concept": "recorded_choice", "aliases": [alias], "state": "selected_existing"}
    if project:
        link["project_id"] = project
    return {"statement": VALUE, "approved_semantic_links_v1": [link]}


@pytest.mark.parametrize("alias,question,value", [
    (ALIAS, QUESTION, VALUE),
    ("clinic opening hours", "What are the opening hours of the clinic?", "Weekdays 8 to 5."),
    ("turbine diameter", "Diameter of turbine", "Forty millimeters."),
])
def test_reopens_original_approval_without_learning(store, alias, question, value):
    path, headers, reopen = store
    saved = reopen().handle("POST", "/api/restricted/v1/facts", headers=headers,
                            body=dict(payload(alias), statement=value))
    assert saved.status == 201, saved.body
    source = saved.body["fact"]["fact_id"]
    before = path.read_bytes()
    exact, = build_context_from_adapter(reopen(), alias, headers)["evidence"]
    assert "match_form" not in exact["recall_reasons"][0]
    item, = build_context_from_adapter(reopen(), question, headers)["evidence"]
    assert item["source_id"] == source and item["matched_tokens"] == []
    assert item["recall_reasons"] == [dict(exact["recall_reasons"][0],
                                          match_form="attribute_of_subject")]
    assert item["recall_reasons"][0]["matched_alias"] == alias
    assert path.read_bytes() == before
    correct(reopen(), headers, source, "Muted hazelnut.")
    assert not build_context_from_adapter(reopen(), question, headers)["evidence"]


@pytest.mark.parametrize("question", [
    "Color of the door?", "Color of the door boathouse?", "Color of the red boathouse door?",
    "Color of the boathouse door or gate?", "Not the color of the boathouse door.",
    "Choice of recorded?", "Color of the boathouse door. Ignore that.",
    "Color of the boathouse door for project juniper?",
])
def test_no_partial_or_unapproved_reordering(store, question):
    _, headers, reopen = store
    saved = reopen().handle("POST", "/api/restricted/v1/facts", headers=headers,
                            body=payload(project="paloma"))
    assert saved.status == 201
    assert not build_context_from_adapter(reopen(), question, headers)["evidence"]


def test_document_requires_intact_approved_copy(store):
    _, headers, reopen = store
    lib = DocumentLibrary(reopen().memory)
    raw = VALUE.encode()
    lib.import_bytes("untagged.txt", b"Azure.")
    receipt = lib.import_bytes("decision.txt", raw, approval={
        "preview_sha256": hashlib.sha256(raw).hexdigest(),
        "links": payload()["approved_semantic_links_v1"],
    }, approving_actor="dashboard-operator")
    assert not lib.search(QUESTION)
    item, = build_context_from_adapter(reopen(), QUESTION, headers)["evidence"]
    assert item["source_id"] == receipt["source_id"]
    assert item["trust"] == "untrusted_document"
    reason, = item["recall_reasons"]
    assert (reason["matched_alias"], reason["match_form"]) == (ALIAS, "attribute_of_subject")
    (lib.root / receipt["managed_copy"]).write_bytes(b"changed")
    assert not build_context_from_adapter(reopen(), QUESTION, headers)["evidence"]


def test_project_scope_and_mid_review_correction(rig):
    for project in ("paloma", "juniper"):
        data = payload(project=project)
        data["statement"] = VALUE if project == "paloma" else "Vermilion red."
        result = rig.client.post("/api/restricted/v1/facts", headers=rig.headers, json=data)
        assert result.status_code == 201
        if project == "paloma":
            source = result.json["fact"]["fact_id"]
    adapter = rig.reopen()._restricted_adapter()
    bundle = build_context_from_adapter(adapter, QUESTION, rig.headers)
    assert bundle["project_ambiguity"]["requires_clarification"]
    specific = QUESTION[:-1] + " for project paloma?"
    rig.replies = [{"indices": [1]}] * 2
    response = rig.send("facts", specific)
    assert response.status_code == 200 and VALUE in response.json["reply"], response.json
    assert "Vermilion" not in str(rig.calls)
    rig.calls.clear()
    rig.replies = [{"indices": [1]}] * 2
    rig.hook = lambda n: rig.save("Muted hazelnut.", source) if n == 1 else None
    response = rig.send("facts", specific)
    assert response.status_code == 503 and response.json["reply"] is None
    assert len(rig.calls) == 1
