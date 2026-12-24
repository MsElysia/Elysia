"""Receipt-bound ordinary Chat evidence, baseline-preserving supplements."""
import copy
import hashlib
import json

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.document_ingestion import DocumentLibrary
from test_intelligence_coordinator import rig

QUESTION = "Where is the Nahlia chronometer serial NX-441?"
PREFIX = "Nahlia chronometer serial NX-441 "
EARLY = PREFIX + "awaits a location audit; no location recorded. "
LATE = PREFIX + "is sealed in the east annex vault."
WEST = PREFIX + "is stored in the west annex cabinet."
EAST = PREFIX + "is stored in the east annex vault; security clearance approved."


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def manifest(library, path):
    return path.read_bytes(), {p.name: p.read_bytes() for p in library.root.iterdir() if p.is_file()}


def facts(rig):
    for phrase in ("catalog entry ", "inspection note "):
        rig.save(PREFIX + phrase * 120)


def observe(rig, monkeypatch, receipt, library, answer="East annex vault."):
    messages_seen = []
    real = chat.project_context_for_destination
    with monkeypatch.context() as m:
        def project(dest, auth, messages):
            messages_seen.append(copy.deepcopy(messages))
            data = json.loads(messages[1]["content"])
            assert len(chat.canonical(messages).encode()) <= chat.PROMPT_BYTE_CAP
            assert len(chat.canonical(data["context_bundle"]["evidence"]).encode()) <= chat.EVIDENCE_BYTE_CAP
            return real(dest, auth, messages)
        m.setattr(chat, "project_context_for_destination", project)
        before = manifest(library, rig.path)
        calls = len(rig.calls)
        rig.replies = [{"answer": answer, "citations": [{"source_id": receipt["source_id"], "revision": 1}]}]
        response = rig.send(None, QUESTION)
        assert response.status_code == 200, response.json
        assert len(rig.calls) == calls + 1 and len(messages_seen) == 1
        assert manifest(library, rig.path) == before
    bundle = rig.calls[-1][1]["context_bundle"]
    assert bundle["bundle_sha256"] == sha(chat.canonical({k:v for k,v in bundle.items() if k != "bundle_sha256"}))
    return bundle, messages_seen[0]


def baseline_and_actual(rig, monkeypatch, receipt, library):
    with monkeypatch.context() as m:
        # Disable only the post-fit additive step; the existing selection,
        # ranking, continuity, alias fitting and transport are exercised.
        if hasattr(chat, "_add_document_supplement"):
            m.setattr(chat, "_add_document_supplement", lambda bundle,payload,messages,*args: (bundle,messages))
        baseline, old = observe(rig, m, receipt, library)
    actual, new = observe(rig, monkeypatch, receipt, library)
    stripped = copy.deepcopy(actual)
    for item in stripped["evidence"]:
        item["highlights"] = item["highlights"][:1]
    stripped["bundle_sha256"] = baseline["bundle_sha256"]
    assert stripped == baseline
    print("BASE/HEAD bytes", len(chat.canonical(old).encode()), len(chat.canonical(new).encode()),
          len(chat.canonical(baseline["evidence"]).encode()), len(chat.canonical(actual["evidence"]).encode()))
    return baseline, actual, old, new


@pytest.mark.parametrize("pressure", [False, True])
def test_actual_repeated_mention(rig, monkeypatch, pressure):
    text = EARLY + ("routine inventory " * 23 + "🧭" * 420 if pressure else "ordinary inventory notes. ") + " " + LATE
    library = DocumentLibrary(rig.panel._runtime_memory_core())
    receipt = library.import_bytes("chronometer.txt", text.encode())
    assert receipt["status"] == "completed" and receipt["chunk_count"] == 1
    if pressure:
        facts(rig)
    baseline, actual, old, new = baseline_and_actual(rig, monkeypatch, receipt, library)
    item = next(e for e in actual["evidence"] if e["source_id"] == receipt["source_id"])
    assert item["source_sha256"] == sha(text.strip())
    assert "no location recorded" in item["highlights"][0]["text"]
    assert "east annex vault" in " ".join(h["text"] for h in item["highlights"])
    if pressure:
        assert len(item["highlights"]) == 2
        supplement = item["highlights"][1]
        assert supplement["text"] == LATE
        assert supplement["excerpt_sha256"] == sha(LATE)
    else:
        assert actual == baseline and new == old


