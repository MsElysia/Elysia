"""Two advisory passes over one local plan. No execution or memory writes."""
from __future__ import annotations

import json

from contextlib import nullcontext

from .local_memory_chat import ChatBoundaryError, LocalOllama, _unique_json_object
from .prompts.plan_review import CHECKS, REASONS, _drafts_for_shape, _plan_shape


def _advice(role, raw, shape):
    """Bind an untrusted choice to the exact closed view that was sent."""
    if type(raw) is not str or len(raw.encode("utf-8")) > 512:
        raise ValueError("invalid review size")
    reply = json.loads(raw, object_pairs_hook=_unique_json_object)
    sequencing = role == "sequencing"
    target, choice = ("step", "reason") if sequencing else ("operation", "check")
    if type(reply) is not dict or set(reply) != {"decision", target, choice}:
        raise ValueError("invalid review fields")
    item, code = reply[target], reply[choice]
    if reply["decision"] == "defer" and item is None and code is None:
        return {"status": "deferred"}
    if reply["decision"] != "check" or type(code) is not str:
        raise ValueError("invalid review decision")

    if sequencing:
        if type(item) is not int or not 1 <= item <= len(shape) or code not in REASONS:
            raise ValueError("invalid step or reason")
        step = shape[item - 1]
        if code == "prerequisites" and not step["requires"]:
            raise ValueError("no prerequisites")
        if code == "duplicate_work" and not any(
            prev["operation"] == step["operation"] for prev in shape[:item - 1]
        ):
            raise ValueError("no earlier occurrence")
        advice = f"Step {item} ({step['operation']}) — {REASONS[code]}"
        if step["requires"]:
            advice += " Required steps: " + ", ".join(map(str, step["requires"])) + "."
    else:
        if type(item) is not str or code not in CHECKS:
            raise ValueError("invalid operation or check")
        matches = [str(s["step"]) for s in shape if s["operation"] == item]
        if not matches or (code == "recalculate" and item not in ("sum amounts", "calculate a cost")):
            raise ValueError("check does not match this plan")
        label = "Steps" if len(matches) > 1 else "Step"
        advice = f"{label} {', '.join(matches)} ({item}) — {CHECKS[code]}"
    return {"status": "check", target: item, choice: code, "advice": advice}


class PlanReviewStale(ChatBoundaryError):
    """Task ownership changed or could not be re-established."""


def _ask(role, model, drafts, shape, guard, attempts):
    # One fresh request per role. LocalOllama rechecks installation, remote
    # metadata and returned model on every call. Never substitute a model.
    client = None
    try:
        with guard():
            pass
        client = LocalOllama(model)
        client.generation_guard = guard
        def check_catalog(_models):
            with guard():
                pass
        client.catalog_guard = check_catalog
        raw = client.generate(
            [{"role": "user", "content": drafts[role]["text"]}], json_mode=True,
        )
    except PlanReviewStale:
        raise
    except Exception:
        # A transport error can contain sensitive information. Isolate each
        # optional review so it cannot suppress the other result or the plan.
        return {"status": "unavailable"}
    finally:
        if client is not None and client.last_generation_attempted:
            attempts.append(role)
        with guard():
            pass
    try:
        if client.last_token_counts[1] is not None and client.last_token_counts[1] > 512:
            raise ValueError("review exceeded token budget")
        return {"model": model, **_advice(role, raw, shape)}
    except (ValueError, RecursionError):
        return {"status": "invalid"}


def review_local_plan(proposal, validated, model, checker, *, guard=nullcontext, attempts=None):
    """Prepare both views locally. Only an admitted, opted-in caller invokes this."""
    if attempts is None:
        attempts = []
    shape = _plan_shape(proposal, validated)
    drafts = _drafts_for_shape(shape)
    if not drafts:
        return {"review_previews": None, "local_review": {"status": "unsupported"}}

    # Sequential calls limit peak memory. Neither sees the other's answer.
    first = _ask("sequencing", model, drafts, shape, guard, attempts)
    second = _ask("verification", checker, drafts, shape, guard, attempts)
    count = sum(result["status"] == "check" for result in (first, second))
    return {
        "review_previews": drafts,
        "local_review": {
            "status": ("no_advice", "partial", "two_checks")[count],
            "same_model_name": model == checker,
            "sequencing": first,
            "verification": second,
        },
    }
