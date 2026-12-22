"""Real imported, receipt-bound repeated mentions under ordinary Chat budgets."""
import hashlib
import json

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.document_ingestion import DocumentLibrary
from test_intelligence_coordinator import rig

EARLY = "Nahlia chronometer serial NX-441 awaits a location audit; no location recorded. "
LATE = " Nahlia chronometer serial NX-441 is sealed in the east annex vault."
QUESTION = "Where is the Nahlia chronometer serial NX-441?"


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def source_manifest(library, path):
    return path.read_bytes(), {p.name: p.read_bytes() for p in library.root.iterdir() if p.is_file()}


@pytest.mark.parametrize("pressure", [False, True])
def test_actual_repeated_mention_import_chat(rig, pressure, monkeypatch):
    text = EARLY + ("routine inventory " * 23 + "🧭" * 420 if pressure else "ordinary inventory notes. ") + LATE
    assert len(text) < 1000
    library = DocumentLibrary(rig.panel._runtime_memory_core())
    receipt = library.import_bytes("chronometer.txt", text.encode())
    assert receipt["status"] == "completed" and receipt["chunk_count"] == 1
    rows = library.search(QUESTION, context_distinct=True)
    assert len(rows) == 1 and rows[0]["text"] == text.strip()
    if pressure:
        # Two actual approved facts rank first on the same lexical coverage.
        for index in range(2):
            rig.save("Nahlia chronometer serial NX-441 " + ("catalog entry " if index == 0 else "inspection note ") * 120)
    before = source_manifest(library, rig.path)
    rig.replies = [{"answer": "East annex vault.", "citations": [
        {"source_id": receipt["source_id"], "revision":1}]}]
    real = chat.project_context_for_destination
    def monitor(dest, auth, messages):
        data = json.loads(messages[1]["content"])
        assert len(messages) == 2
        assert len(chat.canonical(messages).encode()) <= chat.PROMPT_BYTE_CAP
        assert len(chat.canonical(data["context_bundle"]["evidence"]).encode()) <= chat.EVIDENCE_BYTE_CAP
        assert len(data["context_bundle"]["evidence"]) <= chat.EVIDENCE_ITEM_CAP
        print("PROMPT", len(chat.canonical(messages).encode()), "EVIDENCE", len(chat.canonical(data["context_bundle"]["evidence"]).encode()))
        return real(dest,auth,messages)
    monkeypatch.setattr(chat,"project_context_for_destination",monitor)
    result = rig.send(None, QUESTION)
    assert result.status_code == 200, result.json
    assert len(rig.calls) == 1
    bundle = rig.calls[0][1]["context_bundle"]
    item = next(e for e in bundle["evidence"] if e["source_id"] == receipt["source_id"])
    assert item["source_id"] == receipt["source_id"] == "doc_" + sha(text)
    assert item["chunk_id"] == rows[0]["chunk_id"]
    assert item["source_sha256"] == rows[0]["content_sha256"] == sha(rows[0]["text"])
    assert item["filename"] == rows[0]["filename"] and item["page"] == rows[0]["page"]
    assert item["revision"] == 1 and item["trust"] == "untrusted_document"
    assert source_manifest(library, rig.path) == before
    assert len(chat.canonical(bundle["evidence"]).encode()) <= chat.EVIDENCE_BYTE_CAP
    assert "east annex vault" in " ".join(h["text"] for h in item["highlights"])
    assert "no location recorded" in " ".join(h["text"] for h in item["highlights"])
    if pressure:
        assert len(item["highlights"]) == 2
        for h in item["highlights"]:
            assert h["excerpted"] and h["highlight_id"] == item["chunk_id"]
            assert h["excerpt_sha256"] == sha(h["text"])
            assert h["excerpt_chars"] == len(h["text"])
            assert h["original_chars"] == len(rows[0]["text"])
            assert h["text"].removeprefix("…").removesuffix("…") in rows[0]["text"]
    else:
        assert item["highlights"] == [{"highlight_id":item["chunk_id"],"text":rows[0]["text"]}]


def test_direct_repeated_mention_fit():
    text = EARLY + "background inventory filler " * 700 + LATE
    item = {"source_id":"doc_fixture", "chunk_id":"chunk_fixture", "revision":1,
            "source_sha256":sha(text),"trust":"untrusted_document",
            "highlights":[{"highlight_id":"chunk_fixture","text":text}]}
    query = set(chat._context_tokens(QUESTION))
    # One-span caller must retain the existing earliest matched tie.
    assert "east annex vault" not in chat._bounded_relevant_excerpt(text, query)
    fit = chat._fit_evidence_item([], item, query)
    assert fit and "east annex vault" in " ".join(h["text"] for h in fit["highlights"])
    assert "no location recorded" in " ".join(h["text"] for h in fit["highlights"])


