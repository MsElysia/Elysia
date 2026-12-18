"""Deterministic retrieval benchmark: current facts and completed documents compete.

All data fictional. No model, personal memory, files, provider or network needed.
"""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from project_guardian.document_ingestion import DocumentLibrary
from project_guardian.local_memory_chat import (
    ChatBoundaryError, EVIDENCE_BYTE_CAP, EVIDENCE_ITEM_CAP,
    build_context_from_adapter, canonical, verify_selected_fact_evidence,
)


class FakeAdapter:
    def __init__(self, facts):
        self.primary_facts = list(facts)
        # The mocked search supplies lexical candidates, not receipt authority.
        # Model the empty, already-loaded receipt store without mocking the
        # production receipt/link verifier or writing to a real memory file.
        self.memory = SimpleNamespace(
            filepath="unused-synthetic-memory.json", memory_log=[],
            load_if_needed=lambda: None,
        )

    def current_fact_snapshots(self, *, verify_primary: bool = False):
        # These synthetic rows represent an already verified primary observation,
        # not a writer cache. Never let the ranking fixture accept an unverified
        # read if the production context boundary drops its required keyword.
        assert verify_primary is True, "retrieval must verify the primary"
        if self.primary_facts is None:
            raise OSError("synthetic primary unavailable")
        return list(self.primary_facts)

    def store_identity(self):
        return {"module": "synthetic", "filepath": "unused-synthetic-memory.json"}


def _fact(name, statement, revision=1):
    return {"fact_id": name, "statement": statement, "revision": revision}


def _doc(key, text, score=0.9):
    return {
        "source_id": "doc_" + key, "chunk_id": "chunk_" + key,
        "content_sha256": "0" * 64, "filename": key + ".txt", "page": 1,
        "score": score, "text": text,
    }


def _context(facts, docs, query):
    with patch.object(DocumentLibrary, "search", return_value=docs), patch(
        "project_guardian.capability_awareness.record_capability_success"
    ):
        return build_context_from_adapter(FakeAdapter(facts), query, {})


def test_unavailable_primary_blocks_context_before_document_search():
    adapter = FakeAdapter([_fact("fact_beacon", "Zircon beacon is at Cedar Pier.")])
    adapter.primary_facts = None
    with patch.object(DocumentLibrary, "search") as search, patch(
        "project_guardian.capability_awareness.record_capability_success"
    ) as success:
        with pytest.raises(ChatBoundaryError, match="Durable fact evidence unavailable") as error:
            build_context_from_adapter(adapter, "Where is the Zircon beacon?", {})
    assert isinstance(error.value.__cause__, OSError)
    search.assert_not_called()
    success.assert_not_called()
    assert adapter.memory.memory_log == []


@pytest.mark.parametrize("primary_state", ["new_revision", "changed_statement", "removed", "unavailable"])
def test_selected_fact_requires_fresh_verified_primary(primary_state):
    fact = _fact("fact_beacon", "Zircon beacon is at Cedar Pier.", revision=4)
    adapter = FakeAdapter([fact])
    with patch.object(DocumentLibrary, "search", return_value=[]), patch(
        "project_guardian.capability_awareness.record_capability_success"
    ):
        bundle = build_context_from_adapter(adapter, "Where is the Zircon beacon?", {})
    evidence = bundle["evidence"]
    assert len(evidence) == 1
    assert evidence[0]["source_id"] == fact["fact_id"]
    assert evidence[0]["revision"] == 4
    assert evidence[0]["source_sha256"] == hashlib.sha256(fact["statement"].encode("utf-8")).hexdigest()
    verify_selected_fact_evidence(adapter, evidence)
    # Change the synthetic primary after selection, leaving the original bundle intact.
    before = canonical(bundle)
    if primary_state == "new_revision":
        adapter.primary_facts = [dict(fact, revision=5)]
    elif primary_state == "changed_statement":
        adapter.primary_facts = [dict(fact, statement="Zircon beacon is at Basalt Point.")]
    elif primary_state == "removed":
        adapter.primary_facts = []
    else:
        adapter.primary_facts = None
    with pytest.raises(ChatBoundaryError, match="Durable fact evidence unavailable") as error:
        verify_selected_fact_evidence(adapter, evidence)
    if primary_state == "unavailable":
        assert isinstance(error.value.__cause__, OSError)
    else:
        assert "selected fact changed" in str(error.value)
    assert canonical(bundle) == before
    assert adapter.memory.memory_log == []