@pytest.mark.parametrize("gap", [220,260,300])
@pytest.mark.parametrize("pressure", [False,True])
def test_competing_original_assertion(rig, monkeypatch, gap, pressure):
    echo = PREFIX + "pending routine audit. "
    first = echo + ("routine inventory "*40)[:gap-len(echo)-1] + " " + WEST
    text = first + (" routine inventory "*40)[:475-len(first)] + "🧭"*410 + " " + EAST
    assert len(text) == 982
    library = DocumentLibrary(rig.panel._runtime_memory_core())
    receipt = library.import_bytes("register.txt", text.encode())
    assert receipt["status"] == "completed" and receipt["chunk_count"] == 1
    if pressure:
        facts(rig)
    baseline, actual, old, new = baseline_and_actual(rig, monkeypatch, receipt, library)
    item = next(e for e in actual["evidence"] if e["source_id"] == receipt["source_id"])
    assert "west annex cabinet" in item["highlights"][0]["text"]
    if not pressure:
        assert actual == baseline and old == new
        assert "east annex vault" in item["highlights"][0]["text"]


def test_actual_competing_fact_alias_and_document(rig, monkeypatch):
    library = DocumentLibrary(rig.panel._runtime_memory_core())
    text = EARLY + ("routine inventory " * 10) + "🧭" * 130 + " " + LATE
    receipt = library.import_bytes("chronometer.txt", text.encode())
    assert receipt["status"] == "completed" and receipt["chunk_count"] == 1
    alias_raw = b"Archive index contains a synthetic blue label."
    alias = library.import_bytes("alias.txt", alias_raw, approval={
        "preview_sha256": hashlib.sha256(alias_raw).hexdigest(),
        "links": [{"concept":"#inventory_register", "aliases":["nahlia chronometer"], "state":"selected_existing"}],
    }, approving_actor="dashboard-operator")
    assert alias["status"] == "completed"
    fact = rig.save(PREFIX + "catalog entry " * 100)
    other = library.import_bytes("other.txt", (PREFIX + "inspection note pending.").encode())
    baseline, actual, old, new = baseline_and_actual(rig, monkeypatch, receipt, library)
    by_id = {e["source_id"]:e for e in actual["evidence"]}
    assert set(by_id) == {receipt["source_id"], alias["source_id"], fact, other["source_id"]}
    assert by_id[alias["source_id"]]["recall_reasons"]
    assert by_id[alias["source_id"]]["matched_tokens"] == []
    assert all(len(by_id[id]["highlights"]) == 1 for id in (alias["source_id"], fact, other["source_id"]))


def fixture_item(original, primary):
    shown = primary + "…"
    return {"source_id":"doc_fixture", "chunk_id":"chunk_fixture", "revision":1,
            "source_sha256":sha(original), "trust":"untrusted_document",
            "matched_tokens": sorted(set(chat._context_tokens(QUESTION))),
            "highlights":[{"highlight_id":"chunk_fixture", "text":shown, "excerpted":True,
                           "original_chars":len(original), "excerpt_chars":len(shown),
                           "excerpt_sha256":sha(shown)}]}


@pytest.mark.parametrize("number", ["731.29","731,290","-731.29","+731.29","−731.29","$731.29",
                                    "€731,290","7.31e+2","-7.31E-2",".731","١٢٣٫٤٥","١٢٣.٤٥","١٢٣٬٤٥٦"])
def test_complete_number_boundaries(number):
    original = EARLY + "🧭"*420 + " " + PREFIX + f"measurement {number} units."
    item = fixture_item(original, EARLY.rstrip())
    spans = list(chat._supplementary_spans(original,item,set(chat._context_tokens(QUESTION))))
    assert spans and any(number in h["text"] for h in spans)
    start = original.index(number, len(EARLY))
    end = start + len(number)
    assert chat._supplement_boundaries(original,start,end)
    for cut in range(start+1,end):
        assert not chat._supplement_boundaries(original,start,cut)
        assert not chat._supplement_boundaries(original,cut,end)
    for h in spans:
        assert h["text"] == original[h["source_start"]:h["source_end"]]
        assert set(chat._PRINTED_NUMBER.findall(h["text"])) <= set(chat._PRINTED_NUMBER.findall(original))


@pytest.mark.parametrize("tail", [
    EARLY.rstrip(), PREFIX.replace("441","442")+"east annex vault.",
    "unrelated east annex vault.", "unfixed"+PREFIX.lower()+"east annex vault.",
    PREFIX + "x"*250, PREFIX + "e\u0345"*200,
])
def test_duplicate_wrong_anchor_and_partial_word_rejected(tail):
    original = EARLY + "🧭"*420 + " " + tail
    item = fixture_item(original, EARLY.rstrip())
    assert not list(chat._supplementary_spans(original,item,set(chat._context_tokens(QUESTION))))


