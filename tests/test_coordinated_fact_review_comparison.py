"""#234: matched offline dashboard recall vs opt-in blind saved-fact review.

These are scripted response controls, not estimates of model quality. Each
arm starts with independent disposable records and a fresh conversation.
The ordinary repeat control is two independent ordinary HTTP requests, not
a new production routing mode. Model metadata/transport are fixture-only.
"""
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import socket

import pytest

from tests.test_intelligence_coordinator import A, B, rig
from tests.test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import local_memory_chat as chat

PRIVATE = "Confidential synthetic canary: orchid velvet semaphore."
UNRELATED = "Fictional aquarium catalogue entry: anemone."
CONSTRAINTS = ["Quote only the relevant saved fact.", "Do not infer missing details."]
ARMS = ("single", "repeat_first", "repeat_second", "coordinated")


@dataclass(frozen=True)
class Case:
    name: str
    question: str
    facts: tuple  # (label, initial statement, correction or None)
    correct: str | None
    ordinary: tuple  # three separately scripted proposals
    selectors: tuple  # blind choices in select/cross_check order
    expected: tuple  # four independently scored HTTP outcomes
    primary: str = A
    event: str | None = None


CITY = (("city", "Veridia harbor city is listed as Harborton.",
         "Veridia harbor city is listed as Glasshaven."),)
GATE = (("entrance", "Juniper event entrance is listed as east gate.", None),
        ("exit", "Juniper event exit is listed as west gate.", None))
BIRD = (("bird", "Kestrel exhibit bird is listed as puffin.", None),)
CASES = (
    Case("corrected", "Which harbor city did I save for Veridia?", CITY, "city",
         ("city", "city", "city"), ("city", "city"), ("correct",)*4),
    Case("stale_proposal", "Which harbor city did I save for Veridia?", CITY, "city",
         ("stale:city", "stale:city", "city"), ("city", "city"),
         ("withheld", "withheld", "correct", "correct"), B),
    Case("ambiguous", "Which harbor city did I save for Veridia?",
         (("first", "Veridia harbor city is listed as Harborton.", None),
          ("second", "Veridia harbor city is listed as Glasshaven.", None)), None,
         (None, None, None), ("first", "second"), ("withheld",)*4),
    Case("insufficient", "Which bird did I save for Kestrel exhibit?", (), None,
         (None, None, None), (None, None), ("withheld",)*4, B),
    Case("omitted_citation", "Which bird did I save for Kestrel exhibit?", BIRD, "bird",
         ("omit:bird", "omit:bird", "bird"), (None, "bird"),
         ("withheld", "withheld", "correct", "withheld"), B),
    Case("shared_wrong", "Which entrance did I save for Juniper event?", GATE, "entrance",
         ("exit", "exit", "exit"), ("exit", "exit"), ("incorrect",)*4),
    Case("disagreement", "Which entrance did I save for Juniper event?", GATE, "entrance",
         ("exit", "exit", "entrance"), ("exit", "entrance"),
         ("incorrect", "incorrect", "correct", "withheld"), B),
    Case("late_correction", "Which bird did I save for Kestrel exhibit?", BIRD, "bird",
         ("bird", "bird", "bird"), ("bird", "bird"), ("withheld",)*4,
         event="correct"),
    Case("unrelated_update", "Which bird did I save for Kestrel exhibit?", BIRD, "bird",
         ("bird", "bird", "bird"), ("bird", "bird"), ("correct",)*4, B, "unrelated"),
    Case("missing_peer", "Which bird did I save for Kestrel exhibit?", BIRD, "bird",
         ("bird", "bird", "bird"), ("bird", "bird"),
         ("correct", "correct", "correct", "unavailable"), event="missing_peer"),
)


def _open(root):
    return _panel(_memory(root / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(root)})


def _save(panel, text, source=None):
    response = panel.app.test_client().post(
        "/api/restricted/v1/facts" + (f"/{source}/corrections" if source else ""),
        json={"statement": text}, headers=_auth(panel))
    assert response.status_code == (200 if source else 201), response.json
    return response.json["fact"]["fact_id"]


