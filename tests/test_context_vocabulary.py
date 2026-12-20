"""Source retention, false positives, and negative controls for local expansion."""
import pytest

from test_semantic_memory_bridge_contract import store, teach, correct, select
from test_intelligence_coordinator import rig
from project_guardian.document_ingestion import DocumentLibrary
from project_guardian.local_memory_chat import build_context_from_adapter
from project_guardian.context_vocabulary import expansion_terms, related_match


@pytest.mark.parametrize("query,statement", [
    ("What was the freight price?", "Shipping cost is eleven dollars."),
    ("Which supplier did we choose?", "Selected vendor is Willow."),
    ("When is my invoice due?", "Bill deadline is Thursday."),
    ("Where is the meeting location?", "Conference venue is North Hall."),
    ("Which coating did we select?", "Chose a satin finish."),
    ("How much is the car repair?", "Automobile fix is pending."),
])
def test_no_literal_overlap_required(store, query, statement):
    _, headers, reopen = store
    source = teach(reopen(), headers, statement)
    bundle = select(store, reopen(), query, {source}, "transfer")
    row, = bundle["evidence"]
    assert row["source_id"] == source and len(row["related_terms"]) >= 2
    assert not row["matched_tokens"] and "recall_reasons" not in row
    assert row["highlights"][0]["text"] == statement


@pytest.mark.parametrize("query,statement", [
    ("Which coating did we decide on?", "They decided to finish the report."),
    ("Which coating did we decide on?", "Selected a chair. Deck finish is amber."),
    ("Which coating did we decide on?", "A runner selected the finish line."),
    ("Doctor visit", "Physician arrived."),
    ("Doctor doctor", "Physician arrived."),
    ("Freight price 22", "Shipping cost 21."),
    ("Project Marigold freight price", "Marigold shipping cost."),
    ("Aurora freight price", "Juniper shipping cost."),
    ("Doctor visit", "Physician " + "later " * 50 + "appointment."),
])
def test_no_weak_relations(query, statement):
    assert not related_match(expansion_terms(query), statement)


def test_revision_change_removes_match(store):
    _, headers, reopen = store
    source = teach(reopen(), headers, "Shipping cost is eleven dollars.")
    assert build_context_from_adapter(reopen(), "Freight price?", headers)["evidence"]
    correct(reopen(), headers, source, "Delivery schedule pending.")
    assert not build_context_from_adapter(reopen(), "Freight price?", headers)["evidence"]


def test_document_original_and_ordinary_search(store):
    _, headers, reopen = store
    lib = DocumentLibrary(reopen().memory)
    receipt = lib.import_bytes("note.txt", b"Bill deadline is Thursday.")
    assert lib.search("invoice due") == []
    row, = build_context_from_adapter(reopen(), "invoice due", headers)["evidence"]
    assert row["trust"] == "untrusted_document"
    assert row["source_id"] == receipt["source_id"] and "recall_reasons" not in row
    (lib.root / receipt["managed_copy"]).write_bytes(b"Replaced original")
    assert not build_context_from_adapter(reopen(), "invoice due", headers)["evidence"]


def test_named_subject_preserves_disagreements_and_comparisons(store):
    _, headers, reopen = store
    statements = ["Aurora meeting venue is Union Hall.", "Aurora meeting venue was Cedar Hall.",
                  "Lantern meeting venue is City Hall."]
    ids = [teach(reopen(), headers, s) for s in statements]
    for question, expected in [
        ("What is the Aurora meeting venue?", ids[:2]),
        ("What is the meeting venue?", ids),
        ("Compare Aurora and Lantern meeting venues", ids),
    ]:
        rows = build_context_from_adapter(reopen(), question, headers)["evidence"]
        assert {r["source_id"] for r in rows} == set(expected)
        assert not any("project_id" in r for r in rows)


def test_coordinator_rechecks_related_records(rig):
    rig.save("Shipping cost is eleven dollars.")
    rig.replies = [{"indices": [1]}]
    rig.hook = lambda n: rig.save("Delivery cost is twelve dollars.")
    response = rig.send("facts", "Freight price?")
    assert response.status_code == 503 and response.json["reply"] is None
    assert len(rig.calls) == 1


def test_generic_and_cross_referenced_claims_are_not_competing_names(store):
    _, headers, reopen = store
    statements = ["Aurora deck finish is oil.", "The deck finish is acrylic.",
                  "Previous deck finish was lacquer.", "Juniper deck finish is unlike Aurora."]
    sources = {teach(reopen(), headers, text) for text in statements}
    bundle = build_context_from_adapter(reopen(), "What is the Aurora deck finish?", headers)
    assert {r["source_id"] for r in bundle["evidence"]} == sources
