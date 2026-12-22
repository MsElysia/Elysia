"""Local or manually exchanged reviews of one plan. No execution or memory writes."""
from __future__ import annotations

import hashlib
import json
import secrets
import threading

from contextlib import nullcontext
from time import monotonic

from .local_memory_chat import ChatBoundaryError, LocalOllama, _unique_json_object, canonical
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


def _review_snapshot(record, checkpoint):
    """Only a typed digest of the admitted local snapshot is retained."""
    from .conversation_continuity import ConversationStore, checked_constraints, checked_conversation_id

    try:
        cid = checked_conversation_id(record["conversation_id"])
        revision = record["checkpoint_revision"]
        if (type(revision) is not int or revision < 0 or (revision == 0) != (checkpoint is None)
                or type(record["objective"]) is not str or type(record["constraints"]) is not list
                or type(record["completion_condition"]) is not str):
            raise ValueError
        if checkpoint is not None:
            ConversationStore._admit_checkpoint(checkpoint, cid)
            if type(checkpoint["revision"]) is not int or checkpoint["revision"] != revision:
                raise ValueError
        constraints = checked_constraints(record["constraints"])
        packed = json.dumps([record, checkpoint], sort_keys=True, allow_nan=False)
    except (KeyError, TypeError, ValueError, RecursionError):
        raise PlanReviewStale("task state unavailable") from None
    return cid, hashlib.sha256(packed.encode()).digest(), constraints


def _offline_advice(role, reply, ticket, shape):
    try:
        if type(reply) is not str or len(reply) > 768 or len(reply.encode()) > 768:
            raise ValueError
        data = json.loads(reply, object_pairs_hook=_unique_json_object)
        if (type(data) is not dict or set(data) != {"request_id", "advice"}
                or data["request_id"] != ticket):
            raise ValueError
        return _advice(role, canonical(data["advice"]), shape)
    except (ValueError, RecursionError):
        raise ValueError("invalid offline review reply") from None


class OfflinePlanExchange:
    """One pending pair per conversation, local to this process and panel.

    The caller holds the existing store lock across observation and submission.
    Random IDs correlate replies, without proving who wrote them. Never send
    the local batch ID, snapshot digest or one reviewer's view to the other.
    """

    def __init__(self):
        self._pending = {}
        self._lock = threading.Lock()

    def prepare(self, proposal, validated, record, checkpoint):
        cid, snapshot, constraints = _review_snapshot(record, checkpoint)
        shape = _plan_shape(proposal, validated)
        drafts = _drafts_for_shape(shape)
        with self._lock:
            self._pending.pop(cid, None)
            if not drafts:
                return None
            if (type(proposal.get("objective")) is not str
                    or proposal["objective"].strip() != validated.get("objective")
                    or validated.get("objective") != record["objective"].strip()
                    or validated.get("constraints") != constraints):
                raise PlanReviewStale("plan does not match current task")
            batch = secrets.token_hex(16)
            tickets, prompts = {}, {}
            for role, fields in (("sequencing", ("step", "reason")),
                                 ("verification", ("operation", "check"))):
                tickets[role] = secrets.token_hex(16)
                example = canonical({"request_id": tickets[role], "advice": {
                    "decision": "defer", fields[0]: None, fields[1]: None}})
                prompts[role] = (drafts[role]["text"] +
                    "\n\nOffline response format: wrap the three fields above inside advice. "
                    "Return only one JSON object. Echo request_id exactly. Example for defer:\n" + example)
                if len(prompts[role].encode()) > 4096:
                    return None
            now = monotonic()
            self._pending = {key: entry for key, entry in self._pending.items() if entry[0] > now}
            if len(self._pending) >= 32:
                del self._pending[next(iter(self._pending))]
            self._pending[cid] = (now + 900, batch, snapshot, tickets, shape)
            return dict(prompts, batch_id=batch)

    def receive(self, batch_id, sequencing, verification, record, checkpoint):
        if type(batch_id) is not str or len(batch_id) != 32:
            raise ValueError("invalid offline review batch")
        cid, snapshot, _ = _review_snapshot(record, checkpoint)
        with self._lock:
            entry = self._pending.get(cid)
            if entry is None or batch_id != entry[1]:
                raise PlanReviewStale("offline review unavailable")
            expires, _, expected, tickets, shape = entry
            if expires <= monotonic() or expected != snapshot:
                del self._pending[cid]
                raise PlanReviewStale("offline review expired or task changed")
            # No partial result. A malformed paste can be corrected in this batch.
            pair = {role: _offline_advice(role, text, tickets[role], shape)
                    for role, text in (("sequencing", sequencing), ("verification", verification))}
            del self._pending[cid]
            return pair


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
