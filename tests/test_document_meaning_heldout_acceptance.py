"""Synthetic acceptance harness. Scripted responses are not model-quality evidence."""
import hashlib
import io
import json
import math
import time
import unittest


ARMS = ("untagged", "manual", "ai_assisted")
PHASES = ("fresh", "reopened")
CASES = (
    ("orchard", "The saplings received drip water every Tuesday.",
     "irrigation", "Which irrigation did we record?", "What did we record about saplings and drip water?",
     "accept", "The saplings were inspected for drip marks."),
    ("kiln", "The kiln is switched off at sunset.",
     "evening shutdown", "Which evening shutdown did we record?", "What did we record about the kiln being switched off at sunset?",
     "edit", "The kiln was inspected at sunset."),
    ("workshop", "The lathe bearings require lithium grease.",
     "lubrication", "Which lubrication did we record?", "What did we record about lathe bearings and lithium grease?",
     "malformed", "The lathe bearings were inspected for rust."),
    ("archive", "The archive boxes are stored on cedar shelves.",
     "storage arrangement", "Which storage arrangement did we record?",
     "What did we record about archive boxes and cedar shelves?",
     "decline", "The archive boxes were moved for inspection."),
)
NEGATIVE = "Which upholstery did we record?"
NO_SUPPORT = ("I couldn't verify that answer against the current memory evidence. "
              "Please specify the project or the saved fact to check.")
QUERIES = ("semantic", "literal", "negative")


def competitor(case):
    return (case[0] + "_near_match", case[-1])


def identity(case):
    name, passage, *_ = case
    digest = hashlib.sha256(passage.encode()).hexdigest()
    source = "doc_" + digest
    return {"source_id": source, "chunk_id": source + ":document-v1:0",
            "revision": 1, "source_sha256": digest, "filename": name + ".txt", "page": 1}


def exact_source(row, gold):
    return (isinstance(row, dict) and type(row.get("revision")) is int and type(row.get("page")) is int
            and all(row.get(key) == value for key, value in gold.items()))


def exact_evidence(row, case):
    gold = identity(case)
    return (exact_source(row, gold)
            and row.get("highlights") == [{"highlight_id": gold["chunk_id"], "text": case[1]}])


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
        # A claimed abstention is not evidence of an actual abstention.
        if sources != [] or evidence != [] or reply != NO_SUPPORT:
            return "unsupported"
        return "recall_miss" if answerable else "correct_abstention"
    allowed = (case, competitor(case))
    if (not answerable or observation.get("kind") != "generated_local_model"
            or not isinstance(sources, list) or len(sources) != 1
            or not isinstance(evidence, list) or not 1 <= len(evidence) <= 2
            or not exact_source(sources[0], identity(case))
            or not all(any(exact_evidence(row, expected) for expected in allowed)
                       for row in evidence)
            or sum(exact_evidence(row, case) for row in evidence) != 1
            or sum(exact_evidence(row, competitor(case)) for row in evidence) != len(evidence) - 1
            or reply != case[1]):
        return "unsupported"
    return "correct_recall"


def query_keys():
    return {(c[0], arm, query, phase) for c in CASES for arm in ARMS
            for query in QUERIES for phase in PHASES}


def attempt_keys():
    return query_keys() | {(c[0], "ai_assisted", "suggestion", "intake") for c in CASES}


def key(row):
    return tuple(row[field] for field in ("case", "arm", "query", "phase"))


def validate_keys(rows, expected, label):
    keys = [key(row) for row in rows]
    if len(keys) != len(set(keys)) or set(keys) != expected:
        raise ValueError("missing, duplicate or unexpected " + label)