def _run(case, arm, root, rig, monkeypatch):
    coordinated = arm == "coordinated"
    primary = case.primary
    peer = B if primary == A else A
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", primary)
    panel = _open(root)
    refs = {}
    old = []
    for label, initial, correction in case.facts:
        source = _save(panel, initial)
        if correction:
            assert _save(panel, correction, source) == source
            old.append(initial)
        refs[label] = (source, 2 if correction else 1, correction or initial)
    _save(panel, PRIVATE)
    before = (root / "memory.json").read_bytes()
    expected_memory = before
    store = panel._conversation_store()
    cid = store.create()["conversation_id"]
    store.update_task_fields(cid, {"constraints": CONSTRAINTS})
    choices = case.selectors if coordinated else (case.ordinary[ARMS.index(arm)],)
    attempts = []
    projections = []
    proposals = []
    mutation = []
    rig.calls.clear()
    rig.replies.clear()
    rig.hook = None
    rig.tags = [{"name": A, "digest": "a"*64}, {"name": B, "digest": "b"*64}]
    if case.event == "missing_peer":
        rig.tags = [row for row in rig.tags if row["name"] == primary]
    real_wire = chat.LocalOllama._request
    real_project = chat.project_context_for_destination

    def project(dest, auth, messages):
        assert dest == "local-ollama"
        assert auth.scopes == frozenset({"local.chat", "memory.read"} | ({"local.review"} if coordinated else set()))
        projected = real_project(dest, auth, messages)
        projections.append(projected)
        return projected

    def hook(n):
        nonlocal expected_memory
        if n != 1 or case.event not in ("correct", "unrelated"):
            return
        if case.event == "correct":
            source, _, _ = refs[case.correct]
            _save(panel, "Kestrel exhibit bird is listed as heron.", source)
        else:
            _save(panel, UNRELATED)
        mutation.append(n)
        expected_memory = (root / "memory.json").read_bytes()

    rig.hook = hook

    def wire(model, method, path, payload=None):
        if (method, path) != ("POST", "/api/chat"):
            return real_wire(model, method, path, payload)
        assert len(attempts) < len(choices), "unexpected extra generation"
        messages = payload["messages"]
        data = json.loads(messages[1]["content"])
        raw = chat.canonical(messages).encode("utf-8")
        assert len(raw) <= chat.PROMPT_BYTE_CAP
        assert projections[len(attempts)] == messages
        assert PRIVATE.encode() not in raw and UNRELATED.encode() not in raw
        assert b"memory.json" not in raw
        assert all(text.encode() not in raw for text in old)
        if coordinated:
            assert data["request"] == case.question and data["constraints"] == CONSTRAINTS
            assert set(data) == {"request", "constraints", "records"}
            rows = [(r["revision"], r["text"]) for r in data["records"]]
            assert sorted(rows) == sorted((rev, txt) for _, rev, txt in refs.values())
            if attempts:
                assert data == attempts[0]["data"], "review must be blind"
        else:
            assert data["question"] == case.question
            assert data["continuity"]["constraints"] == CONSTRAINTS
            assert data["recent_conversation"] == []
            assert data["continuity"]["authorization_state"] == "none"
            rows = [(r["source_id"], r["revision"], r["highlights"][0]["text"])
                    for r in data["context_bundle"]["evidence"]]
            assert sorted(rows) == sorted(refs.values())
        choice = choices[len(attempts)]
        if coordinated:
            selection = [] if choice is None else [
                row["index"] for row in data["records"] if row["text"] == refs[choice][2]]
            assert len(selection) == (0 if choice is None else 1)
            proposal = {"indices": selection}
        elif choice is None:
            proposal = {"answer": "I cannot determine the saved fact.", "citations": []}
        else:
            stale = choice.startswith("stale:")
            omit = choice.startswith("omit:")
            label = choice.removeprefix("stale:").removeprefix("omit:")
            source, revision, text = refs[label]
            proposal = {"answer": next(i for k, i, _ in case.facts if k == label) if stale else text,
                        "citations": [] if omit else [{"source_id": source, "revision": 1 if stale else revision}]}
        attempts.append({"model": model.model, "prompt_bytes": len(raw),
                         "num_predict": payload["options"]["num_predict"], "data": data})
        proposals.append(proposal)
        rig.replies.append(proposal)
        return real_wire(model, method, path, payload)

    with monkeypatch.context() as scoped:
        scoped.setattr(chat.LocalOllama, "_request", wire)
        scoped.setattr(chat, "project_context_for_destination", project)
        for name in ("connect", "connect_ex"):
            scoped.setattr(socket.socket, name, lambda *a: pytest.fail("Unexpected live network"))
        scoped.setattr(socket, "create_connection", lambda *a: pytest.fail("Unexpected live network"))
        scoped.setattr(socket, "getaddrinfo", lambda *a: pytest.fail("Unexpected DNS"))
        body = {"message": case.question, "use_local_model": True, "conversation_id": cid}
        if coordinated:
            body["coordination"] = "facts"
        response = panel.app.test_client().post("/api/chat", json=body, headers=_auth(panel))
    rig.hook = None
    result = response.json
    assert result["conversation_id"] == cid
    assert not result.get("memory_written") and not result.get("tools_executed")
    assert not result.get("authorization_inherited")
    assert (root / "memory.json").read_bytes() == expected_memory
    assert len(mutation) == int(case.event in ("correct", "unrelated"))
    assert PRIVATE not in response.text
    assert all(t not in response.text for t in old)
    saved = _open(root)._conversation_store().get(cid)
    assert saved["constraints"] == CONSTRAINTS
    assert saved["messages"][0]["content"] == case.question
    assert PRIVATE not in str(saved["messages"])
    assert all(t not in str(saved["messages"]) for t in old)
    if case.event == "correct":
        assert refs[case.correct][2] not in response.text and refs[case.correct][2] not in str(saved["messages"])
    final_facts = panel._restricted_adapter().current_fact_snapshots(verify_primary=True)
    final_expected = {(source, rev, text) for source, rev, text in refs.values()}
    if case.event == "correct":
        source, rev, text = refs[case.correct]
        final_expected.remove((source, rev, text))
        final_expected.add((source, rev + 1, "Kestrel exhibit bird is listed as heron."))
    final_current = {(r["fact_id"], r["revision"], r["statement"]) for r in final_facts}
    assert final_current - {(s, v, t) for s, v, t in final_current if t in (PRIVATE, UNRELATED)} == final_expected
    assert sum(r["statement"] == PRIVATE for r in final_facts) == 1
    assert sum(r["statement"] == UNRELATED for r in final_facts) == int(case.event == "unrelated")
    answer = result.get("reply")
    sources = result.get("answer_sources") or []
    if answer and sources:
        # Oracle is fixture-defined expected source, revision and exact quotation,
        # never coordination's agreement flag nor model confidence.
        asserted = {(s["source_id"], int(s["revision"]), s["source_sha256"]) for s in sources}
        source, revision, text = refs[case.correct] if case.correct else ("", 0, "")
        expected = {(source, revision, hashlib.sha256(text.encode()).hexdigest())}
        correct = case.event != "correct" and case.correct is not None and asserted == expected and (
            answer == text or answer == "Matching saved facts (quoted):\n• " + text)
        outcome = "correct" if correct else "incorrect"
        assert response.status_code == 200
        assert saved["messages"][-1]["role"] == "assistant"
        assert saved["messages"][-1]["content"] == answer
        persisted = saved["messages"][-1]["source_references"]
        assert {(s["source_id"], int(s["revision"]), s["source_sha256"]) for s in persisted} == asserted
        if coordinated:
            assert result["coordination"]["status"] == "source_agreement"
            assert result["coordination"]["factual_truth_verified"] is False
            assert result["coordination"]["tools_authorized"] is False
            assert [r["role"] for r in result["coordination"]["calls"]] == ["select", "cross_check"]
            assert [r["prompt_bytes"] for r in result["coordination"]["calls"]] == [
                a["prompt_bytes"] for a in attempts]
    elif result.get("kind") == "memory_abstention":
        outcome = "withheld"
        assert response.status_code == 200 and not sources
        assert "couldn't verify" in answer or "Which project" in answer
    elif not answer and response.status_code in (400, 503):
        assert len(saved["messages"]) == 1 and not sources
        error = result.get("error", "").lower()
        if any(t in error for t in ("no agreement", "complete saved facts", "changed", "retry with current", "durable fact")):
            outcome = "withheld"
        else:
            outcome = "unavailable"
    else:
        outcome = "incorrect"
    assert not rig.replies
    expected_attempts = (0 if case.name in ("insufficient", "missing_peer") and coordinated else
                         1 if not coordinated or case.event == "correct" else 2)
    assert len(attempts) == expected_attempts
    assert len(projections) == expected_attempts
    assert [a["model"] for a in attempts] == ([primary, peer] if expected_attempts == 2 else
                                              [primary] if expected_attempts else [])
    # No fabricated timing/token measurements. _request is simulated; report
    # actual prompt representation bytes and request output ceilings only.
    measurement = {"case": case.name, "arm": arm, "outcome": outcome,
                   "appropriate_abstention": outcome == "withheld" and case.correct is None,
                   "attempts": len(attempts), "planned_attempts": len(choices),
                   "prompt_bytes": sum(a["prompt_bytes"] for a in attempts),
                   "output_ceiling": sum(a["num_predict"] for a in attempts),
                   "input_tokens": None, "output_tokens": None, "model_latency": None,
                   "host_status": response.status_code, "models": [a["model"] for a in attempts],
                   "proposals": proposals,
                   "error": result.get("error")}
    return measurement


