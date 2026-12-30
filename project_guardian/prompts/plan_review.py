"""Local previews of two advisory questions about a validated plan.

No transport, credentials, history, model responses or permission changes.
These are structural questions. The original task and evidence stay with
the local planner. Even a plan's shape can be identifying.
"""
from __future__ import annotations

import json

from .prompt_builder import build_prompt_bundle

# Closed vocabulary. Never fall back to passing through a capability name,
# user text, free-form model text or a reference into the local store.
_OPERATIONS = {
    "local.documents.search": "find evidence",
    "calculator.labor": "calculate a cost",
    "compose.extract_fields": "extract values",
    "compose.extract_records": "extract records",
    "compose.aggregate_usd": "sum amounts",
    "estimate.assemble": "sum amounts",
    "compose.synthesize": "summarize",
    "estimate.draft": "draft",
}
_MAX_BYTES = 4096
_REVIEW_VERSION = "2.0.0"

# Keep the prompt and the host's accepted choices in sync. Model prose
# never becomes a recommendation, an instruction or a future prompt.
REASONS = {
    "missing_input": "Confirm every required input is available.",
    "prerequisites": "Check that the prerequisite steps supply the expected outputs.",
    "duplicate_work": "Check whether an earlier step already does this work.",
}
CHECKS = {
    "source_match": "Compare the result with the original sources.",
    "completeness": "Check for missing items and any exclusions in the original request.",
    "duplicate_inputs": "Check whether the same input was counted twice.",
    "recalculate": "Recalculate independently from the original amounts and units.",
}


def _plan_shape(proposal, validated):
    """Reject lossy dependency normalization, including booleans and truncation."""
    if (type(proposal) is not dict or type(validated) is not dict
            or validated.get("ok") is not True
            or validated.get("executable") is not False
            or validated.get("authorization_granted") is not False
            or validated.get("authorization_inherited") is not False):
        return None
    original, steps = proposal.get("steps"), validated.get("steps")
    if (type(original) is not list or type(steps) is not list
            or len(original) != len(steps) or not 1 <= len(steps) <= 12):
        return None

    shape = []
    for index, (raw, step) in enumerate(zip(original, steps)):
        if type(raw) is not dict or type(step) is not dict:
            return None
        cap = step.get("capability")
        deps, checked = raw.get("depends_on", []), step.get("depends_on")
        if (type(cap) is not str or cap not in _OPERATIONS or raw.get("capability") != cap
                or type(step.get("order")) is not int or step["order"] != index
                or type(deps) is not list or type(checked) is not list
                or len(deps) > 8 or len(deps) != len(checked)
                or any(type(d) is not int or not 0 <= d < index for d in deps)
                or any(type(d) is not int for d in checked)
                or deps != checked or len(set(deps)) != len(deps)):
            return None
        shape.append({"step": index + 1, "operation": _OPERATIONS[cap],
                      "requires": sorted(d + 1 for d in deps)})
    return shape


def _preview(role, task, context, contract):
    profile = build_prompt_bundle(
        "planner", role, task_text=task, context=context,
        extra_rules=["Review structure only. You have no underlying records or user request.",
                     "Give advice only. Do not execute or claim approval.",
                     "Return exactly the three named fields as one JSON object. "
                     "For check, choose one allowed value per field. If details are "
                     "insufficient, use defer and set both other fields to null."],
        output_schema=contract,
    )
    text = profile["prompt_text"]
    size = len(text.encode("utf-8"))
    if size > _MAX_BYTES:
        return None
    versions = {k: v["version"] for k, v in profile["meta"].items()}
    versions["review"] = _REVIEW_VERSION
    return {"text": text, "bytes": size, "versions": versions}


def plan_review_previews(proposal, validated):
    """Build independent, bounded drafts without changing the local plan."""
    return _drafts_for_shape(_plan_shape(proposal, validated))


def _saved_plan_shape(record):
    """Project an admitted task's pending plan, including bound input edges."""
    from ..capability_composition import dependency_index

    steps = record.get("task_steps", [])
    pending = [s for s in steps if s["status"] == "pending"]
    if not 1 <= len(pending) <= 12:
        return None
    graph = dependency_index(steps)
    shape, positions = [], {}
    for number, step in enumerate(pending, 1):
        operation = _OPERATIONS.get(step.get("planned_capability"))
        deps = graph[step["step_id"]]
        # Never drop an edge to a completed, missing or later step, or
        # infer plan structure from free-form task descriptions.
        if not operation or len(deps) > 8 or not deps.issubset(positions):
            return None
        shape.append({"step": number, "operation": operation,
                      "requires": sorted(positions[d] for d in deps)})
        positions[step["step_id"]] = number
    return shape


def _manual_question(_role, task, context, contract):
    # An outside reviewer has no Elysia runtime, tools, private task or
    # local prompt profile. The exchange appends its one-use reply example.
    return {"text": (
        "Review only this plan structure. You have no original request or records. "
        "Give advice only. Do not execute or claim approval.\n"
        + task + "\n" + json.dumps(context, sort_keys=True)
        + "\nReturn only one JSON object with request_id and advice, no Markdown. "
        "Copy request_id exactly from the example. Inside advice use exactly these fields "
        "and choose one allowed value per field for a check. If unsure, defer as shown.\n"
        + json.dumps(contract) + "\nExample for defer:")}


def _drafts_for_shape(shape, *, manual=False):
    render = _manual_question if manual else _preview
    if not shape:
        return None
    sequencing = render(
        "orchestrator",
        "Which step deserves a prerequisite check first? Use only the displayed "
        "step numbers. Use prerequisites only for a step with dependencies. "
        "Use duplicate_work only for a repeated operation.",
        {"steps": shape},
        {"decision": "check or defer", "step": "one integer or null",
         "reason": " or ".join(REASONS) + " or null"},
    )
    # The critic needs neither the proposed sequence nor the first reviewer's view.
    verification = render(
        "critic",
        "Identify one likely source of error and an independent way to catch it "
        "before accepting the result. Choose one of the listed operations. "
        "Use recalculate only for a sum or cost calculation.",
        {"operations": sorted({s["operation"] for s in shape})},
        {"decision": "check or defer", "operation": "one listed operation or null",
         "check": " or ".join(CHECKS) + " or null"},
    )
    if not sequencing or not verification:
        return None
    return {"sequencing": sequencing, "verification": verification}
