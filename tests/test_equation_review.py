"""Blind proposals, disposable corrected records, no live model."""
from dataclasses import replace
import json
from unittest.mock import patch

import pytest

from tools import local_comparison as b
from test_local_comparison import offline, wire


def proposal_transport(calls, numbers, meter=18):
    metadata = wire(calls)

    def request(method, path, payload=None):
        if path != "/api/chat":
            return metadata(method, path, payload)
        calls.append(payload)
        question = json.loads(payload["messages"][1]["content"])
        record = question["record"]
        assert record["revision"] == 2 and "expected" not in question
        answer = {"value": numbers[(len(calls) - 1) % len(numbers)], "unit": question["unit"],
                  "revision": 2, "source_id": record["source_id"]}
        return {"model": payload["model"], "done": True, "eval_count": meter,
                "message": {"content": json.dumps(answer)}}
    return request


@pytest.mark.parametrize("values,effect,selected", [
    ((55, 48), "recovered", 48), ((48, 55), "retained", 48),
    ((48, 48), "confirmed", 48), ((55, 55), "withheld", None),
    ((55, 49), "withheld", None), ((True, 48), "ineligible", None),
])
def test_selection_without_extra_calls(tmp_path, values, effect, selected):
    case = b.equation_cases(True)[0]
    reopen, source = b.fixture(tmp_path, case)
    calls = []
    with patch.object(b.chat.LocalOllama, "_request", side_effect=proposal_transport(calls, values)):
        row = b.trial(case, reopen, source, "pair-01", equations=True)
    assert len(calls) == 2 and [c["options"]["num_predict"] for c in calls] == [256, 256]
    assert calls[0]["messages"][1] == calls[1]["messages"][1]
    assert row["equation_review"]["effect"] == effect
    assert row["equation_review"]["value"] == selected
    if selected is not None:
        assert row["equation_review"]["source_id"] == source
        assert row["equation_review"]["revision"] == 2
    if values[0] == 55:
        assert row["answer"] is None  # original agreement score remains independent


def test_label_is_never_the_selector(tmp_path):
    case = replace(b.equation_cases(True)[0], expected=55)
    reopen, source = b.fixture(tmp_path, case)
    with patch.object(b.chat.LocalOllama, "_request", side_effect=proposal_transport([], [55, 48])):
        review = b.trial(case, reopen, source, "repeat-0", equations=True)["equation_review"]
    assert review["value"] == 48 and review["correct"] is False


@pytest.mark.parametrize("meter", [None, 0, 257])
def test_unverified_cost_blocks_selection(tmp_path, meter):
    case = b.equation_cases(True)[0]
    reopen, source = b.fixture(tmp_path, case)
    with patch.object(b.chat.LocalOllama, "_request", side_effect=proposal_transport([], [55, 48], meter)):
        row = b.trial(case, reopen, source, "pair-10", equations=True)
    assert row["equation_review"] == {"effect": "ineligible", "value": None}


@pytest.mark.parametrize("expression", ["1/3", "5**2", "7+1 # ignored", "1.5", "5; 8", "x", "7*9 extra"])
def test_reject_unsupported_expressions(expression):
    with pytest.raises(b.chat.ChatBoundaryError):
        b.equation_value("Porch tiles", "tiles", f"Porch tiles [tiles] = {expression}")


def test_offline_host_control(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["test", "--equations"])
    with patch.object(b.chat.LocalOllama, "_request", side_effect=AssertionError):
        b.main()
    result = json.loads(capsys.readouterr().out)
    assert result["model_calls"] == 0 and result["host_correct"] == result["cases"] == 10


def test_full_comparison_does_not_rescore_recovery_as_model_success():
    calls = []
    responses = proposal_transport(calls, [55, 48])
    with patch.object(b.chat.LocalOllama, "_request", side_effect=responses):
        result = b.compare(equations=True)
    assert len(calls) == 120 and len(result["rows"]) == 80
    assert result["suite"] == "explicit_integer_formulas"
    assert result["suggestion"] is None
    assert len(result["matched_results"]) == 8
    assert result["host_control"] == {phase: {"cases": 5, "correct": 5, "model_calls": 0}
                                      for phase in ("calibration", "evaluation")}
    for arm, order in b.ARMS.items():
        assert sum(result["equation_effects"][arm].values()) == 5
        if len(order) == 2:
            assert result["scores"][arm] == {"disagree": 5}
            assert result["equation_effects"][arm]["withheld"] == 4
            assert sum(result["equation_effects"][arm].get(k, 0)
                       for k in ("recovered", "retained")) == 1


