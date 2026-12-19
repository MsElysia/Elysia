"""Local previews of two advisory questions about a validated plan.

No transport, credentials, history, model responses or permission changes.
These are structural questions. The original task and evidence stay with
the local planner. Even a plan's shape can be identifying.
"""
from __future__ import annotations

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
_REVIEW_VERSION = "1.0.0"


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
                     "If details are insufficient, defer. Return one JSON object."],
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
    shape = _plan_shape(proposal, validated)
    if not shape:
        return None
    sequencing = _preview(
        "orchestrator",
        "Which step deserves a prerequisite check first? Use only the displayed "
        "step numbers. Consider missing inputs and duplicated work.",
        {"steps": shape},
        {"decision": "check or defer", "step": "one integer or null", "reason": "brief"},
    )
    # The critic needs neither the proposed sequence nor the first reviewer's view.
    verification = _preview(
        "critic",
        "Identify one likely source of error and an independent way to catch it "
        "before accepting the result. Choose one of the listed operations.",
        {"operations": sorted({s["operation"] for s in shape})},
        {"decision": "check or defer", "operation": "one listed operation or null",
         "check": "brief"},
    )
    if not sequencing or not verification:
        return None
    return {"sequencing": sequencing, "verification": verification}