@pytest.mark.parametrize("a,b,question", [
    ("Pump VX-19 pressure is 230 psi.", "Pump VX-19 pressure is 290 psi.", "Pump VX-19 pressure"),
    ("Patient Kestrel consultation Tuesday.", "Patient Kestrel consultation Thursday.", "Patient Kestrel consultation"),
    ("Straße Prüfer 27 Prüfdruck 51.", "STRASSE Prüfer 27 Prüfdruck 68.", "strasse prüfer 27 prüfdruck"),
])
def test_two_conflicting_passages_preserve_original_order(a,b,question):
    text = a + " " + ("· " * 330) + b
    words = set(chat._context_tokens(question))
    excerpts = chat._distinct_document_excerpts(text, words, 120)
    assert len(excerpts) == 2
    assert a in excerpts[0] and b in excerpts[1]
    assert all(e.removeprefix("…").removesuffix("…") in text for e in excerpts)
    assert excerpts == chat._distinct_document_excerpts(text, words, 120)
    # Both displayed numbers are available to the existing numeric guard;
    # an undisplayed invented number is still unsupported.
    assert chat._unsupported_numbers("Value 99999", [{"highlights":[{"text": e} for e in excerpts]}])


def test_identical_echo_and_unrelated_tail_not_used_as_second_passage():
    phrase = "Pump VX-19 pressure review pending."
    text = phrase + " " + "· " * 330 + phrase
    query = set(chat._context_tokens("Pump VX-19 pressure"))
    assert chat._distinct_document_excerpts(text, query, 120) == []
    text += " " + "· " * 330 + "Pump VX-29 pressure 800."
    assert chat._distinct_document_excerpts(text, query, 120) == []


def test_no_hit_and_long_word_cannot_manufacture_partial_token():
    text = "x" * 700 + " unfixed " + "y" * 700
    assert chat._distinct_document_excerpts(text, {"fixed"}, 120) == []
    assert chat._bounded_relevant_excerpt(text, {"fixed"}, max_chars=120) == ""


def test_tight_budget_preserves_single_fact_and_document_fallback(monkeypatch):
    text = EARLY + " " + ". " * 400 + LATE
    item = {"source_id":"doc_fixture", "chunk_id":"chunk_fixture", "revision":1,
            "source_sha256":sha(text), "trust":"untrusted_document",
            "highlights":[{"highlight_id":"chunk_fixture","text":text}]}
    words = set(chat._context_tokens(QUESTION))
    # A single 240-character lexical excerpt fits, the extra metadata of a
    # second span may not. Any returned item is still exact bounded evidence.
    monkeypatch.setattr(chat, "EVIDENCE_BYTE_CAP", 800)
    fit = chat._fit_evidence_item([], item, words)
    assert fit is not None
    assert len(chat.canonical([fit]).encode()) <= chat.EVIDENCE_BYTE_CAP
    assert all(h["excerpted"] and h["excerpt_sha256"] == sha(h["text"]) for h in fit["highlights"])
    fact = {k:v for k,v in item.items() if k != "trust"}
    fit = chat._fit_evidence_item([], fact, words)
    assert fit is not None and len(fit["highlights"]) == 1


def test_multiple_real_documents_keep_distinct_source_limits_and_numeric_guard(rig):
    library = DocumentLibrary(rig.panel._runtime_memory_core())
    texts = ["Nahlia chronometer serial NX-441 first register lists 230 units.",
             "Nahlia chronometer serial NX-441 inspection lists 290 units.",
             "Nahlia chronometer serial NX-441 final review lists 310 units."]
    receipts = [library.import_bytes(f"register-{i}.txt", text.encode())
                for i, text in enumerate(texts)]
    assert all(r["status"] == "completed" for r in receipts)
    before = source_manifest(library, rig.path)
    rig.replies = [{"answer":"The register lists 99999 units.", "citations":[
        {"source_id":receipts[0]["source_id"],"revision":1}]}]
    res = rig.send(None, QUESTION)
    assert res.status_code == 200 and "99999" not in res.json.get("reply", "")
    assert len(rig.calls) == 1
    evidence = rig.calls[0][1]["context_bundle"]["evidence"]
    assert {e["source_id"] for e in evidence} == {r["source_id"] for r in receipts}
    assert len(evidence) == 3 <= chat.EVIDENCE_ITEM_CAP
    sources = {r["source_id"]:text for r,text in zip(receipts,texts)}
    for item in evidence:
        assert item["source_sha256"] == sha(sources[item["source_id"]])
        assert item["highlights"] == [{"highlight_id":item["chunk_id"],"text":sources[item["source_id"]]}]
    assert source_manifest(library, rig.path) == before