def test_changed_operand_not_a_lookup_or_hidden_answer(tmp_path):
    case = replace(b.equation_cases(True)[0], statement="Porch tiles [tiles] = 13 * (4 + 3)",
                   expected=91)
    reopen, source = b.fixture(tmp_path, case)
    with patch.object(b.chat.LocalOllama, "_request", side_effect=proposal_transport([], [48, 91])):
        row = b.trial(case, reopen, source, "pair-10", equations=True)
    assert row["equation_review"]["value"] == 91
    assert row["equation_review"]["correct"] is True


def test_invalidated_at_final_reopen_stops_selection(tmp_path):
    case = b.equation_cases(True)[0]
    reopen, source = b.fixture(tmp_path, case)
    calls = []
    checked = b.evidence
    after = []

    def late(*args):
        if len(calls) == 2:
            after.append(True)
            if len(after) == 2:
                raise b.chat.ChatBoundaryError("source changed")
        return checked(*args)

    with patch.object(b.chat.LocalOllama, "_request", side_effect=proposal_transport(calls, [55, 48])), \
            patch.object(b, "evidence", side_effect=late):
        row = b.trial(case, reopen, source, "pair-01", equations=True)
    assert len(after) == 2
    assert row["equation_review"] == {"effect": "ineligible", "value": None}


@pytest.mark.parametrize("label,unit,statement", [
    ("Porch tiles", "tiles", "Porch boards [tiles] = 8 * 6"),
    ("Porch tiles", "tiles", "Porch tiles [feet] = 8 * 6"),
    ("", "tiles", " [tiles] = 48"),
    ("Porch tiles", "", "Porch tiles [] = 48"),
    ("Porch tiles", "tiles", "Porch tiles [tiles] = "),
    ("Porch tiles", "tiles", "Porch tiles [tiles] =    "),
    ("Porch tiles", "tiles", "Porch tiles [tiles] = 10**9999999"),
    ("Porch tiles", "tiles", "Porch tiles [tiles] = 1000000000001"),
    ("Porch tiles", "tiles", "Porch tiles [tiles] = 1000000 * 1000001"),
    ("Porch tiles", "tiles", "Porch tiles [tiles] = " + "+".join(["1"] * 15)),
    ("Porch tiles", "tiles", "Porch tiles [tiles] = " + " " * 121 + "1"),
])
def test_invalid_formula_identity_grammar_and_limits(label, unit, statement):
    with pytest.raises(b.chat.ChatBoundaryError):
        b.equation_value(label, unit, statement)


@pytest.mark.parametrize("expression,value", [("0", 0), ("-4 * (3 + 2)", -20),
                                               ("1000000 * 1000000", 10**12)])
def test_valid_bounds_and_signed_integer(expression, value):
    assert b.equation_value("Porch tiles", "tiles", f"Porch tiles [tiles] = {expression}") == value


def test_bad_saved_formula_refuses_before_any_model_attempt(tmp_path):
    case = replace(b.equation_cases(True)[0], statement="Porch tiles [tiles] = 8 / 6")
    reopen, source = b.fixture(tmp_path, case)
    with patch.object(b.chat.LocalOllama, "_request") as transport:
        row = b.trial(case, reopen, source, "raw-0", equations=True)
    transport.assert_not_called()
    assert row["status"] == "unavailable" and row["equation_review"] == {"effect": "ineligible", "value": None}


@pytest.mark.parametrize("arm,number,effect", [("raw-0", 48, "single_verified"), ("raw-1", 55, "withheld")])
def test_single_verified_proposal(tmp_path, arm, number, effect):
    case = b.equation_cases(True)[0]
    reopen, source = b.fixture(tmp_path, case)
    calls = []
    with patch.object(b.chat.LocalOllama, "_request", side_effect=proposal_transport(calls, [number])):
        row = b.trial(case, reopen, source, arm, equations=True)
    assert len(calls) == 1 and row["equation_review"]["effect"] == effect
    assert row["equation_review"]["value"] == (48 if number == 48 else None)


@pytest.mark.parametrize("field,bad", [("unit", "feet"), ("source_id", "fact_wrong"),
                                         ("revision", 1), ("revision", True), ("value", True),
                                         ("value", "48")])
def test_wrong_proposal_contract_never_recovers(tmp_path, field, bad):
    case = b.equation_cases(True)[0]
    reopen, source = b.fixture(tmp_path, case)
    calls = []
    transport = proposal_transport(calls, [48, 48])
    def invalid(method, path, payload=None):
        response = transport(method, path, payload)
        if path == "/api/chat" and len(calls) == 2:
            parsed = json.loads(response["message"]["content"])
            parsed[field] = bad
            response["message"]["content"] = json.dumps(parsed)
        return response
    with patch.object(b.chat.LocalOllama, "_request", side_effect=invalid):
        row = b.trial(case, reopen, source, "pair-01", equations=True)
    assert row["status"] == "invalid" and len(calls) == 2
    assert row["equation_review"] == {"effect": "ineligible", "value": None}