@pytest.mark.parametrize("receipt_state", ["empty", "forged", "valid"])
@pytest.mark.parametrize("lexical", [False, True])
def test_association_requires_independent_receipt_proof(receipt_state, lexical):
    """Search hints alone cannot authorize semantic recall in the ranker."""
    from project_guardian.document_ingestion import DOCUMENT_ASSOCIATION_FIELD, VERSION

    text = "Client selected water-based deck finish."
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    source = "doc_" + sha
    meta = {
        "source_id": source, "chunk_id": f"{source}:{VERSION}:0",
        "content_sha256": sha, "filename": "decision.txt", "page": 1,
        "processing_version": VERSION, "trust": "untrusted_document",
    }
    association = {
        "raw_sha256": sha, "source_id": source, "chunk_id": meta["chunk_id"],
        "content_sha256": sha, "approving_actor": "dashboard-operator",
        "method": "authenticated_operator", "rule_version": "document-tags-v1",
        "links": [{"concept": "finish_choice", "aliases": ["coating"],
                   "state": "selected_existing"}],
    }
    hint = {"type": "approved_semantic_tag", "concept": "finish_choice",
            "matched_alias": "coating", "project_id": None,
            "method": "authenticated_operator", "rule_version": "document-tags-v1"}
    doc = dict(meta, text=text, score=0.85, recall_reasons=[hint])
    adapter = FakeAdapter([])
    if receipt_state != "empty":
        if receipt_state == "forged":
            association["approving_actor"] = "untrusted-actor"
        receipt = {
            "source_id": source, "sha256": sha, "status": "completed",
            "chunk_count": 1, "chunks_written": 1, "processing_version": VERSION,
            "file_type": ".txt", "completed_at": "2026-01-01T00:00:00Z",
            "filename": meta["filename"], DOCUMENT_ASSOCIATION_FIELD: association,
        }
        adapter.memory.memory_log.extend([
            {"category": "document_source", "metadata": receipt},
            {"category": "document_chunk", "metadata": meta, "thought": text},
        ])
    before = canonical(adapter.memory.memory_log)
    query = "Which coating for deck finish?" if lexical else "Which coating did we decide on?"
    with patch.object(DocumentLibrary, "search", return_value=[doc]), patch(
        "project_guardian.capability_awareness.record_capability_success"
    ):
        result = build_context_from_adapter(adapter, query, {})
    assert canonical(adapter.memory.memory_log) == before
    if receipt_state != "valid" and not lexical:
        assert result["evidence"] == []
    else:
        assert len(result["evidence"]) == 1
        row = result["evidence"][0]
        assert row["source_id"] == source and row["chunk_id"] == meta["chunk_id"]
        assert row["source_sha256"] == sha and row["trust"] == "untrusted_document"
        assert row["highlights"][0]["text"] == text
        if receipt_state == "valid":
            assert row["recall_reasons"] == [hint]
        else:
            assert "recall_reasons" not in row
        if not lexical:
            assert row["matched_tokens"] == []


@pytest.mark.parametrize("subject", [
    f"{place}-{thing}"
    for place in ("Veridia", "Torvyn", "Lanthor", "Ombera", "Cavira")
    for thing in ("compass", "lantern", "sundial", "telescope", "banner",
                  "mapcase", "blueprint", "journal", "pedestal", "weatherstone")
])
def test_retrieval_top_four_finds_specific_document_over_generic_facts(subject):
    place, thing = subject.split("-")
    query = f"Which archive holds the {place} {thing} inventory record?"
    facts = [
        _fact(f"fact_{place}_{i}", f"The {place} archive has a general inventory record for visitor {i}.")
        for i in range(5)
    ]
    target = _doc(subject, f"The {place} {thing} inventory record is held at Amber Observatory archive.")
    result = _context(facts, [target], query)
    assert len(result["evidence"]) <= EVIDENCE_ITEM_CAP
    assert "doc_" + subject in [e["source_id"] for e in result["evidence"]]
    assert result["no_memory_support"] is False
    assert len(canonical(result["evidence"]).encode("utf-8")) <= EVIDENCE_BYTE_CAP


