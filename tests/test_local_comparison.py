"""Real policy, retrieval and generation code. No live model/network."""
import json
from unittest.mock import patch

import pytest

from tools import local_comparison as bench
from project_guardian import local_memory_chat as chat


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("offline test attempted a connection")
    monkeypatch.setattr("http.client.HTTPConnection.connect", reject)
    monkeypatch.setattr("socket.socket.connect", reject)


def wire(calls, change=None):
    answers = {c.statement: c.expected for held in (False, True) for c in bench.cases(held)}

    def request(method, path, payload=None):
        if path == "/api/tags":
            return {"models": [{"name": name, "digest": digit * 64}
                               for name, digit in zip(bench.MODELS, "ab")]}
        if path == "/api/show":
            return {"model_info": {"general.architecture": "fixture"}}
        assert (method, path) == ("POST", "/api/chat")
        assert payload["format"] == "json"
        calls.append(payload)
        messages = payload["messages"]
        assert [m["role"] for m in messages] == ["system", "user"]
        assert not any(marker in json.dumps(messages) for marker in
                       ("private canary", "Superseded record", "memory.json", "expected"))
        data = json.loads(messages[1]["content"])
        row = data["record"]
        assert row["revision"] == 2
        answer = dict(value=answers[row["text"]], unit=data["unit"],
                      source_id=row["source_id"], revision=row["revision"])
        if change:
            change(answer, len(calls))
        return {"model": payload["model"], "done": True,
                "prompt_eval_count": 82, "eval_count": 20,
                "message": {"content": json.dumps(answer)}}
    return request


def test_default_no_generation(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["test"])
    bench.main()
    assert json.loads(capsys.readouterr().out)["model_calls"] == 0


def test_experiment_complete_and_matched():
    calls = []
    with patch.object(chat.LocalOllama, "_request", side_effect=wire(calls)), patch.object(
            chat, "project_context_for_destination", wraps=chat.project_context_for_destination) as gate:
        report = bench.compare()
    assert len(report["rows"]) == 80
    assert len(calls) == gate.call_count == 120
    assert len({c.args[1].request_id for c in gate.call_args_list}) == 120
    assert all(c.args[0] == "local-ollama" for c in gate.call_args_list)
    assert all(score == {"correct": 5} for score in report["scores"].values())
    assert report["model_digests"] == dict(zip(bench.MODELS, ["a" * 64, "b" * 64]))
    assert report["all_trials_comparable"]
    assert len(report["matched_results"]) == 8
    assert all(r["both_correct"] == 5 for r in report["matched_results"])
    assert len(bench.ARMS[report["suggestion"]]) == 1
    for row in report["rows"]:
        assert sum(m["limit"] for m in row["calls"]) == 512
        assert all(m["input_tokens"] == 82 and m["output_tokens"] == 20 for m in row["calls"])
    assert sum(p["options"]["num_predict"] for p in calls) == 80 * 512


@pytest.mark.parametrize("limit", [True, 0, -12, 513, 1.5, "1"])
def test_invalid_limit(limit):
    with pytest.raises(chat.ChatBoundaryError):
        chat.LocalOllama(bench.MODELS[0], output_limit=limit)


def test_ordinary_generation_unchanged_and_no_stale_meter():
    model = chat.LocalOllama(bench.MODELS[0])
    calls = []
    case = bench.cases(False)[0]
    with patch.object(model, "_request", side_effect=wire(calls)):
        model.generate(bench.prompt(case, {"text": case.statement, "source_id": "fact_x",
                                           "revision": 2}, "raw"), json_mode=True)
    assert calls[0]["options"]["num_predict"] == 512
    assert model.last_token_counts == (82, 20)
    assert model.last_generation_attempted
    with patch.object(model, "_request", return_value={"models": []}), pytest.raises(chat.ChatBoundaryError):
        model.generate([])
    assert model.last_token_counts == (None, None)
    assert not model.last_generation_attempted


