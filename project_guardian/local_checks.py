"""Bind a reusable method to operator inputs or one freshly reviewed local fact."""
from __future__ import annotations

from . import capability_composition as composition
from . import cooperation
from . import local_memory_chat as chat
from .conversation_continuity import checked_conversation_id
from .intelligence_coordinator import _prior_full_agreement


def quantity_offer(result):
    """Only offer a complete, single-source quotation. No implied permission."""
    rows = result.get("evidence_supplied") or []
    refs = result.get("answer_sources") or []
    if (result.get("kind") not in ("source_agreement", "source_rechecked")
            or len(rows) != 1 or len(refs) != 1):
        return None
    inputs = composition.inclusion_inputs(rows[0]["highlights"][0]["text"])
    if inputs:
        return {"values": inputs, "source": refs[0]}
    return None


def _reviewed_inputs(store, adapter, context):
    """Recheck the last turn and matching set. Never trust numbers from a browser."""
    if type(context) is not dict or set(context) != {"conversation_id", "source"}:
        raise ValueError
    cid = checked_conversation_id(context["conversation_id"])
    messages = store.get(cid)["messages"]
    if (type(messages) is not list or len(messages) < 2
            or messages[-2].get("role") != "user" or messages[-1].get("role") != "assistant"
            or messages[-1].get("kind") not in ("source_agreement", "source_rechecked")):
        raise ValueError
    # Include newly relevant documents. The library may need its own lock, so
    # finish retrieval before taking the short conversation -> fact locks.
    question = messages[-2]["content"]
    current = chat.build_context_from_adapter(adapter, question, {}, require_complete=True)
    rows = current["evidence"]
    if (current.get("project_ambiguity") or current.get("evidence_budget")
            or len(rows) != 1 or chat.selected_document_evidence(rows)
            or not _prior_full_agreement(messages, question, rows)):
        raise ValueError
    row = rows[0]
    ref = {k: row[k] for k in ("source_id", "revision", "chunk_id", "source_sha256")}
    if chat.canonical(context["source"]) != chat.canonical(ref):
        raise ValueError
    with store.chat_constraint_guard(cid, ()):
        # chat_constraint_guard holds the non-reentrant conversation lock.
        if store._load_unlocked(cid)["messages"] != messages:
            raise ValueError
        with adapter.verified_fact_snapshot_guard() as facts:
            chat.verify_review_fact_rows(facts, question, rows)
            statement = next(f["statement"] for f in facts if f["fact_id"] == ref["source_id"])
            if [h["text"] for h in row["highlights"]] != [statement]:
                raise ValueError
            values = composition.inclusion_inputs(statement)
            if not values:
                raise ValueError
            return values, ref


def check_total(body, *, store=None, adapter=None):
    """No model, state change, transport or implicit lookup of historical inputs."""
    if not {"method", "packet", "included"} <= set(body):
        raise ValueError
    packet, origin = cooperation.checked_input(body["method"], body["packet"])
    fields = {"method", "packet", "included"}
    source = None
    if set(body) == fields | {"reviewed"}:
        values, source = _reviewed_inputs(store, adapter, body["reviewed"])
    elif set(body) == fields | {"total", "component", "rate"}:
        values = {key: body[key] for key in ("total", "component", "rate")}
    else:
        raise ValueError
    result = composition.evaluate_inclusion(
        packet=packet, included=body["included"], **values)
    return {**result, "source": source, "packet": packet, "input_kind": origin}