@pytest.mark.parametrize("failure", ["connect", "send", "length", "not_done"])
def test_http_failure_withholds_review_and_truthful_attempts(tmp_path, failure):
    case = b.equation_cases(True)[0]
    reopen, source = b.fixture(tmp_path, case)
    calls = []
    transport = proposal_transport(calls, [48])
    with patch("http.client.HTTPConnection") as connection:
        client = connection.return_value
        response = client.getresponse.return_value
        response.status = 200
        def respond(method, path, body=None, headers=None):
            if path == "/api/chat" and failure == "send":
                raise OSError("during send")
            data = transport(method, path, json.loads(body) if body else None)
            if path == "/api/chat":
                data["done_reason"] = "length" if failure == "length" else "stop"
                data["done"] = failure != "not_done"
            response.read.return_value = json.dumps(data).encode()
        client.request.side_effect = respond
        if failure == "connect":
            client.connect.side_effect = [None, None, OSError("before send")]
        row = b.trial(case, reopen, source, "raw-0", equations=True)
    assert row["status"] == "unavailable"
    assert row["equation_review"] == {"effect": "ineligible", "value": None}
    assert len(row["calls"]) == int(failure != "connect")
    if failure in ("length", "not_done"):
        assert row["calls"][0]["output_tokens"] == 18
    elif failure == "send":
        assert row["calls"][0]["output_tokens"] is None


@pytest.mark.parametrize("stage", ["show", "chat", "final", "calculation"])
@pytest.mark.parametrize("edit", ["duplicate", "correction", "unrelated"])
def test_formula_current_source_through_final_host_review(tmp_path, stage, edit):
    from types import SimpleNamespace
    ids = iter(("1000000000000000", "2000000000000000", "ffffffffffffffff"))
    uuid = SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(ids)))
    case = b.equation_cases(True)[0]
    calls, writes, final_checks = [], [], []
    original_evidence, original_value = b.evidence, b.equation_value
    with patch.object(b.runtime, "uuid", uuid):
        reopen, source = b.fixture(tmp_path, case)
        def mutate():
            if writes:
                return
            store = reopen()
            principal = next(iter(store._principals.values()))
            route = b.runtime.API_PREFIX + "/facts"
            if edit == "correction":
                route += "/" + source + "/corrections"
            statement = {"duplicate": case.statement,
                         "correction": "Porch tiles [tiles] = 11 * 6",
                         "unrelated": "Orchids prefer shade."}[edit]
            result = store.handle("POST", route, {"X-Elysia-Identity": principal.identity,
                                                 "X-Elysia-Token": principal.token},
                                  {"statement": statement})
            assert result.status == (200 if edit == "correction" else 201)
            assert result.body["persistence_verified"]
            writes.append(result.status)
        script = proposal_transport(calls, [48, 48])
        def respond(method, path, body=None, headers=None):
            if stage in ("show", "chat") and path == "/api/" + stage and len(calls) == 1:
                mutate()
            data = script(method, path, json.loads(body) if body else None)
            if path == "/api/chat":
                data["done_reason"] = "stop"
            response.read.return_value = json.dumps(data).encode()
        def check(*args):
            if len(calls) == 2:
                final_checks.append(True)
                if stage == "final" and len(final_checks) == 2:
                    mutate()
            return original_evidence(*args)
        def calculate(*args):
            value = original_value(*args)
            if stage == "calculation" and len(calls) == 2:
                mutate()
            return value
        with patch("http.client.HTTPConnection") as connection,                 patch.object(b, "evidence", side_effect=check),                 patch.object(b, "equation_value", side_effect=calculate):
            client = connection.return_value
            response = client.getresponse.return_value
            response.status = 200
            client.request.side_effect = respond
            row = b.trial(case, reopen, source, "pair-10", equations=True)
        assert all(c.args[:2] == ("127.0.0.1", 11434) for c in connection.call_args_list)
    assert len(writes) == 1
    if edit == "unrelated":
        assert row["status"] == "correct" and row["equation_review"]["effect"] == "confirmed"
        assert row["equation_review"]["value"] == 48 and len(row["calls"]) == 2
    else:
        assert row["status"] == "unavailable" and not b.comparable(row)
        assert row["answer"] is row["source_id"] is row["revision"] is None
        assert row["equation_review"] == {"effect": "ineligible", "value": None}
        assert len(row["calls"]) == (1 if stage == "show" else 2)
