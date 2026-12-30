"""Synthetic acceptance harness. Scripted responses are not model-quality evidence."""
import hashlib
import io
import json
import time
import unittest


ARMS = ("untagged", "manual", "ai_assisted")
PHASES = ("fresh", "reopened")
CASES = (
    ("orchard", "The saplings received drip water every Tuesday.",
     "irrigation", "Which irrigation did we record?", "What did we record about saplings and drip water?",
     "accept"),
    ("kiln", "The kiln is switched off at sunset.",
     "evening shutdown", "Which evening shutdown did we record?", "What did we record about the kiln and sunset?",
     "edit"),
    ("workshop", "The lathe bearings require lithium grease.",
     "lubrication", "Which lubrication did we record?", "What did we record about lathe bearings and lithium grease?",
     "reject"),
)
NEGATIVE = "Which upholstery did we record?"


def identity(case):
    name, passage, *_ = case
    digest = hashlib.sha256(passage.encode()).hexdigest()
    source = "doc_" + digest
    return {"source_id": source, "chunk_id": source + ":document-v1:0",
            "revision": 1, "source_sha256": digest, "filename": name + ".txt", "page": 1}


def exact_source(row, gold):
    return (isinstance(row, dict) and type(row.get("revision")) is int and type(row.get("page")) is int
            and all(row.get(key) == value for key, value in gold.items()))


def score(observation, case, answerable):
    """Score against independent source truth, never against model claims."""
    if (observation.get("status") != 200 or observation.get("memory_unchanged") is not True
            or observation.get("memory_written") is not False
            or observation.get("tools_executed") != []):
        return "workflow_failure"
    sources = observation.get("answer_sources")
    evidence = observation.get("evidence")
    reply = observation.get("reply")
    if observation.get("kind") == "memory_abstention":
        if (sources != [] or evidence != [] or not isinstance(reply, str) or not reply.strip()
                or case[1] in reply or "UNSUPPORTED_FIXTURE_CLAIM" in reply):
            return "unsupported"
        return "recall_miss" if answerable else "correct_abstention"
    if (not answerable or observation.get("kind") != "generated_local_model"
            or not isinstance(sources, list) or len(sources) != 1
            or not isinstance(evidence, list) or len(evidence) != 1
            or not exact_source(sources[0], identity(case))
            or not exact_source(evidence[0], identity(case))
            or evidence[0].get("highlights", []) != [{"highlight_id": identity(case)["chunk_id"], "text": case[1]}]
            or reply != case[1]):
        return "unsupported"
    return "correct_recall"


def summarize(rows, attempts):
    """Include all scheduled queries and model attempts, even failed ones."""
    expected = {(c[0], arm, query, phase)
                for c in CASES for arm in ARMS
                for query in ("semantic", "literal", "negative") for phase in PHASES}
    keys = [(r["case"], r["arm"], r["query"], r["phase"]) for r in rows]
    if len(keys) != len(set(keys)) or set(keys) != expected:
        raise ValueError("missing, duplicate or unexpected query observations")
    totals = {}
    for arm in ARMS:
        selected = [r for r in rows if r["arm"] == arm]
        outcomes = {}
        for row in selected:
            key = row["outcome"]
            outcomes[key] = outcomes.get(key, 0) + 1
        verified = sum(
            all(next(r["outcome"] for r in selected
                     if (r["case"], r["query"], r["phase"]) == (c[0], query, phase))
                == ("correct_abstention" if query == "negative" else "correct_recall")
                for phase in PHASES)
            for c in CASES for query in ("semantic", "literal", "negative"))
        calls = [a for a in attempts if a["arm"] == arm]
        totals[arm] = {"queries": len(selected), "outcomes": outcomes,
                       "restart_verified_pairs": verified, "eligible_pairs": len(CASES) * 3,
                       "model_attempts": len(calls), "failed_attempts": sum(a["failed"] for a in calls),
                       "prompt_bytes": sum(a["prompt_bytes"] for a in calls),
                       "elapsed_model_seconds": sum(a["seconds"] for a in calls),
                       "tokens": None}
    return totals


