"""A shared procedure advises. The local host supplies and validates all amounts."""
from decimal import Inexact, ROUND_UP, localcontext
import json
from pathlib import Path
import sys
import types

import pytest

# Keep the same offline import boundary as test_capability_composition.
if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "project_guardian")]
    package.__package__ = "project_guardian"
    sys.modules["project_guardian"] = package

from project_guardian.capability_composition import CompositionError, evaluate_inclusion
from project_guardian import cooperation


def calculate(method="exclude_once", **kwargs):
    args = dict(packet=cooperation.export_method(method), total="320",
                component="10", rate="20", included=None)
    return evaluate_inclusion(**{**args, **kwargs})


@pytest.mark.parametrize("method,total,part,rate,expected", [
    ("exclude_once", "320", "10", "20", [("310", "6200.00"), ("320", "6400.00")]),
    ("exclude_once", "8.5", "0.25", "18", [("8.25", "148.50"), ("8.5", "153.00")]),
    ("include_once", "37", "4", "12.35", [("37", "456.95"), ("41", "506.35")]),
])
def test_single_clarification_then_compute_fence_shift_or_tickets(
        method, total, part, rate, expected, monkeypatch):
    monkeypatch.setattr("socket.socket.connect", lambda *_: pytest.fail("unexpected network"))
    inputs = dict(total=total, component=part, rate=rate)
    pending = calculate(method, **inputs)
    assert pending["status"] == "needs_input" and pending["amount_usd"] is None
    assert pending["question"] and pending["review"]["decision"] == "ask"
    assert json.loads(json.dumps(pending)) == pending
    assert len(pending["scenarios"]) == 2
    for included, (quantity, amount), scenario in zip((True, False), expected, pending["scenarios"]):
        assert scenario == {"included": included, "quantity": quantity, "amount_usd": amount}
        answer = calculate(method, **inputs, included=included)
        assert answer["status"] == "calculated" and answer["question"] is None
        assert answer["amount_usd"] == amount
        assert answer["scenarios"] == [scenario]


@pytest.mark.parametrize("args,expected", [
    ({"component": "0"}, "6400.00"),
    ({"rate": "0"}, "0.00"),
    ({"total": "1", "component": "0.01", "rate": "0.10"}, "0.10"),
])
def test_no_clarification_when_cent_amount_is_certain(args, expected):
    result = calculate(**args)
    assert result["status"] == "calculated"
    assert result["question"] is None and result["amount_usd"] == expected
    assert len(result["scenarios"]) == 2


def test_one_rounding_at_final_cent_independent_of_callers_decimal_context():
    with localcontext() as ctx:
        ctx.prec = 3
        ctx.rounding = ROUND_UP
        ctx.traps[Inexact] = True
        result = calculate(total="1.01", component="0.02", rate="0.50")
        assert [s["amount_usd"] for s in result["scenarios"]] == ["0.50", "0.50"]
        assert calculate(total="9999999.99", rate="1", included=False)["amount_usd"] == "9999999.99"
        assert ctx.prec == 3 and ctx.traps[Inexact] and not ctx.flags[Inexact]


@pytest.mark.parametrize("bad", [
    None, 0, 1.0, True, [], {}, "", "-1", "+1", " 2", "3 ", "1e2", "1,000", "5.",
    ".9", "0.001", "NaN", "Infinity", "３", "１.2", "10000000",
    pytest.param("9" * 10000, id="oversized"),
])
def test_strict_plain_decimal_input(bad):
    for key in ("total", "component", "rate"):
        with pytest.raises(CompositionError):
            calculate(**{key: bad})


@pytest.mark.parametrize("bad", [0, 1, 1.0, "", "false", [], {}])
def test_only_explicit_boolean_or_unknown(bad):
    with pytest.raises(ValueError):
        calculate(included=bad)


@pytest.mark.parametrize("method", ["exclude_once", "include_once"])
def test_contradictory_or_out_of_range_totals_are_withheld(method):
    for included in (True, None):
        with pytest.raises(CompositionError):
            calculate(method, total="1", component="2", included=included)
    assert calculate(method, total="1", component="2", included=False)["status"] == "calculated"
    with pytest.raises(CompositionError):
        calculate(method, total="5000000", rate="2")
    # 9,999,999.9978 fits before cent rounding but 10,000,000.00 does not.
    with pytest.raises(CompositionError):
        calculate(method, total="925069.38", component="0", rate="10.81", included=True)


def test_reject_invalid_packet_and_contradictory_advice(monkeypatch):
    with pytest.raises(ValueError):
        calculate(packet="{}")
    monkeypatch.setattr(cooperation, "review_method", lambda *a, **k: {
        "method": "exclude_once", "decision": "add"})
    with pytest.raises(CompositionError):
        calculate(included=True)


def test_integer_cents_oracle_for_both_methods_and_all_inclusion_states():
    # Inputs are hundredths; the product is ten-thousandths of USD.
    # Python integer divmod implements independent ties-to-even rounding.
    def money(quantity, rate):
        cents, rem = divmod(quantity * rate, 100)
        cents += int(rem > 50 or (rem == 50 and cents % 2 == 1))
        return f"{cents // 100}.{cents % 100:02d}"
    def decimal_string(n):
        return f"{n // 100}.{n % 100:02d}"
    for method, target in (("exclude_once", 0), ("include_once", 1)):
        for base in (0, 1, 3, 100, 101, 1250):
            for component in (0, 1, 3, 100):
                for rate in (0, 1, 50, 99, 1234):
                    for present in (True, False, None):
                        args = dict(total=decimal_string(base), component=decimal_string(component),
                                    rate=decimal_string(rate), included=present)
                        if present is not False and component > base:
                            with pytest.raises(CompositionError):
                                calculate(method, **args)
                            continue
                        states = (True, False) if present is None else (present,)
                        expected = [money(base + (target-int(state))*component, rate) for state in states]
                        result = calculate(method, **args)
                        assert [r["amount_usd"] for r in result["scenarios"]] == expected
                        assert result["amount_usd"] == (expected[0] if len(set(expected)) == 1 else None)
