"""Two advisory passes over one local plan. No execution or memory writes."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
from time import monotonic

from contextlib import nullcontext
from dataclasses import dataclass

from .local_memory_chat import ChatBoundaryError, LocalOllama, _unique_json_object, canonical
from .prompts.plan_review import CHECKS, REASONS, _drafts_for_shape, _plan_shape, _saved_plan_shape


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
    """Require an admitted, typed task/checkpoint pair and retain only its digest."""
    from .conversation_continuity import (
        ConversationStore, SCHEMA_CONVERSATION, _admit_task_steps,
        _admit_persisted_messages, _admit_review_calculator_completions,
        checked_constraints, checked_conversation_id,
    )
    try:
        if type(record) is not dict or record.get("schema") != SCHEMA_CONVERSATION:
            raise ValueError
        cid = checked_conversation_id(record["conversation_id"])
        _admit_task_steps(record, allow_legacy_absence=True)
        _admit_persisted_messages(record)
        _admit_review_calculator_completions(record)
        steps = record.get("task_steps", [])
        revision = record["checkpoint_revision"]
        if (type(revision) is not int or revision < 0 or (revision == 0) != (checkpoint is None)
                or type(record["objective"]) is not str or not record["objective"].strip()
                or type(record["constraints"]) is not list
                or type(record["completion_condition"]) is not str
                or (revision == 0 and steps)):
            raise ValueError
        # A matching hash establishes equality, not a possible completion.
        # Check active completion metadata only: reopened steps may lawfully
        # retain historical verification evidence, and an operator completion
        # need not be a verified execution. Do not reinterpret receipt bodies.
        for step in steps:
            if step["status"] != "completed":
                continue
            if step["completed_at_revision"] > revision:
                raise ValueError
            if step["completion_source"] == "operator_verified_execution" and (
                    step.get("execution_status") != "succeeded"
                    or step.get("verification_status") != "verified"
                    or step.get("capability") is None
                    or not (step.get("execution_receipt_id") or "").strip()):
                raise ValueError
        constraints = checked_constraints(record["constraints"])
        if constraints != record["constraints"]:
            raise ValueError
        if checkpoint is not None:
            ConversationStore._admit_checkpoint(checkpoint, cid)
            if type(checkpoint["revision"]) is not int or checkpoint["revision"] != revision:
                raise ValueError
            # The persisted checkpoint must describe this task, not just have
            # the right revision and a valid commitment to a different task.
            for key in ("objective", "constraints", "completion_condition", "task_steps"):
                if json.dumps(checkpoint[key], sort_keys=True, allow_nan=False) != json.dumps(
                        steps if key == "task_steps" else record[key], sort_keys=True, allow_nan=False):
                    raise ValueError
        packed = json.dumps([record, checkpoint], sort_keys=True, allow_nan=False)
        return cid, hashlib.sha256(packed.encode()).digest(), constraints
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
        raise PlanReviewStale("task state unavailable") from None


def _offline_advice(role, reply, ticket, shape):
    try:
        if type(reply) is not str or len(reply) > 768 or len(reply.encode()) > 768:
            raise ValueError
        data = json.loads(reply, object_pairs_hook=_unique_json_object)
        if (type(data) is not dict or set(data) != {"request_id", "advice"}
                or type(data["request_id"]) is not str or data["request_id"] != ticket):
            raise ValueError
        return _advice(role, canonical(data["advice"]), shape)
    except (ValueError, RecursionError, TypeError, OverflowError):
        raise ValueError("invalid offline review reply") from None


@dataclass
class _Reservation:
    expires: float
    batch: str
    snapshot: bytes
    tickets: dict | None = None
    shape: list | None = None
    focus: object | None = None
    relay: object | None = None


def review_file(role, draft, ticket):
    fields = ("step", "reason") if role == "sequencing" else ("operation", "check")
    example = canonical({"request_id": ticket, "advice": {
        "decision": "defer", fields[0]: None, fields[1]: None}})
    return draft["text"] + "\n" + example


class OfflinePlanExchange:
    """One bounded process-local registration per conversation; no persistent replies.

    Callers hold the existing conversation store lock at admission, publication
    and redemption. A later reservation invalidates the older in-flight plan
    before generation, so completion order cannot resurrect it.
    """
    def __init__(self):
        self._pending = {}
        self._lock = threading.Lock()

    def retire(self, cid, reservation=None):
        with self._lock:
            entry = self._pending.get(cid)
            if entry is not None and (reservation is None or entry.batch == reservation):
                self._pending.pop(cid, None)

    def observe(self, cid, record, checkpoint):
        """Retire an affected registration on every admitted disk observation."""
        try:
            actual_cid, snapshot, _ = _review_snapshot(record, checkpoint)
            if actual_cid != cid:
                raise PlanReviewStale("task state unavailable")
        except PlanReviewStale:
            self.retire(cid)
            raise
        with self._lock:
            entry = self._pending.get(cid)
            if entry is not None and (entry.expires <= monotonic() or entry.snapshot != snapshot):
                del self._pending[cid]

    def _snapshot(self, record, checkpoint):
        try:
            return _review_snapshot(record, checkpoint)
        except PlanReviewStale:
            if type(record) is dict and type(record.get("conversation_id")) is str:
                self.retire(record["conversation_id"])
            raise

    def require_current(self, cid, reservation):
        with self._lock:
            entry = self._pending.get(cid)
            if entry is None or entry.batch != reservation:
                raise PlanReviewStale("offline review superseded")
            if entry.expires <= monotonic():
                del self._pending[cid]
                raise PlanReviewStale("offline review expired")

    def begin(self, record, checkpoint):
        cid, snapshot, _ = self._snapshot(record, checkpoint)
        with self._lock:
            now = monotonic()
            self._pending = {key: entry for key, entry in self._pending.items() if entry.expires > now}
            self._pending.pop(cid, None)
            if len(self._pending) >= 32:
                del self._pending[next(iter(self._pending))]
            batch = secrets.token_hex(16)
            if any(entry.batch == batch for entry in self._pending.values()):
                raise PlanReviewStale("offline review unavailable")
            self._pending[cid] = _Reservation(now + 900, batch, snapshot)
            return batch

    def prepare(self, proposal, validated, record, checkpoint, *, reservation=None, focus=None):
        cid, snapshot, constraints = self._snapshot(record, checkpoint)
        if reservation is None:
            reservation = self.begin(record, checkpoint)
        shape = _plan_shape(proposal, validated)
        if shape and (type(proposal.get("objective")) is not str
                      or proposal["objective"].strip() != validated.get("objective")
                      or validated.get("objective") != record["objective"].strip()
                      or validated.get("constraints") != constraints):
            self.retire(cid, reservation)
            raise PlanReviewStale("plan does not match current task")
        return self._publish(cid, snapshot, reservation, shape, focus)

    def prepare_saved(self, record, checkpoint, *, reservation, focus=None):
        cid, snapshot, _ = self._snapshot(record, checkpoint)
        return self._publish(cid, snapshot, reservation, _saved_plan_shape(record), focus)

    def _publish(self, cid, snapshot, reservation, shape, focus):
        drafts = _drafts_for_shape(shape, manual=True, focus=focus)
        with self._lock:
            entry = self._pending.get(cid)
            if entry is not None and (entry.expires <= monotonic() or entry.snapshot != snapshot):
                del self._pending[cid]
                raise PlanReviewStale("offline review expired or task changed")
            if entry is None or entry.batch != reservation or entry.tickets is not None:
                raise PlanReviewStale("offline review superseded")
            if not drafts:
                del self._pending[cid]
                return None
            tickets, prompts = {}, {}
            for role in ("sequencing", "verification"):
                ticket = secrets.token_hex(16)
                if ticket == reservation or ticket in tickets.values():
                    del self._pending[cid]
                    raise PlanReviewStale("offline review unavailable")
                tickets[role] = ticket
                prompts[role] = review_file(role, drafts[role], ticket)
                if len(prompts[role].encode()) > 4096:
                    del self._pending[cid]
                    return None
            entry.tickets, entry.shape, entry.focus = tickets, shape, focus
            return dict(prompts, batch_id=reservation)

    def claim_window(self, cid, body):
        """Called under offline_observed. Only one HTTP request may own a turn."""
        from .browser_review import BrowserRound
        with self._lock:
            entry = self._pending.get(cid)
            if (entry is None or entry.batch != body["batch_id"] or entry.expires <= monotonic()
                    or entry.focus is None):
                raise PlanReviewStale("browser review unavailable")
            if (entry.focus.fact_digest is not None) != ("use_review_facts" in body):
                raise ValueError("fact permission mismatch")
            relay = entry.relay or BrowserRound(entry.focus, entry.shape, entry.tickets, body["use_peer"])
            relay.claim(body)
            entry.relay = relay
            return relay

    def receive(self, batch_id, sequencing, verification, record, checkpoint, *,
                evaluate=False, use_facts=False, browser=False):
        if type(batch_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", batch_id):
            raise ValueError("invalid offline review batch")
        try:
            cid, snapshot, _ = _review_snapshot(record, checkpoint)
        except PlanReviewStale:
            if type(record) is dict and type(record.get("conversation_id")) is str:
                self.retire(record["conversation_id"])
            raise
        with self._lock:
            entry = self._pending.get(cid)
            if entry is None:
                raise PlanReviewStale("offline review unavailable")
            tickets, shape, focus = entry.tickets, entry.shape, entry.focus
            if entry.expires <= monotonic() or entry.snapshot != snapshot:
                del self._pending[cid]
                raise PlanReviewStale("offline review expired or task changed")
            if batch_id != entry.batch or not tickets:
                raise PlanReviewStale("offline review unavailable")
            if (browser is not (entry.relay is not None)
                    or evaluate is not (focus is not None)
                    or use_facts is not (focus is not None and focus.fact_digest is not None)):
                raise ValueError("review mode mismatch")
            # A bad paste leaves a still-current pair available to correct;
            # neither role is released until both are checked.
            pair = {role: _offline_advice(role, text, tickets[role], shape)
                    for role, text in (("sequencing", sequencing), ("verification", verification))}
            if focus is not None:
                focus.check_replies(pair, shape)
                # Consume both tickets before releasing the lock. Keep only the
                # original reservation and expiry during local evaluation.
                if browser:
                    entry.relay.claim_judge(sequencing, verification)
                    entry.tickets = {}
                    return pair, shape, focus, entry.relay
                entry.tickets, entry.shape, entry.focus = {}, None, None
                return pair, shape, focus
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
