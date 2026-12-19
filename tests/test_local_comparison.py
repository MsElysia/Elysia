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
            return {"models": [{"name": m} for m in bench.MODELS]}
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
    with patch.object(model, "_request", return_value={"models": []}), pytest.raises(chat.ChatBoundaryError):
        model.generate([])
    assert model.last_token_counts == (None, None)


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
    with patch.object(chat, "build_context_from_adapter", return_value={"evidence": []}), patch.object(
            chat.LocalOllama, "_request") as wire_mock:
        row = bench.trial(case, reopen, source, "pair-01")
    assert row["status"] == "unavailable"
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


def test_missing_metadata_and_calibration_freeze():
    calls = []
    reply = wire(calls)

    def transport(method, path, payload=None):
        result = reply(method, path, payload)
        result.pop("eval_count", None)
        if path == "/api/chat" and len(calls) > 60:
            result["message"]["content"] = "{}"
        return result

    with patch.object(chat.LocalOllama, "_request", side_effect=transport):
        report = bench.compare()
    assert report["suggestion"] is not None
    assert report["suggested_score"] == {"invalid": 5}
    assert all(item["output_tokens"] is None for item in report["costs"].values())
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