@pytest.mark.parametrize("change,status", [
    (lambda a, i: a.update(value=1) if i == 2 else None, "disagree"),
    (lambda a, i: a.update(value=1), "wrong"),
    (lambda a, i: a.update(value=True), "invalid"),
    (lambda a, i: a.update(revision=1), "invalid"),
    (lambda a, i: a.update(source_id="fact_invented"), "invalid"),
    (lambda a, i: a.update(unit="feet"), "invalid"),
    (lambda a, i: a.update(command="unexpected"), "invalid"),
])
def test_no_unverified_result(tmp_path, change, status):
    case = bench.cases(False)[0]
    reopen, source = bench.fixture(tmp_path, case)
    calls = []
    with patch.object(chat.LocalOllama, "_request", side_effect=wire(calls, change)):
        row = bench.trial(case, reopen, source, "pair-01")
    assert row["status"] == status and row["answer"] is None
    assert len(calls) == 2 and calls[0]["model"] != calls[1]["model"]
    assert calls[0]["messages"][1] == calls[1]["messages"][1]


def test_missing_context_stops_before_transport(tmp_path):
    case = bench.cases(False)[3]
    reopen, source = bench.fixture(tmp_path, case)
    with patch.object(bench.runtime.RestrictedRuntimeAdapter, "current_fact_snapshots",
                      return_value=[]) as snapshot, patch.object(
            chat.LocalOllama, "_request") as wire_mock:
        row = bench.trial(case, reopen, source, "pair-01")
    assert row["status"] == "unavailable"
    snapshot.assert_called_once_with(verify_primary=True)
    wire_mock.assert_not_called()


def test_late_correction_cancels_publication(tmp_path):
    case = bench.cases(False)[0]
    reopen, source = bench.fixture(tmp_path, case)
    def interpose(answer, index):
        if index == 2:
            adapter = reopen()
            principal = next(iter(adapter._principals.values()))
            result = adapter.handle("POST", bench.runtime.API_PREFIX + f"/facts/{source}/corrections",
                                    {"X-Elysia-Identity": principal.identity, "X-Elysia-Token": principal.token},
                                    {"statement": "Cedar fence now needs 80 gallons."})
            assert result.status == 200
    with patch.object(chat.LocalOllama, "_request", side_effect=wire([], interpose)):
        row = bench.trial(case, reopen, source, "pair-10")
    assert row["status"] == "unavailable" and row["answer"] is None


def test_duplicate_and_incomplete_evidence():
    with pytest.raises(ValueError):
        bench.parse('{"value":1,"value":2}', bench.cases(False)[0], "fact_a")
    assert bench.recommendation([{"arm": "raw-0", "status": "unavailable"}]) is None


@pytest.mark.parametrize("metered", [False, True])
def test_missing_metadata_and_calibration_freeze(metered):
    calls = []
    reply = wire(calls)

    def transport(method, path, payload=None):
        result = reply(method, path, payload)
        if not metered:
            result.pop("eval_count", None)
        if path == "/api/chat" and len(calls) > 60:
            result["message"]["content"] = "{}"
        return result

    with patch.object(chat.LocalOllama, "_request", side_effect=transport):
        report = bench.compare()
    assert report["all_trials_comparable"] is metered
    if metered:
        assert report["suggestion"] is not None
        assert report["suggested_score"] == {"invalid": 5}
    else:
        assert report["suggestion"] is None and report["suggested_score"] is None
        assert all(item["output_tokens"] is None for item in report["costs"].values())
        assert all(r["unverified"] == 5 for r in report["matched_results"])
    assert report["costs"]["raw-0"]["attempts"] == 5
    assert report["costs"]["pair-01"]["attempts"] == 10


def test_no_cloud_or_download_when_inventory_is_incomplete(monkeypatch):
    monkeypatch.setattr("sys.argv", ["test", "--run-installed-local-models"])
    with patch.object(chat.LocalOllama, "_request", return_value={
            "models": [{"name": bench.MODELS[0], "remote_model": "cloud"}]}) as request:
        with pytest.raises(SystemExit, match="installed local"):
            bench.main()
    request.assert_called_once_with("GET", "/api/tags")


def test_over_budget_never_scores(tmp_path):
    case = bench.cases(True)[1]
    reopen, source = bench.fixture(tmp_path, case)
    reply = wire([])

    def transport(method, path, payload=None):
        result = reply(method, path, payload)
        if path == "/api/chat":
            result["eval_count"] = 257
        return result

    with patch.object(chat.LocalOllama, "_request", side_effect=transport):
        row = bench.trial(case, reopen, source, "pair-01")
    assert row["status"] == "over_budget" and len(row["calls"]) == 1
    assert row["answer"] is None