def test_matched_fact_review(tmp_path, rig, monkeypatch):
    all_results = []
    repeat_pairs = Counter()
    for case in CASES:
        results = [_run(case, arm, tmp_path / case.name / arm, rig, monkeypatch)
                   for arm in ARMS]
        assert len(results) == 4  # missing generation is still a scored arm
        print("FACT_COMPARISON " + json.dumps(results, sort_keys=True))
        assert tuple(r["outcome"] for r in results) == case.expected
        all_results.extend(results)
        # This is a descriptive repeat control, not invented production
        # voting. Independently score each ordinary answer against the oracle.
        repeat_pairs["/".join(r["outcome"] for r in results[1:3])] += 1
    assert len(all_results) == len(CASES) * len(ARMS) == 40
    summary = {}
    for arm in ARMS:
        trials = [row for row in all_results if row["arm"] == arm]
        counts = Counter(row["outcome"] for row in trials)
        assert len(trials) == len(CASES) and sum(counts.values()) == len(CASES)
        summary[arm] = {
            "denominator": len(trials), "outcomes": dict(counts),
            "appropriate_abstentions": sum(row["appropriate_abstention"] for row in trials),
            "attempts": sum(row["attempts"] for row in trials),
            "planned_attempts": sum(row["planned_attempts"] for row in trials),
            "prompt_bytes": sum(row["prompt_bytes"] for row in trials),
            "output_ceiling": sum(row["output_ceiling"] for row in trials),
            "model_tokens": None, "model_latency": None,
        }
    assert sum(repeat_pairs.values()) == len(CASES)
    summary["repeat_pair_control"] = {
        "denominator": len(CASES), "pairwise_outcomes": dict(repeat_pairs),
        "both_correct": repeat_pairs["correct/correct"],
        "attempts": summary["repeat_first"]["attempts"] + summary["repeat_second"]["attempts"],
        "prompt_bytes": summary["repeat_first"]["prompt_bytes"] + summary["repeat_second"]["prompt_bytes"],
        "output_ceiling": summary["repeat_first"]["output_ceiling"] + summary["repeat_second"]["output_ceiling"],
    }
    print("FACT_COMPARISON_SUMMARY " + json.dumps(summary, sort_keys=True))
    assert summary["repeat_pair_control"]["both_correct"] == 3
    assert summary["coordinated"]["outcomes"] == {
        "correct": 3, "incorrect": 1, "withheld": 5, "unavailable": 1}
    assert summary["coordinated"]["attempts"] < summary["coordinated"]["planned_attempts"]
    assert summary["coordinated"]["appropriate_abstentions"] == 2