def test_exact_both_caps_gate_and_tamper(rig, monkeypatch):
    library = DocumentLibrary(rig.panel._runtime_memory_core())
    text = EARLY + "routine inventory "*23 + "🧭"*420 + " " + LATE
    receipt = library.import_bytes("chronometer.txt", text.encode())
    facts(rig)
    baseline, actual, old, new = baseline_and_actual(rig, monkeypatch, receipt, library)
    assert actual != baseline
    adapter = rig.panel._restricted_adapter()
    proofs = {}
    raw = chat.build_context_from_adapter(adapter, QUESTION, {}, document_proofs=proofs)
    assert chat.canonical(raw) == chat.canonical(baseline)
    assert LATE not in chat.canonical(raw)
    assert set(proofs) == {receipt["source_id"]}
    chat.verify_selected_evidence(adapter, actual["evidence"], document_proofs=proofs)
    for change in ("text","digest","offset","length","overlap","extra","marker","primary","source","proof"):
        bad = copy.deepcopy(actual["evidence"])
        item = next(e for e in bad if e["source_id"] == receipt["source_id"])
        h = item["highlights"][1]
        if change == "text": h["text"] = "fabricated"
        elif change == "digest": h["excerpt_sha256"] = "0"*64
        elif change == "offset": h["source_start"] += 1
        elif change == "length": h["excerpt_chars"] += 1
        elif change == "overlap":
            h.update(text=EARLY.rstrip(), source_start=0,source_end=len(EARLY.rstrip()),
                     excerpt_chars=len(EARLY.rstrip()),excerpt_sha256=sha(EARLY.rstrip()))
        elif change == "extra": item["highlights"].append(copy.deepcopy(h))
        elif change == "marker": h.pop("excerpt_basis")
        elif change == "primary": item["highlights"][0]["text"] = "fake"
        elif change == "source": item["source_sha256"] = "0"*64
        with pytest.raises(chat.ChatBoundaryError, match="Imported document evidence unavailable"):
            chat.verify_selected_evidence(adapter, bad, document_proofs={} if change=="proof" else proofs)
    candidates = raw.supplement_candidates
    payload = json.loads(old[1]["content"])
    with monkeypatch.context() as m:
        m.setattr(chat,"PROMPT_BYTE_CAP", len(chat.canonical(new).encode())-1)
        result, messages = chat._add_document_supplement(baseline,payload,old,candidates,QUESTION)
        assert result == baseline and messages == old
    with monkeypatch.context() as m:
        m.setattr(chat,"EVIDENCE_BYTE_CAP", len(chat.canonical(actual["evidence"]).encode())-1)
        result, messages = chat._add_document_supplement(baseline,payload,old,candidates,QUESTION)
        assert result == baseline and messages == old
    managed = library.root / receipt["managed_copy"]
    managed.write_bytes(b"tampered synthetic document")
    with pytest.raises(chat.ChatBoundaryError, match="Imported document evidence unavailable"):
        chat.verify_selected_evidence(adapter, actual["evidence"], document_proofs=proofs)

# Actual ordinary Chat regressions independently reproduced on rejected #288.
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
    before = manifest(library, rig.path)
    rig.replies = [{"answer":"The measurement is 731 units.", "citations":[
        {"source_id":receipt["source_id"],"revision":1}]}]
    res = rig.send(None, QUESTION)
    assert res.status_code == 200, res.json
    assert len(rig.calls) == 1 and manifest(library, rig.path) == before
    evidence = rig.calls[0][1]["context_bundle"]["evidence"]
    assert len(chat.canonical(evidence).encode()) <= chat.EVIDENCE_BYTE_CAP
    item = next(e for e in evidence if e["source_id"] == receipt["source_id"])
    assert item["source_sha256"] == sha(text.strip())
    assert "731 units" not in res.json.get("reply", ""), (res.json["reply"], item["highlights"])


def displayed_numbers(text):
    return {(sign.replace("−", "-"), digits) for sign, digits in chat._PRINTED_NUMBER.findall(text)}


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
    before = manifest(library, rig.path)
    rig.replies = [{"answer":f"The measurement is {invented} units.", "citations":[
        {"source_id":receipt["source_id"],"revision":1}]}]
    res = rig.send(None, QUESTION)
    assert res.status_code == 200, res.json
    assert f"{invented} units" not in res.json.get("reply", ""), res.json
    assert len(rig.calls) == 1 and manifest(library, rig.path) == before
    item = next(e for e in rig.calls[0][1]["context_bundle"]["evidence"] if e["source_id"] == receipt["source_id"])
    assert all(displayed_numbers(h["text"]) <= displayed_numbers(text) for h in item["highlights"])