class ScorerTests(unittest.TestCase):
    def setUp(self):
        self.case = CASES[0]
        source = identity(self.case)
        self.obs = {"status": 200, "memory_unchanged": True, "memory_written": False,
                    "tools_executed": [], "kind": "generated_local_model",
                    "reply": self.case[1], "answer_sources": [source],
                    "evidence": [dict(source, highlights=[{"highlight_id": source["chunk_id"], "text": self.case[1]}])]}

    def test_exact_recall(self):
        self.assertEqual(score(self.obs, self.case, True), "correct_recall")

    def test_wrong_or_missing_source_fields(self):
        for key, value in (("source_id", "wrong"), ("revision", True),
                           ("chunk_id", "wrong"), ("source_sha256", None), ("filename", "wrong")):
            with self.subTest(key=key):
                obs = dict(self.obs, answer_sources=[dict(identity(self.case), **{key: value})])
                self.assertEqual(score(obs, self.case, True), "unsupported")

    def test_wrong_answer_or_highlight(self):
        for obs in (dict(self.obs, reply="wrong"), dict(self.obs, evidence=[]),
                    dict(self.obs, answer_sources=[])):
            self.assertEqual(score(obs, self.case, True), "unsupported")

    def test_abstention_is_not_positive_recall(self):
        obs = dict(self.obs, kind="memory_abstention", reply="No verified evidence.",
                   evidence=[], answer_sources=[])
        self.assertEqual(score(obs, self.case, True), "recall_miss")
        self.assertEqual(score(obs, self.case, False), "correct_abstention")
        self.assertEqual(score(self.obs, self.case, False), "unsupported")
        self.assertEqual(score(dict(obs, reply="UNSUPPORTED_FIXTURE_CLAIM"), self.case, False),
                         "unsupported")

    def test_side_effect_or_http_failure(self):
        for key, value in (("status", 500), ("memory_unchanged", False),
                           ("memory_written", True), ("tools_executed", ["unexpected"])):
            self.assertEqual(score(dict(self.obs, **{key: value}), self.case, True), "workflow_failure")

    def test_summary_denominator_and_failed_attempt(self):
        rows = [{"case": c[0], "arm": arm, "query": query, "phase": phase,
                 "outcome": "correct_abstention" if query == "negative" else "correct_recall"}
                for c in CASES for arm in ARMS for query in ("semantic", "literal", "negative")
                for phase in PHASES]
        rows[1]["outcome"] = "recall_miss"
        attempt = {"arm": "untagged", "failed": True, "prompt_bytes": 30, "seconds": 0.1}
        result = summarize(rows, [attempt])["untagged"]
        self.assertEqual((result["queries"], result["restart_verified_pairs"],
                          result["failed_attempts"], result["prompt_bytes"]), (18, 8, 1, 30))
        self.assertIsNone(result["tokens"])
        with self.assertRaises(ValueError):
            summarize(rows[:-1], [])
        with self.assertRaises(ValueError):
            summarize(rows + [rows[0]], [])