def summarize(rows, attempts):
    """Each scheduled query and suggestion has a unique, measured attempt."""
    validate_keys(rows, query_keys(), "query observations")
    validate_keys(attempts, attempt_keys(), "generation attempts")
    by_key = {key(row): row for row in rows}
    if any(row.get("outcome") not in ("correct_recall", "correct_abstention", "recall_miss",
                                       "unsupported", "workflow_failure") for row in rows):
        raise ValueError("missing or invalid scored outcome")
    for attempt in attempts:
        if (type(attempt.get("failed")) is not bool
                or type(attempt.get("prompt_bytes")) is not int or attempt["prompt_bytes"] <= 0
                or type(attempt.get("seconds")) not in (int, float)
                or not math.isfinite(attempt["seconds"]) or attempt["seconds"] < 0):
            raise ValueError("missing or invalid attempt metrics")
        row = by_key.get(key(attempt))
        if row is not None:
            outcome = row["outcome"]
            # Fixture gives an unsupported answer whenever the retrieved bundle is empty.
            if ((outcome == "correct_recall" and attempt["failed"])
                    or (outcome in ("correct_abstention", "recall_miss") and not attempt["failed"])):
                raise ValueError("generation failure flag inconsistent with scored result")
        else:
            decision = next(c[-2] for c in CASES if c[0] == attempt["case"])
            if attempt["failed"] != (decision == "malformed"):
                raise ValueError("suggestion failure flag inconsistent with fixture decision")
    totals = {}
    for arm in ARMS:
        selected = [r for r in rows if r["arm"] == arm]
        outcomes = {}
        for row in selected:
            outcome = row["outcome"]
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        verified = sum(
            all(by_key[(c[0], arm, query, phase)]["outcome"]
                == ("correct_abstention" if query == "negative" else "correct_recall")
                for phase in PHASES)
            for c in CASES for query in QUERIES)
        calls = [a for a in attempts if a["arm"] == arm]
        totals[arm] = {"queries": len(selected), "outcomes": outcomes,
                       "restart_verified_pairs": verified, "eligible_pairs": len(CASES) * len(QUERIES),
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
        obs = dict(self.obs, kind="memory_abstention", reply=NO_SUPPORT,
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

    def test_abstention_rejects_factual_and_partial_claims(self):
        for reply in ("The upholstery was red leather.",
                      "The orchard irrigation took place every Friday.",
                      NO_SUPPORT + " It was probably red.", "", "No verified evidence."):
            for answerable in (False, True):
                with self.subTest(reply=reply, answerable=answerable):
                    obs = dict(self.obs, kind="memory_abstention", reply=reply,
                               evidence=[], answer_sources=[])
                    self.assertEqual(score(obs, self.case, answerable), "unsupported")

    def test_competing_source_not_a_valid_citation(self):
        near = competitor(self.case)
        source = identity(near)
        evidence = self.obs["evidence"] + [
            dict(source, highlights=[{"highlight_id": source["chunk_id"], "text": near[1]}])]
        self.assertEqual(score(dict(self.obs, evidence=evidence), self.case, True), "correct_recall")
        self.assertEqual(score(dict(self.obs, evidence=evidence, answer_sources=[source],
                                    reply=near[1]), self.case, True), "unsupported")
        self.assertEqual(score(dict(self.obs, evidence=evidence + evidence[:1]), self.case, True),
                         "unsupported")

    def test_summary_denominator_and_failed_attempt(self):
        rows = [{"case": c[0], "arm": arm, "query": query, "phase": phase,
                 "outcome": "correct_abstention" if query == "negative" else "correct_recall"}
                for c in CASES for arm in ARMS for query in QUERIES for phase in PHASES]
        rows[1]["outcome"] = "recall_miss"
        attempts = [dict(case=k[0], arm=k[1], query=k[2], phase=k[3],
                         failed=(k[2] == "negative" or k == key(rows[1]) or
                                 (k[2] == "suggestion" and k[0] == "workshop")),
                         prompt_bytes=30, seconds=0.1) for k in sorted(attempt_keys())]
        result = summarize(rows, attempts)["untagged"]
        self.assertEqual((result["queries"], result["restart_verified_pairs"],
                          result["model_attempts"], result["failed_attempts"], result["prompt_bytes"]),
                         (24, 11, 24, 9, 720))
        self.assertIsNone(result["tokens"])
        for invalid_rows, invalid_attempts in (
                (rows[:-1], attempts), (rows + [rows[0]], attempts),
                (rows, []), (rows, attempts[:-1]), (rows, attempts + [attempts[0]]),
                (rows, attempts[:-1] + [dict(attempts[-1], phase="unexpected")]),
                (rows, attempts[:-1] + [dict(attempts[-1], prompt_bytes=0)]),
                (rows, attempts[:-1] + [dict(attempts[-1], seconds=float("nan"))]),
                (rows, attempts[:-1] + [dict(attempts[-1], failed=None)]),
                (rows, attempts[:-1] + [dict(attempts[-1], failed=not attempts[-1]["failed"])])):
            with self.assertRaises(ValueError):
                summarize(invalid_rows, invalid_attempts)


def test_simulated_heldout_ordinary_route(tmp_path, monkeypatch):
    """Real ordinary Flask routes and persistent store; no real inference."""
    from test_document_ai_suggestion import MODEL, panel_at, request_data, suggest
    from test_control_panel_restricted_runtime import _auth
    from test_conversation_store_containment import snapshot
    from test_ea11a_local_chat_circuit import _citations, NO_SUPPORT as CANONICAL_NO_SUPPORT
    assert NO_SUPPORT == CANONICAL_NO_SUPPORT
    from project_guardian.document_ingestion import DOCUMENT_ASSOCIATION_FIELD, digest
    from project_guardian.local_memory_chat import LocalOllama

    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", MODEL)
    attempts, observations, reviews = [], [], []
    active = {}
    duplicate_checks = []

    def respond(model, method, path, payload=None):
        if path == "/api/tags":
            return {"models": [{"name": MODEL}]}
        if path == "/api/show":
            return {"model_info": {"general.architecture": "fixture"}}
        assert path == "/api/chat"
        started = time.perf_counter()
        attempt = {"case": active["case"], "arm": active["arm"], "query": active["query"],
                   "phase": active["phase"], "failed": True,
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
                                    "citations": _citations(evidence[:1])})
                attempt["failed"] = not evidence
            else:
                assert content == {"passage": active["passage"]}
                reply = active["suggestion"]
                attempt["failed"] = active["decision"] == "malformed"
            return {"model": MODEL, "done": True, "message": {"content": reply}}
        finally:
            attempt["seconds"] = time.perf_counter() - started

    monkeypatch.setattr(LocalOllama, "_request", respond)
    for case in CASES:
        name, passage, alias, semantic, literal, decision, near_match = case
        raw, filename = passage.encode(), name + ".txt"
        for arm in ARMS:
            started = time.perf_counter()
            root = tmp_path / name / arm
            root.mkdir(parents=True)
            host = panel_at(root)
            active.update(case=name, arm=arm, passage=passage, decision=decision,
                          query="suggestion", phase="intake",
                          suggestion=("malformed" if decision == "malformed" else json.dumps(
                              {"concept": name + "_procedure",
                               "aliases": ["maintenance"] if decision == "edit" else [alias],
                               "evidence": passage})))
            client = host.app.test_client()
            preview = client.post("/api/documents/preview", headers=_auth(host),
                                  data={"file": (io.BytesIO(raw), filename)})
            assert preview.status_code == 200
            assert preview.get_json()["preview"]["source_id"] == identity(case)["source_id"]
            links = None
            suggestion_status = None
            suggestion_valid = False
            # Same distractor in every arm, with no approved alias.
            rival = client.post("/api/documents", headers=_auth(host),
                                data={"file": (io.BytesIO(near_match.encode()), name + "_near_match.txt")})
            assert rival.status_code == 200, rival.get_json()
            rival_receipt = rival.get_json()["document"]
            assert rival_receipt["source_id"] == identity(competitor(case))["source_id"]
            assert DOCUMENT_ASSOCIATION_FIELD not in rival_receipt
            if arm == "manual":
                links = {"concept": name + "_procedure", "aliases": [alias]}
            elif arm == "ai_assisted":
                before = snapshot(root)
                response = suggest(host, request_data(raw=raw, filename=filename))
                assert snapshot(root) == before
                suggestion_status = response.status_code
                if decision == "malformed":
                    assert response.status_code == 422
                    assert "suggestion" not in response.get_json()
                else:
                    assert response.status_code == 200, response.get_json()
                    suggestion = response.get_json()["suggestion"]
                    assert suggestion == json.loads(active["suggestion"])
                    suggestion_valid = True
                    if decision != "decline":
                        links = {"concept": suggestion["concept"],
                                 "aliases": [alias] if decision == "edit" else suggestion["aliases"]}
            data = {"file": (io.BytesIO(raw), filename), "preview_sha256": digest(raw)}
            if links:
                data[DOCUMENT_ASSOCIATION_FIELD] = json.dumps(
                    {"preview_sha256": digest(raw), "links": [dict(links, state="selected_existing")]})
            receipt = client.post("/api/documents", headers=_auth(host), data=data)
            assert receipt.status_code == 200, receipt.get_json()
            saved = receipt.get_json()["document"]
            assert saved["duplicate"] is False
            assert (DOCUMENT_ASSOCIATION_FIELD in saved) == bool(links)
            for phase in PHASES:
                if phase == "reopened":
                    host = panel_at(root)
                # Repeat the ordinary untagged upload, even for previously tagged sources.
                # Then attempt an unauthorized retag; neither operation may mutate the store.
                before_duplicate = snapshot(root)
                dup = host.app.test_client().post("/api/documents", headers=_auth(host),
                    data={"file": (io.BytesIO(raw), filename), "preview_sha256": digest(raw)})
                assert dup.status_code == 200, dup.get_json()
                assert dup.get_json()["document"] == dict(saved, duplicate=True)
                assert snapshot(root) == before_duplicate
                retag = host.app.test_client().post("/api/documents", headers=_auth(host),
                    data={"file": (io.BytesIO(raw), filename), "preview_sha256": digest(raw),
                          DOCUMENT_ASSOCIATION_FIELD: json.dumps({"preview_sha256": digest(raw),
                              "links": [{"concept": "new_tag", "aliases": ["replacement"],
                                         "state": "selected_existing"}]})})
                assert retag.status_code in (400, 409), retag.get_json()
                assert snapshot(root) == before_duplicate
                duplicate_checks.append({"case": name, "arm": arm, "phase": phase,
                                         "duplicate": True, "retag_status": retag.status_code,
                                         "unchanged": True})
                for query, question in (("semantic", semantic), ("literal", literal), ("negative", NEGATIVE)):
                    baseline = (root / "memory.json").read_bytes()
                    active.update(evidence=None, query=query, phase=phase)
                    result = host.app.test_client().post("/api/chat", headers=_auth(host),
                        json={"message": question, "use_local_model": True})
                    observed = dict(result.get_json() or {}, status=result.status_code,
                                    memory_unchanged=(root / "memory.json").read_bytes() == baseline,
                                    evidence=active["evidence"])
                    outcome = score(observed, case, query != "negative")
                    observations.append({"case": name, "arm": arm, "phase": phase,
                                         "query": query, "outcome": outcome,
                                         "evidence_ids": [row["source_id"] for row in active["evidence"] or []],
                                         "cited_ids": [row["source_id"] for row in observed.get("answer_sources", [])]})
            reviews.append({"case": name, "arm": arm, "decision": decision if arm == "ai_assisted" else arm,
                            "association_saved": bool(links), "suggestion_status": suggestion_status,
                            "suggestion_valid": suggestion_valid,
                            "suggestion_requests": int(arm == "ai_assisted"),
                            "review_actions": int(arm == "manual" or suggestion_valid),
                            "failed_suggestion_fallback": int(arm == "ai_assisted" and not suggestion_valid),
                            "save_actions": 1,
                            "alias_edits": int(arm == "ai_assisted" and decision == "edit"),
                            "seconds": time.perf_counter() - started})
    totals = summarize(observations, attempts)
    # Emit full synthetic evidence before asserting the acceptance expectations.
    print(json.dumps({"observations": observations, "attempts": attempts,
                      "reviews": reviews, "duplicate_checks": duplicate_checks, "totals": totals}, sort_keys=True))
    for row in observations:
        expected = ("correct_abstention" if row["query"] == "negative" else
                    "recall_miss" if row["query"] == "semantic" and
                    (row["arm"] == "untagged" or
                     (row["arm"] == "ai_assisted" and row["case"] in ("workshop", "archive")))
                    else "correct_recall")
        assert row["outcome"] == expected, row
        if row["query"] == "literal":
            case = next(c for c in CASES if c[0] == row["case"])
            assert set(row["evidence_ids"]) == {identity(case)["source_id"],
                                                 identity(competitor(case))["source_id"]}, row
            assert row["cited_ids"] == [identity(case)["source_id"]], row
    assert len(duplicate_checks) == len(CASES) * len(ARMS) * len(PHASES)
    assert len(reviews) == len(CASES) * len(ARMS)
    ai_reviews = {r["decision"]: r for r in reviews if r["arm"] == "ai_assisted"}
    assert set(ai_reviews) == {"accept", "edit", "decline", "malformed"}
    for decision, review in ai_reviews.items():
        valid = decision != "malformed"
        assert review["suggestion_status"] == (200 if valid else 422)
        assert review["suggestion_valid"] is valid
        assert review["association_saved"] is (decision in ("accept", "edit"))
        assert review["review_actions"] == int(valid)
        assert review["failed_suggestion_fallback"] == int(not valid)
        assert review["alias_edits"] == int(decision == "edit")
    assert totals["ai_assisted"]["model_attempts"] == totals["manual"]["model_attempts"] + len(CASES)