@pytest.mark.parametrize("issue", ["same", "missing", "duplicate", "malformed", "remote"])
def test_distinct_installed_identities_required_before_inference(issue):
    calls = []
    send = wire(calls)

    def transport(method, path, payload=None):
        data = send(method, path, payload)
        if path == "/api/tags":
            tags = data["models"]
            if issue == "same":
                tags[1]["digest"] = "sha256:" + tags[0]["digest"]
            elif issue == "missing":
                del tags[0]["digest"]
            elif issue == "duplicate":
                tags.append(dict(tags[1]))
            elif issue == "malformed":
                tags[1]["digest"] = "abc"
            else:
                tags[1]["remote_host"] = "fixture"
        return data

    with patch.object(chat.LocalOllama, "_request", side_effect=transport), pytest.raises(chat.ChatBoundaryError):
        bench.compare()
    assert not calls


@pytest.mark.parametrize("stage", ["worker", "phase", "last"])
def test_catalog_change_invalidates_even_an_otherwise_perfect_run(stage):
    calls = []
    send = wire(calls)
    seen = 0

    def transport(method, path, payload=None):
        nonlocal seen
        data = send(method, path, payload)
        if path == "/api/tags":
            seen += 1
            # An isolated mismatch on the worker's own lookup, a swap after
            # calibration, or a change while the last answer is being made.
            if ((stage == "worker" and seen == 2)
                    or (stage == "phase" and len(calls) >= 60)
                    or (stage == "last" and len(calls) == 120)):
                data["models"][0]["digest"] = "c" * 64
        return data

    with patch.object(chat.LocalOllama, "_request", side_effect=transport), pytest.raises(chat.ChatBoundaryError):
        bench.compare()
    assert len(calls) == {"worker": 0, "phase": 60, "last": 120}[stage]


def test_unavailable_metadata_does_not_count_as_a_generation(tmp_path):
    case = bench.cases(True)[0]
    reopen, source = bench.fixture(tmp_path, case)
    calls = []
    send = wire(calls)

    def transport(method, path, payload=None):
        if path == "/api/show":
            raise chat.ChatBoundaryError("metadata unavailable")
        return send(method, path, payload)

    with patch.object(chat.LocalOllama, "_request", side_effect=transport):
        row = bench.trial(case, reopen, source, "pair-01")
    assert row["status"] == "unavailable"
    assert not calls and not row["calls"]


@pytest.mark.parametrize("route,step,count", [
    ("/api/show", 0, 0), ("/api/show", 1, 1), ("/api/chat", 1, 2)])
@pytest.mark.parametrize("edit", ["correction", "match", "unrelated"])
def test_matching_set_rechecked_at_send_and_return(tmp_path, route, step, count, edit):
    case = bench.cases(True)[0]
    reopen, source = bench.fixture(tmp_path, case)
    calls, writes = [], []
    send = wire(calls)

    def transport(method, path, payload=None):
        if path == route and len(calls) == step and not writes:
            store = reopen()
            who = next(iter(store._principals.values()))
            target = bench.runtime.API_PREFIX + "/facts"
            if edit == "correction":
                target += f"/{source}/corrections"
            fact = ("Orchids prefer shade." if edit == "unrelated"
                    else "Porch tiles fill 11 rows of 4 tiles plus 6 spares.")
            result = store.handle("POST", target,
                                  {"X-Elysia-Identity": who.identity, "X-Elysia-Token": who.token},
                                  {"statement": fact})
            assert result.status in (200, 201)
            writes.append(result.status)
        return send(method, path, payload)

    with patch.object(chat.LocalOllama, "_request", side_effect=transport):
        row = bench.trial(case, reopen, source, "pair-01")
    assert len(writes) == 1
    if edit == "unrelated":
        assert row["status"] == "correct" and len(calls) == 2
    else:
        assert row["status"] == "unavailable" and row["answer"] is None
        assert len(row["calls"]) == len(calls) == count