def test_current_correction_keeps_revision_and_never_reintroduces_old_claim():
    facts = [
        _fact("fact_city", "The fictional Veridia harbor is Glasshaven.", revision=2),
        _fact("fact_noise", "The fictional Veridia city has yellow lanterns."),
    ]
    result = _context(facts, [], "What is the Veridia harbor city called?")
    current = next(e for e in result["evidence"] if e["source_id"] == "fact_city")
    assert current["revision"] == 2
    assert "Glasshaven" in current["highlights"][0]["text"]
    assert "Lumenport" not in canonical(result)


def test_relevant_fact_not_replaced_by_weak_document_keyword_match():
    facts = [_fact("fact_compass", "The fictional Veridia compass is kept inside the southern vault.")]
    docs = [_doc("weak", "Travel guide advertising a generic compass.", score=0.25)]
    result = _context(facts, docs, "Where is the Veridia compass kept?")
    assert result["evidence"][0]["source_id"] == "fact_compass"


def test_large_top_hit_does_not_hide_small_relevant_hit():
    facts = [_fact("fact_oversized", "Veridia compass observatory vault " + "oversize " * 3000)]
    docs = [_doc("small", "The Veridia compass is stored in the observatory vault.")]
    result = _context(facts, docs, "Where is the Veridia compass observatory vault?")
    assert any(e["source_id"] == "doc_small" for e in result["evidence"])
    assert len(canonical(result["evidence"]).encode("utf-8")) <= EVIDENCE_BYTE_CAP