@pytest.mark.parametrize("position", [77,117,157,237,236])
@pytest.mark.parametrize("number", ["731.29", "731,290"])
def test_real_numeric_boundary_does_not_invent_cited_integer(rig, position, number):
    """Independent TEST's exact one-chunk repro, with both original values."""
    start = "Nahlia chronometer serial NX-441 "
    end = " calibration measurement is "
    prefix = start + ("routine inventory " * 40)[:position-len(start)-len(end)] + end
    assert len(prefix) == position
    text = prefix + number + " units. " + "routine inventory " * 15 + " " * (237-position) + "🧭"*420 + " Nahlia chronometer serial NX-441 east annex vault."
    assert len(text) < 1200
    library = DocumentLibrary(rig.panel._runtime_memory_core())
    receipt = library.import_bytes("calibration.txt", text.encode())
    assert receipt["status"] == "completed" and receipt["chunk_count"] == 1
    for i in range(2):
        rig.save(start + ("catalog entry " if i == 0 else "inspection note ") * 120)
    before = source_manifest(library, rig.path)
    rig.replies = [{"answer":"The measurement is 731 units.", "citations":[
        {"source_id":receipt["source_id"],"revision":1}]}]
    res = rig.send(None, QUESTION)
    assert res.status_code == 200, res.json
    assert len(rig.calls) == 1 and source_manifest(library, rig.path) == before
    evidence = rig.calls[0][1]["context_bundle"]["evidence"]
    assert len(chat.canonical(evidence).encode()) <= chat.EVIDENCE_BYTE_CAP
    item = next(e for e in evidence if e["source_id"] == receipt["source_id"])
    assert item["source_sha256"] == sha(text.strip())
    assert "731 units" not in res.json.get("reply", ""), (res.json["reply"], item["highlights"])


def displayed_numbers(text):
    return {(sign.replace("−", "-"), digits) for sign, digits in chat._PRINTED_NUMBER.findall(text)}


@pytest.mark.parametrize("number", ["731.29", "731,290", "-731.29", "+731.29", "−731.29",
                                     "$731.29", "€731,290", "7.31e+2", "-7.31E-2",
                                     ".731", "١٢٣٫٤٥", "١٢٣.٤٥"])
@pytest.mark.parametrize("side", ["right", "left"])
def test_new_pair_cannot_fabricate_partial_printed_numbers(number, side):
    """Exercise sample-grid and final-window offsets with original numeric grammar."""
    q = set(chat._context_tokens("Pump VX-19 pressure"))
    pairs = 0
    for offset in range(30):
        if side == "right":
            intro = "Pump VX-19 pressure calibration value "
            text = intro + " " * (110 + offset - len(intro)) + number + " units. " + "· " * 250
            text += "Pump VX-19 pressure checked at annex."
        else:
            intro = "Pump VX-19 pressure previous audit. "
            tail = number + " units. " + "·" * (80 + offset) + " Pump VX-19 pressure next reading."
            text = intro + "· " * 250 + tail
        passages = chat._distinct_document_excerpts(text, q, 120)
        if not passages:
            continue
        pairs += 1
        source_values = displayed_numbers(text)
        for passage in passages:
            assert displayed_numbers(passage) <= source_values, (side, number, offset, passage)
            assert passage.removeprefix("…").removesuffix("…") in text
    assert pairs, (number, side)


@pytest.mark.parametrize("number", ["-731.29", "+731.29", "−731.29", "$731.29",
                                     "731,290", "7.31e+2", "-7.31E-2"])
def test_complete_printed_number_remains_verifiable(number):
    text = "Pump VX-19 pressure previous audit. " + "· " * 250 + f"Pump VX-19 pressure measurement {number} units."
    pairs = chat._distinct_document_excerpts(text, set(chat._context_tokens("Pump VX-19 pressure")), 120)
    assert len(pairs) == 2
    assert any(number in excerpt for excerpt in pairs)
    refs = [{"highlights":[{"text":excerpt} for excerpt in pairs]}]
    assert not chat._unsupported_numbers(f"The measurement is {number} units.", refs)
    assert chat._unsupported_numbers("The measurement is 99999 units.", refs)


@pytest.mark.parametrize("number,position,invented", [
    ("-731.29",116,"-731"), ("+731.29",116,"+731"),
    ("−731.29",116,"−731"), ("€731,290",116,"731"),
    ("7.31e+2",117,"7"), ("-7.31E-2",116,"-7"),
])
def test_actual_signed_grouped_exponent_boundary_citations(rig, number, position, invented):
    start = "Nahlia chronometer serial NX-441 "
    end = " calibration measurement is "
    prefix = start + ("routine inventory " * 40)[:position-len(start)-len(end)] + end
    assert len(prefix) == position
    text = prefix + number + " units. " + "routine inventory " * 15 + " " * (237-position) + "🧭"*420 + " Nahlia chronometer serial NX-441 east annex vault."
    library = DocumentLibrary(rig.panel._runtime_memory_core())
    receipt = library.import_bytes("calibration.txt", text.encode())
    assert receipt["status"] == "completed" and receipt["chunk_count"] == 1
    assert displayed_numbers(invented) - displayed_numbers(text)
    for i in range(2):
        rig.save(start + ("catalog entry " if i == 0 else "inspection note ") * 120)
    before = source_manifest(library, rig.path)
    rig.replies = [{"answer":f"The measurement is {invented} units.", "citations":[
        {"source_id":receipt["source_id"],"revision":1}]}]
    res = rig.send(None, QUESTION)
    assert res.status_code == 200, res.json
    assert f"{invented} units" not in res.json.get("reply", ""), res.json
    assert len(rig.calls) == 1 and source_manifest(library, rig.path) == before
    item = next(e for e in rig.calls[0][1]["context_bundle"]["evidence"] if e["source_id"] == receipt["source_id"])
    assert all(displayed_numbers(h["text"]) <= displayed_numbers(text) for h in item["highlights"])
