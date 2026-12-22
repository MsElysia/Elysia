"""Offline exchange of two declarative checks. No model, network, tool or store.

V1 assumes an item occurs zero or one times in a total. The user supplies
that fact locally. A packet never contains the answer or identifies a job.
"""

from __future__ import annotations

import json

def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field.")
        result[key] = value
    return result


_METHODS = {
    "exclude_once": (
        "Exclude the item from the final total.",
        "What should be confirmed before deducting an excluded item from a total?",
    ),
    "include_once": (
        "Count the item exactly once in the final total.",
        "What should be confirmed before adding an item to avoid counting it twice?",
    ),
}
_GUIDANCE = {
    "ask": "Does the current total already include the item?",
    "subtract": "Subtract the item once. It was included in the original total.",
    "keep": "Keep the original total. No adjustment is needed.",
    "add": "Add the item once. It was separate from the original total.",
}
_INVALID = "Expected a supported Elysia check in exact version 1 format."


def export_method(method: str = "exclude_once") -> str:
    """Return only public rules and fixed examples, never local context."""
    if type(method) is not str or len(method) > 32 or method not in _METHODS:
        raise ValueError(_INVALID)
    exclude = method == "exclude_once"
    return canonical({
        "format": "elysia.check",
        "version": 1,
        "method": method,
        "when": {"included": "subtract" if exclude else "keep",
                 "separate": "keep" if exclude else "add",
                 "unknown": "ask"},
        "cases": [{"included": state, "expected_count": None if state is None else int(not exclude)}
                  for state in (True, False, None)],
    })


def _branch(included):
    if included is None:
        return "unknown"
    return "included" if included else "separate"


def checked_input(method: str, incoming: str | None) -> tuple[str, str]:
    """Distinguish a local template, a peer packet and a blind model proposal.

    A proposal must solve every hypothetical case, including those that do
    not apply to this job. No proposed text is interpolated into the result.
    """
    expected = export_method(method)
    if incoming is None:
        return expected, "built_in"
    if type(incoming) is not str or not incoming.isascii() or len(incoming) > 512:
        raise ValueError(_INVALID)
    if incoming == expected:
        return expected, "peer_format"
    try:
        advice = json.loads(incoming, object_pairs_hook=_unique_json_object)
    except (ValueError, RecursionError):
        raise ValueError(_INVALID) from None
    if advice != json.loads(expected)["when"]:
        raise ValueError(_INVALID)
    return expected, "proposal"


def review_method(packet: str, *, included: bool | None = None) -> dict:
    """Check every branch, then give one local advisory. No permission is granted."""
    if included is not None and type(included) is not bool:
        raise ValueError("Choose included, separate or unknown.")
    # Only two canonical packets exist. Match before parsing to exclude
    # extra keys, duplicate fields, aliases, alternate encodings and payloads.
    if (type(packet) is not str or len(packet) > 512 or not packet.isascii()
            or not any(packet == export_method(name) for name in _METHODS)):
        raise ValueError(_INVALID)

    rule = json.loads(packet)
    method = rule["method"]
    # Derive the desired count independently of both the example answers and
    # the transmitted decisions. Deferral is mandatory for an unknown count.
    target = int(method == "include_once")
    for state, case in zip((True, False, None), rule["cases"], strict=True):
        if state is not case["included"]:
            raise ValueError(_INVALID)
        step = rule["when"][_branch(state)]
        if state is None:
            valid = step == "ask" and case["expected_count"] is None
        else:
            delta = {"subtract": -1, "keep": 0, "add": 1}.get(step)
            valid = delta is not None and int(state) + delta == target == case["expected_count"]
        if not valid:
            raise ValueError(_INVALID)

    decision = rule["when"][_branch(included)]
    check, prompt = _METHODS[method]
    prompt += (
        " " + check + " The item occurs zero or one times. For each possible "
        "starting state choose one action from add, subtract, keep, ask. "
        'Return JSON only with exactly these keys: {"included":"...",'
        '"separate":"...","unknown":"..."}. Use ask for missing information.'
    )
    return {"version": rule["version"], "method": method, "check": check,
            "decision": decision, "guidance": _GUIDANCE[decision],
            "cases_passed": len(rule["cases"]), "frontier_prompt": prompt}