def test_oversized_best_source_keeps_bounded_excerpt_instead_of_silent_loss():
    """Independently chosen: the only strong hit is huge — keep a relevant excerpt."""
    needle = "The Nahlia chronometer serial NX-441 is sealed in the east annex vault."
    padding = ("background inventory filler note " * 400)
    docs = [_doc("huge", padding + needle + " " + padding)]
    docs[0]["content_sha256"] = hashlib.sha256(docs[0]["text"].encode("utf-8")).hexdigest()
    result = _context([], docs, "Where is the Nahlia chronometer serial NX-441 sealed?")
    assert result["evidence"], "oversized best source must not disappear"
    hit = result["evidence"][0]
    assert hit["source_id"] == "doc_huge"
    text = hit["highlights"][0]["text"]
    assert "NX-441" in text and "east annex" in text
    assert hit["highlights"][0].get("excerpted") is True
    assert len(text) < len(docs[0]["text"])
    assert hit["source_sha256"] == docs[0]["content_sha256"]
    assert hit["highlights"][0]["excerpt_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert len(canonical(result["evidence"]).encode("utf-8")) <= EVIDENCE_BYTE_CAP


def test_relevant_passage_inside_large_document_is_selected():
    """Independently chosen: buried passage in a long document must surface."""
    prefix = ("routine sensor heartbeat telemetry line\n" * 80)
    passage = "The Kestrel relay codebook is filed under shelf R-17 in Harbor Stack."
    suffix = ("routine sensor heartbeat telemetry line\n" * 80)
    docs = [
        _doc("noise", "Harbor Stack visitor pamphlet with no codebook details."),
        _doc("large", prefix + passage + suffix),
    ]
    result = _context([], docs, "Where is the Kestrel relay codebook filed?")
    assert any(e["source_id"] == "doc_large" for e in result["evidence"])
    blob = canonical(result["evidence"])
    assert "R-17" in blob and "Kestrel" in blob


def test_paraphrase_corrected_conflict_duplicate_and_unsupported_suite():
    # Paraphrase
    facts = [_fact("fact_harbor", "The fictional Veridia harbor city is called Glasshaven.")]
    r = _context(facts, [], "What city is Veridia's harbor known as?")
    assert "fact_harbor" in [e["source_id"] for e in r["evidence"]]
    assert "Glasshaven" in canonical(r["evidence"])
    # Corrected revision
    facts = [_fact("fact_city", "The fictional Veridia harbor is Glasshaven.", revision=2)]
    r = _context(facts, [], "What is the Veridia harbor city called?")
    assert next(e for e in r["evidence"] if e["source_id"] == "fact_city")["revision"] == 2
    # Conflicting sources remain distinguishable
    facts = [_fact("fact_a", "The Veridia compass is stored in the southern vault.")]
    docs = [_doc("b", "The Veridia compass is stored in the northern tower.")]
    r = _context(facts, docs, "Where is the Veridia compass stored?")
    ids = {e["source_id"] for e in r["evidence"]}
    assert "fact_a" in ids and "doc_b" in ids
    # Duplicates do not exceed cap
    facts = [_fact("fact_once", "The Veridia lantern is kept at Harbor Gate.")]
    docs = [
        _doc("dup1", "The Veridia lantern is kept at Harbor Gate."),
        _doc("dup2", "The Veridia lantern is kept at Harbor Gate."),
    ]
    r = _context(facts, docs, "Where is the Veridia lantern kept?")
    assert len(r["evidence"]) <= EVIDENCE_ITEM_CAP and "fact_once" in [
        e["source_id"] for e in r["evidence"]
    ]
    # Unsupported
    r = _context(
        [_fact("fact_other", "The fictional Veridia lanterns are purple.")],
        [],
        "Where is the Orbleth weatherstone stored?",
    )
    assert r["evidence"] == [] and r["no_memory_support"] is True


def test_diagnostic_log_rows_excluded_from_personal_memory_retrieval():
    diag = _doc("diag", "Traceback ProposalWatcher diagnostic runtime failure detail.")
    diag["trust"] = "diagnostic_log"
    diag["collection"] = "diagnostic_logs"
    facts = [_fact("fact_ok", "The Veridia compass is kept in the southern vault.")]
    result = _context(facts, [diag], "Where is the Veridia compass kept?")
    ids = [e["source_id"] for e in result["evidence"]]
    assert "doc_diag" not in ids
    assert "fact_ok" in ids


@pytest.mark.parametrize(("trust", "collection"), [
    (" diagnostic_log ", None),
    (" \tDiAgNoStIc\t", None),
    ("diagnostic-log", None),
    (None, " Diagnostic_Logs \t"),
    (None, "DIAGNOSTIC-logs"),
    (None, " diagnostic logs "),
    (None, ["diagnostic_logs"]),
])
def test_imported_diagnostic_label_variants_are_never_answer_evidence(trust, collection):
    """Metadata variants and malformed rows fail closed, never poisoning answers."""
    diagnostic = _doc("padded_diag", "The Veridia compass is stored at north tower.")
    if trust is not None:
        diagnostic["trust"] = trust
    if collection is not None:
        diagnostic["collection"] = collection
    safe = _doc("safe_source", "The Veridia compass is stored at south vault.")
    original_diagnostic = dict(diagnostic)
    result = _context([], [diagnostic, safe], "Where is the Veridia compass stored?")
    assert [item["source_id"] for item in result["evidence"]] == ["doc_safe_source"]
    assert diagnostic == original_diagnostic


def test_legitimate_document_with_diagnostic_word_in_body_is_retained():
    ordinary = _doc("ordinary", "The Veridia compass diagnostic manual is at south vault.")
    result = _context([], [ordinary], "Where is the Veridia compass manual?")
    assert [item["source_id"] for item in result["evidence"]] == ["doc_ordinary"]


def test_absent_evidence_never_fabricated():
    result = _context(
        [_fact("fact_other", "The fictional Veridia lanterns are purple.")],
        [],
        "Where is the Orbleth weatherstone stored?",
    )
    assert result["evidence"] == []
    assert result["no_memory_support"] is True


def test_selection_is_deterministic_and_does_not_touch_source_data():
    facts = [_fact("fact_city", "The fictional Veridia compass is kept in the vault.")]
    docs = [_doc("map", "The fictional Veridia compass vault map is posted at the entrance.")]
    before = canonical(facts) + canonical(docs)
    a = _context(facts, docs, "Where is the Veridia compass vault?")
    b = _context(facts, docs, "Where is the Veridia compass vault?")
    assert a["bundle_sha256"] == b["bundle_sha256"]
    assert a["evidence"] == b["evidence"]
    assert canonical(facts) + canonical(docs) == before
    assert any(e.get("trust") == "untrusted_document" for e in a["evidence"])


def test_question_validation_preserved():
    with pytest.raises(ChatBoundaryError):
        _context([], [], "and the please")
    with pytest.raises(ChatBoundaryError):
        _context([], [], "x" * 801)


@pytest.mark.parametrize("subject", ["Nahlia beacon", "Torvyn telescope", "Veridia atlas"])
def test_repeated_question_only_memories_cannot_crowd_out_document_answer(subject):
    """Four question echoes are not four independent answers to a location query."""
    question = f"Where is the {subject} stored?"
    facts = [
        _fact(f"fact_pending_{i}",
              f"Where is the {subject} stored? Answer still pending confirmation, note {i}.")
        for i in range(5)
    ]
    document = _doc("located", f"The {subject} is located at Cedar Pier.")
    first = _context(facts, [document], question)
    second = _context(facts, [document], question)
    assert "doc_located" in [e["source_id"] for e in first["evidence"]]
    assert len(first["evidence"]) <= EVIDENCE_ITEM_CAP
    assert first["evidence"] == second["evidence"]


def test_distinct_conflicting_facts_are_not_deduplicated_by_similarity():
    facts = [
        _fact("fact_east", "The Nahlia beacon is located at Cedar Pier."),
        _fact("fact_west", "The Nahlia beacon is located at Willow Cove."),
    ]
    result = _context(facts, [], "Where is the Nahlia beacon located?")
    ids = {item["source_id"] for item in result["evidence"]}
    assert {"fact_east", "fact_west"}.issubset(ids)


def test_distinct_content_rarity_and_best_source_are_stable_under_exact_repetition():
    """Copies do not change relevance scores or displace the strongest original."""
    fact = _fact("fact_current", "The Veridia beacon location is Cedar Pier.", 4)
    doc = _doc("other", "Veridia beacon location is Basalt Point.")
    extra = _doc("weak", "The Veridia equipment inventory is available.")
    query = "Veridia beacon location equipment"
    ordinary = _context([fact], [doc, extra], query)
    copies = [_doc("copy_" + str(i), fact["statement"]) for i in range(12)]
    repeated = _context([fact], [doc, extra] + copies, query)
    assert repeated == ordinary
    hit = next(e for e in repeated["evidence"] if e["source_id"] == "fact_current")
    assert hit["revision"] == 4 and hit["highlights"][0]["text"] == fact["statement"]


def test_word_order_and_punctuation_are_not_content_identity():
    # Equal token sets are NOT proof of equal meaning.
    facts = [
        _fact("a", "The Veridia north reservoir supplies the south reservoir."),
        _fact("b", "The Veridia south reservoir supplies the north reservoir."),
        _fact("c", "The Veridia north reservoir supplies the south reservoir?"),
    ]
    result = _context(facts, [], "Veridia north south reservoir supplies")
    assert {e["source_id"] for e in result["evidence"]} == {"a", "b", "c"}

def _assert_bundle_digest(bundle):
    payload = {key: value for key, value in bundle.items() if key != "bundle_sha256"}
    assert bundle["bundle_sha256"] == hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


@pytest.mark.parametrize("long_fact", [False, True], ids=["full", "excerpted"])
def test_fact_context_preserves_original_revision_and_digest(long_fact):
    original = ("routine " * 1600 if long_fact else "") + "Zircon beacon location: Cedar Pier."
    fact = _fact("fact_beacon", original, revision=4)
    before = canonical(fact)
    query = "Zircon beacon location"
    bundle = _context([fact], [], query)
    assert len(bundle["evidence"]) == 1
    hit = bundle["evidence"][0]
    highlight = hit["highlights"][0]
    assert (hit["source_id"], hit["chunk_id"], hit["revision"]) == ("fact_beacon", "fact_beacon", 4)
    assert hit["source_sha256"] == hashlib.sha256(original.encode("utf-8")).hexdigest()
    assert highlight["highlight_id"] == "fact_beacon:r4"
    assert "Cedar Pier" in highlight["text"]
    if long_fact:
        assert highlight["excerpted"] is True
        assert len(highlight["text"]) < len(original)
        assert highlight["excerpt_sha256"] == hashlib.sha256(highlight["text"].encode("utf-8")).hexdigest()
        assert highlight["excerpt_sha256"] != hit["source_sha256"]
    else:
        assert highlight == {"highlight_id": "fact_beacon:r4", "text": original}
    assert len(canonical(bundle["evidence"]).encode("utf-8")) <= EVIDENCE_BYTE_CAP
    _assert_bundle_digest(bundle)
    assert _context([fact], [], query) == bundle
    assert canonical(fact) == before


def test_real_completed_unicode_document_preserves_chunk_and_raw_source_identity(tmp_path):
    # Existing real persistence/import helpers; no live model or network.
    from tests.test_control_panel_restricted_runtime import _memory, _panel

    path = tmp_path / "memory.json"
    # Astral Unicode takes 12 escaped JSON bytes per character. Force an
    # excerpt from a real 1200-character chunk, not an oversized mock chunk.
    text = "\U0001f9ed" * 1160 + " Zircon beacon location: Cedar Pier." + "\U0001f9ed" * 35
    raw = text.encode("utf-8")
    library = DocumentLibrary(_memory(path))
    receipt = library.import_bytes("beacon.txt", raw)
    assert receipt["status"] == "completed"
    assert receipt["source_id"] == "doc_" + hashlib.sha256(raw).hexdigest()
    restored = DocumentLibrary(_memory(path))
    panel = _panel(restored.memory, config={"contained_startup": True})
    adapter = panel._restricted_adapter()
    before = path.read_bytes()
    query = "Zircon beacon location"
    rows = restored.search(query, context_distinct=True)
    by_chunk = {row["chunk_id"]: row for row in rows}
    assert len(by_chunk) >= 2
    snapshot = canonical(rows)
    bundle = build_context_from_adapter(adapter, query, {})
    evidence = bundle["evidence"]
    assert 0 < len(evidence) <= EVIDENCE_ITEM_CAP
    assert any(hit["highlights"][0].get("excerpted") is True for hit in evidence)
    for hit in evidence:
        source = by_chunk[hit["chunk_id"]]
        highlight = hit["highlights"][0]
        assert hit["source_id"] == source["source_id"] == receipt["source_id"]
        assert hit["source_sha256"] == source["content_sha256"] == hashlib.sha256(source["text"].encode("utf-8")).hexdigest()
        assert hit["revision"] == 1
        assert hit["trust"] == "untrusted_document"
        assert hit["filename"] == source["filename"] and hit["page"] == source["page"]
        assert highlight["highlight_id"] == source["chunk_id"]
        if highlight.get("excerpted"):
            assert "Cedar Pier" in highlight["text"]
            assert highlight["excerpt_sha256"] == hashlib.sha256(highlight["text"].encode("utf-8")).hexdigest()
            assert highlight["excerpt_sha256"] != hit["source_sha256"]
        else:
            assert highlight["text"] == source["text"]
            assert "excerpt_sha256" not in highlight
    assert len(canonical(evidence).encode("utf-8")) <= EVIDENCE_BYTE_CAP
    _assert_bundle_digest(bundle)
    assert build_context_from_adapter(adapter, query, {}) == bundle
    assert canonical(restored.search(query, context_distinct=True)) == snapshot
    assert path.read_bytes() == before
    assert (restored.root / receipt["managed_copy"]).read_bytes() == raw
