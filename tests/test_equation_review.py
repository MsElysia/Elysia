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