@pytest.mark.parametrize("first,second,effect,status", [
    (0, 0, "correct_kept", "correct"),
    (0, 1, "correct_rejected", "disagree"),
    (1, 0, "error_caught", "disagree"),
    (1, 2, "different_errors", "disagree"),
    (1, 1, "same_error", "wrong"),
])
def test_blind_check_separates_wrong_agreement_and_lost_answers(
        tmp_path, first, second, effect, status):
    case = bench.cases(True)[2]
    reopen, source = bench.fixture(tmp_path, case)
    calls = []

    def change(answer, index):
        answer["value"] += (first, second)[index - 1]

    with patch.object(chat.LocalOllama, "_request", side_effect=wire(calls, change)):
        row = bench.trial(case, reopen, source, "pair-01")
    assert row["status"] == status and bench.review_effect(row) == effect
    assert (row["answer"] is not None) == (status == "correct")
    assert calls[0]["messages"][1] == calls[1]["messages"][1]


def test_rotated_case_matching_and_missing_meters():
    rows = []
    for i, case in enumerate(bench.cases(True)):
        names = list(bench.ARMS)
        for arm in names[i:] + names[:i]:
            correct = (arm, i) in {("repeat-0", 0), ("pair-01", 1), ("pair-01", 2),
                                    ("repeat-0", 2), ("pair-01", 4)}
            rows.append({"domain": case.domain, "arm": arm,
                         "status": "correct" if correct else "wrong",
                         "output_budget_verified": (arm, i) != ("repeat-0", 4)})
    comparison = next(r for r in bench.matched_results(rows) if r["candidate"] == "pair-01"
                      and r["control"] == "repeat-0")
    assert comparison == {"candidate": "pair-01", "control": "repeat-0", "candidate_only": 1,
                          "control_only": 1, "both_correct": 1, "neither_correct": 1, "unverified": 1}


def test_incomplete_calibration_and_evaluation_cannot_vote():
    rows = [{"domain": c.domain, "phase": "calibration", "arm": "raw-1",
             "status": "correct", "output_budget_verified": True} for c in bench.cases(False)]
    assert bench.recommendation(rows) == "raw-1"
    assert bench.recommendation(rows[:-1]) is None
    assert bench.recommendation(rows[:-1] + rows[:1]) is None
    assert bench.recommendation([dict(r, phase="evaluation") for r in rows]) is None
    rows[1]["output_budget_verified"] = False
    assert bench.recommendation(rows) is None


def test_unusable_generation_still_counts_attempt_and_cost(tmp_path):
    case = bench.cases(False)[4]
    reopen, source = bench.fixture(tmp_path, case)
    send = wire([])

    def transport(method, path, payload=None):
        data = send(method, path, payload)
        if path == "/api/chat":
            data["done"] = False
        return data

    with patch.object(chat.LocalOllama, "_request", side_effect=transport):
        row = bench.trial(case, reopen, source, "raw-0")
    assert not bench.comparable(row) and row["status"] == "unavailable"
    assert len(row["calls"]) == 1 and row["calls"][0]["output_tokens"] == 20


@pytest.mark.parametrize("failure", ["connect", "send"])
def test_generation_accounting_starts_with_http_request(tmp_path, failure):
    case = bench.cases(True)[0]
    reopen, source = bench.fixture(tmp_path, case)
    original = chat.LocalOllama._request
    metadata = wire([])

    def transport(model, method, path, payload=None):
        if path == "/api/chat":
            return original(model, method, path, payload)
        return metadata(method, path, payload)

    with patch.object(chat.LocalOllama, "_request", transport), patch(
            "http.client.HTTPConnection") as connection:
        client = connection.return_value
        if failure == "connect":
            client.connect.side_effect = OSError("before sending")
        client.request.side_effect = OSError("during send")
        row = bench.trial(case, reopen, source, "raw-0")
        assert row["status"] == "unavailable"
        assert len(row["calls"]) == client.request.call_count == int(failure == "send")


@pytest.mark.parametrize("reason,accepted", [("stop", True), (None, False), ("length", False), ("load", False)])
def test_real_transport_completion_and_attempt_meters(tmp_path, reason, accepted):
    """A real strict client runs its request path against intercepted HTTP."""
    case = bench.cases(False)[0]
    reopen, source = bench.fixture(tmp_path, case)
    calls = []
    scripted = wire(calls)

    def respond(method, path, body=None, headers=None):
        data = scripted(method, path, json.loads(body) if body else None)
        if path == "/api/chat":
            data["done_reason"] = reason
        response.read.return_value = json.dumps(data).encode()

    with patch("http.client.HTTPConnection") as connection:
        client = connection.return_value
        response = client.getresponse.return_value
        response.status = 200
        client.request.side_effect = respond
        row = bench.trial(case, reopen, source, "raw-0")

    assert all(c.args[:2] == ("127.0.0.1", 11434) for c in connection.call_args_list)
    assert [c.args[1] for c in client.request.call_args_list] == [
        "/api/tags", "/api/show", "/api/chat", * (["/api/tags"] if accepted else [])
    ]
    assert len(calls) == len(row["calls"]) == 1
    assert row["calls"][0]["limit"] == calls[0]["options"]["num_predict"] == 512
    assert row["calls"][0]["input_tokens"] == 82
    assert row["calls"][0]["output_tokens"] == 20
    assert row["status"] == ("correct" if accepted else "unavailable")
    assert bench.comparable(row) is accepted