def test_simulated_heldout_ordinary_route(tmp_path, monkeypatch):
    """Real ordinary Flask routes and persistent store; no real inference."""
    from test_document_ai_suggestion import MODEL, panel_at, request_data, suggest
    from test_control_panel_restricted_runtime import _auth
    from test_conversation_store_containment import snapshot
    from test_ea11a_local_chat_circuit import _citations
    from project_guardian.document_ingestion import DOCUMENT_ASSOCIATION_FIELD, digest
    from project_guardian.local_memory_chat import LocalOllama

    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", MODEL)
    attempts, observations, reviews = [], [], []
    active = {}

    def respond(model, method, path, payload=None):
        if path == "/api/tags":
            return {"models": [{"name": MODEL}]}
        if path == "/api/show":
            return {"model_info": {"general.architecture": "fixture"}}
        assert path == "/api/chat"
        started = time.perf_counter()
        attempt = {"case": active["case"], "arm": active["arm"], "failed": True,
                   "prompt_bytes": len(json.dumps(payload["messages"], ensure_ascii=False,
                                                   separators=(",", ":")).encode())}
        attempts.append(attempt)
        try:
            content = json.loads(payload["messages"][-1]["content"])
            if "context_bundle" in content:
                evidence = content["context_bundle"]["evidence"]
                active["evidence"] = evidence
                reply = json.dumps({"answer": evidence[0]["highlights"][0]["text"]
                                    if evidence else "UNSUPPORTED_FIXTURE_CLAIM",
                                    "citations": _citations(evidence)})
                attempt["failed"] = not evidence
            else:
                assert content == {"passage": active["passage"]}
                reply = active["suggestion"]
                attempt["failed"] = active["decision"] == "reject"
            return {"model": MODEL, "done": True, "message": {"content": reply}}
        finally:
            attempt["seconds"] = time.perf_counter() - started

    monkeypatch.setattr(LocalOllama, "_request", respond)
    for case in CASES:
        name, passage, alias, semantic, literal, decision = case
        raw, filename = passage.encode(), name + ".txt"
        for arm in ARMS:
            started = time.perf_counter()
            root = tmp_path / name / arm
            root.mkdir(parents=True)
            host = panel_at(root)
            active.update(case=name, arm=arm, passage=passage, decision=decision,
                          suggestion=("malformed" if decision == "reject" else json.dumps(
                              {"concept": name + "_procedure",
                               "aliases": ["maintenance"] if decision == "edit" else [alias],
                               "evidence": passage})))
            client = host.app.test_client()
            preview = client.post("/api/documents/preview", headers=_auth(host),
                                  data={"file": (io.BytesIO(raw), filename)})
            assert preview.status_code == 200
            assert preview.get_json()["preview"]["source_id"] == identity(case)["source_id"]
            links = None
            if arm == "manual":
                links = {"concept": name + "_procedure", "aliases": [alias]}
            elif arm == "ai_assisted":
                before = snapshot(root)
                response = suggest(host, request_data(raw=raw, filename=filename))
                assert snapshot(root) == before
                if decision == "reject":
                    assert response.status_code == 422
                    assert "suggestion" not in response.get_json()
                else:
                    assert response.status_code == 200, response.get_json()
                    suggestion = response.get_json()["suggestion"]
                    assert suggestion == json.loads(active["suggestion"])
                    links = {"concept": suggestion["concept"],
                             "aliases": [alias] if decision == "edit" else suggestion["aliases"]}
            data = {"file": (io.BytesIO(raw), filename), "preview_sha256": digest(raw)}
            if links:
                data[DOCUMENT_ASSOCIATION_FIELD] = json.dumps(
                    {"preview_sha256": digest(raw), "links": [dict(links, state="selected_existing")]})
            receipt = client.post("/api/documents", headers=_auth(host), data=data)
            assert receipt.status_code == 200, receipt.get_json()
            assert (DOCUMENT_ASSOCIATION_FIELD in receipt.get_json()["document"]) == bool(links)
            for phase in PHASES:
                if phase == "reopened":
                    host = panel_at(root)
                for query, question in (("semantic", semantic), ("literal", literal), ("negative", NEGATIVE)):
                    baseline = (root / "memory.json").read_bytes()
                    active["evidence"] = None
                    result = host.app.test_client().post("/api/chat", headers=_auth(host),
                        json={"message": question, "use_local_model": True})
                    observed = dict(result.get_json() or {}, status=result.status_code,
                                    memory_unchanged=(root / "memory.json").read_bytes() == baseline,
                                    evidence=active["evidence"])
                    outcome = score(observed, case, query != "negative")
                    observations.append({"case": name, "arm": arm, "phase": phase,
                                         "query": query, "outcome": outcome})
            reviews.append({"case": name, "arm": arm, "decision": decision if arm == "ai_assisted" else arm,
                            "association_saved": bool(links), "seconds": time.perf_counter() - started})
    totals = summarize(observations, attempts)
    # Emit full synthetic evidence before asserting the acceptance expectations.
    print(json.dumps({"observations": observations, "attempts": attempts,
                      "reviews": reviews, "totals": totals}, sort_keys=True))
    for row in observations:
        expected = ("correct_abstention" if row["query"] == "negative" else
                    "recall_miss" if row["query"] == "semantic" and
                    (row["arm"] == "untagged" or
                     (row["arm"] == "ai_assisted" and row["case"] == "workshop"))
                    else "correct_recall")
        assert row["outcome"] == expected, row
    assert totals["ai_assisted"]["model_attempts"] == totals["manual"]["model_attempts"] + len(CASES)
