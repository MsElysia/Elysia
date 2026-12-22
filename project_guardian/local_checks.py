"""Apply a fixed offline method to explicit manual input only."""
from . import capability_composition as composition
from . import cooperation


def check_total(body):
    if type(body) is not dict or set(body) != {
        "method", "packet", "included", "total", "component", "rate"
    }:
        raise ValueError("Expected manual inputs.")
    packet, origin = cooperation.checked_input(body["method"], body["packet"])
    result = composition.evaluate_inclusion(
        packet=packet, included=body["included"], total=body["total"],
        component=body["component"], rate=body["rate"])
    return {**result, "packet": packet, "input_kind": origin}