@pytest.mark.parametrize("arm,step,route", [
    ("raw-0", 0, "/api/show"), ("raw-0", 0, "/api/chat"),
    ("pair-01", 1, "/api/show"), ("pair-10", 1, "/api/chat"),
])
@pytest.mark.parametrize("added_id", ["0000000000000001", "ffffffffffffffff"])
@pytest.mark.parametrize("edit", ["duplicate", "different_match", "unrelated"])
def test_distinct_duplicate_identity_before_dedup(tmp_path, arm, step, route, added_id, edit):
    from types import SimpleNamespace

    ids = iter(("1000000000000000", "2000000000000000", added_id))
    uuid = SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(ids)))
    case = bench.cases(True)[0]
    calls, writes = [], []
    added_statement = {"duplicate": case.statement,
                       "different_match": "Porch tiles fill 11 rows of 4 tiles plus 6 spares.",
                       "unrelated": "Orchids prefer shade."}[edit]
    with patch.object(bench.runtime, "uuid", uuid):
        reopen, source = bench.fixture(tmp_path, case)
        scripted = wire(calls)

        def respond(method, path, body=None, headers=None):
            if path == route and len(calls) == step and not writes:
                store = reopen()
                who = next(iter(store._principals.values()))
                result = store.handle("POST", bench.runtime.API_PREFIX + "/facts",
                                      {"X-Elysia-Identity": who.identity, "X-Elysia-Token": who.token},
                                      {"statement": added_statement})
                assert result.status == 201 and result.body["persistence_verified"]
                writes.append(result.body["fact"]["fact_id"])
                current = reopen().current_fact_snapshots(verify_primary=True)
                assert {f["fact_id"] for f in current} == {
                    "fact_1000000000000000", source, "fact_" + added_id}
                assert {f["fact_id"] for f in current if f["statement"] == case.statement} == (
                    {source, "fact_" + added_id} if edit == "duplicate" else {source})
                assert {f["revision"] for f in current if f["fact_id"] == source} == {2}
            data = scripted(method, path, json.loads(body) if body else None)
            if path == "/api/chat":
                data["done_reason"] = "stop"
            response.read.return_value = json.dumps(data).encode()

        with patch("http.client.HTTPConnection") as connection:
            client = connection.return_value
            response = client.getresponse.return_value
            response.status = 200
            client.request.side_effect = respond
            row = bench.trial(case, reopen, source, arm)
        assert all(c.args[:2] == ("127.0.0.1", 11434) for c in connection.call_args_list)
    assert writes == ["fact_" + added_id]
    # The normal context is deliberately deduplicated; this is not a chat defect.
    ordinary = chat.build_context_from_adapter(reopen(), case.request, {})["evidence"]
    if edit == "duplicate":
        assert [r["source_id"] for r in ordinary] == [min(source, writes[0])]
    elif edit == "different_match":
        assert {r["source_id"] for r in ordinary} == {source, writes[0]}
    else:
        assert [r["source_id"] for r in ordinary] == [source]
    if edit == "unrelated":
        expected_attempts = len(bench.ARMS[arm])
        assert row["status"] == "correct" and row["source_id"] == source
        assert row["revision"] == 2 and bench.comparable(row)
    else:
        expected_attempts = step + int(route == "/api/chat")
        assert row["status"] == "unavailable"
        assert row["answer"] is row["source_id"] is row["revision"] is None
        assert not bench.comparable(row)
    assert len(row["calls"]) == len(calls) == expected_attempts
    assert all(c["input_tokens"] == 82 and c["output_tokens"] == 20 for c in row["calls"])
