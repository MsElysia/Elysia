"""Durable conversation + task continuity for the contained Windows pilot.

Conversation records and continuity checkpoints are separate from durable
restricted-fact memory. Checkpoints are untrusted reconstructed context, never
authorization. Temporary tool grants are never persisted.
"""
from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from contextlib import contextmanager, nullcontext
from decimal import Decimal
import hashlib
import json
import os
import re
import threading
import uuid
from weakref import WeakValueDictionary
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence


SCHEMA_CONVERSATION = "elysia.conversation.v1"
SCHEMA_CHECKPOINT = "elysia.continuity-checkpoint.v1"
DEFAULT_CONTEXT_BUDGET_TOKENS = 1800  # conservative usable budget for small local models
DEFAULT_RESPONSE_RESERVE = 512
DEFAULT_SYSTEM_RESERVE = 400
DEFAULT_ROLLOVER_RATIO = 0.72
CHARS_PER_TOKEN = 4  # documented conservative estimate
MAX_MESSAGES_RETAINED = 200
MAX_CHECKPOINT_BYTES = 12000
MAX_RECENT_RAW_MESSAGES = 8


class ContinuityError(ValueError):
    pass


class CheckpointCommitmentError(ContinuityError):
    """Decoded checkpoint identity is valid but writer content is unverified."""


class IndexPreparationError(ContinuityError):
    """The prospective conversation index could not be prepared without writes."""


class ConstraintConflict(RuntimeError):
    """Current durable constraints no longer match this chat attempt."""


class SynthesisAttemptError(ContinuityError):
    """Report an attempted draft separately from its persistence outcome."""

    def __init__(self, message: str, *, execution_id: str, attempts: int,
                 recorded: bool, checkpoint_saved: bool, index_saved: bool):
        super().__init__(message)
        self.execution_id = execution_id
        self.attempts = attempts
        self.recorded = recorded
        self.checkpoint_saved = checkpoint_saved
        self.index_saved = index_saved


class RecordExtractionIncomplete(ContinuityError):
    """Extraction ran and its failure was saved without advancing the step."""

    def __init__(self, message: str, *, execution_id: str, model_attempted: bool):
        super().__init__(message)
        self.execution_id = execution_id
        self.model_attempted = model_attempted


class CalculatorFeedbackUnavailableError(ContinuityError):
    """Retained learning credit is present but invalid or unavailable."""


class StaleTaskEditError(ContinuityError):
    """Competing edit: expected checkpoint revision no longer matches."""


NO_OUTSTANDING_STEPS = "No outstanding steps"
BLOCKED_PREREQUISITES = "Review blocked task prerequisites"


def checked_conversation_id(value: str) -> str:
    """Admit the existing conversation ID syntax without inspecting storage."""
    if not isinstance(value, str) or not re.fullmatch(r"conv_[a-f0-9]{16}", value):
        raise ContinuityError("invalid conversation id")
    return value


def checked_objective(value: str) -> str:
    from project_guardian.capability_composition import CompositionError, checked_plan_goal

    try:
        return checked_plan_goal(value)
    except CompositionError as exc:
        raise ContinuityError(str(exc)) from exc


def checked_completion_condition(value: str) -> str:
    """Preserve the complete operator condition within the plan/checkpoint bound."""
    if not isinstance(value, str):
        raise ContinuityError("completion_condition must be a string")
    cleaned = value.strip()
    if len(cleaned) > 800:
        raise ContinuityError("completion_condition must be at most 800 characters")
    return cleaned


def checked_constraints(value: Optional[Sequence[str]]) -> List[str]:
    from project_guardian.capability_composition import CompositionError, checked_plan_constraints

    try:
        return checked_plan_constraints(value)
    except CompositionError as exc:
        raise ContinuityError(str(exc)) from exc


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _decode_checkpoint_json(text: str, *, record_kind: str = "checkpoint") -> Any:
    """Decode persisted checkpoint JSON without silently discarding duplicate keys.

    Complete syntax validation first so truly undecodable predecessors retain
    their existing recovery policy. A decoded ambiguous object is instead an
    explicit admission failure, never an absent predecessor.
    """
    ambiguous = False

    def unique_object(pairs):
        nonlocal ambiguous
        result = {}
        for key, value in pairs:
            if key in result:
                ambiguous = True
            result[key] = value
        return result

    data = json.loads(text, object_pairs_hook=unique_object)
    if ambiguous:
        raise ContinuityError(f"ambiguous {record_kind} JSON")
    return data


def _decode_conversation_json(text: str) -> Any:
    """Preserve duplicate-key evidence until scoped persisted admission.

    Task-step ambiguity retains its existing subtree policy. For messages,
    only the list key, row core and replay-relevant provenance are
    authoritative here. Opaque metadata retains legacy JSON semantics.
    The checkpoint decoder has its own stricter whole-document policy.
    """
    duplicates = {}

    def record_object(pairs):
        result = {}
        repeated = set()
        for key, value in pairs:
            if key in result:
                repeated.add(key)
            result[key] = value
        if repeated:
            # Retain the actual object until inspection. Otherwise a discarded
            # duplicate value could be collected and its id reused by a sibling.
            duplicates[id(result)] = (result, repeated)
        return result

    data = json.loads(text, object_pairs_hook=record_object)
    if not duplicates or type(data) is not dict:
        return data
    root_duplicate = duplicates.get(id(data))
    if root_duplicate is not None and "task_steps" in root_duplicate[1]:
        raise ContinuityError("ambiguous task-step JSON")

    # Check only the authoritative subtree, including argument/result/history
    # objects: ambiguity is rejected, but their existing schemas are unchanged.
    pending = [data.get("task_steps")]
    while pending:
        value = pending.pop()
        if type(value) is dict:
            if id(value) in duplicates:
                raise ContinuityError("ambiguous task-step JSON")
            pending.extend(value.values())
        elif type(value) is list:
            pending.extend(value)

    if root_duplicate is not None and "messages" in root_duplicate[1]:
        raise ContinuityError("malformed conversation record")
    messages = data.get("messages")
    if type(messages) is list:
        for row in messages:
            if type(row) is not dict:
                continue  # Core shape is checked by _admit_persisted_messages.
            repeated = duplicates.get(id(row))
            # A repeated source_references key can silently turn a cited
            # historical answer into uncited dialogue before replay review.
            if repeated is not None and repeated[1] & {
                    "role", "content", "message_id", "source_references"}:
                raise ContinuityError("malformed conversation record")
            references = row.get("source_references")
            if type(references) is list:
                for reference in references:
                    if type(reference) is not dict:
                        continue
                    repeated = duplicates.get(id(reference))
                    if repeated is not None and repeated[1] & {
                            "source_id", "revision", "chunk_id", "source_sha256"}:
                        raise ContinuityError("malformed conversation record")
    return data


def _admit_persisted_messages(document: Mapping[str, Any]) -> None:
    """Admit the retained history core without normalizing legacy rows.

    Existing readers treat an absent list as empty and checkpoint source
    IDs deliberately omit identity-less legacy turns. Preserve those
    omissions and arbitrary nonblank string IDs. A present list/row core
    must be usable, and present identities must be unique among retained
    turns. Kind, timestamps, text lengths and opaque metadata are not new
    persisted schema requirements; provenance shapes still use replay review.
    """
    if "messages" not in document:
        return
    messages = document["messages"]
    if type(messages) is not list:
        raise ContinuityError("malformed conversation record")
    seen_ids = set()
    for row in messages:
        if (type(row) is not dict or type(row.get("role")) is not str
                or row["role"] not in ("user", "assistant", "system")
                or type(row.get("content")) is not str):
            raise ContinuityError("malformed conversation record")
        if "message_id" in row:
            identity = row["message_id"]
            if type(identity) is not str or not identity.strip() or identity in seen_ids:
                raise ContinuityError("malformed conversation record")
            seen_ids.add(identity)


def _checkpoint_content_sha256(checkpoint: Mapping[str, Any]) -> str:
    """The existing writer commitment; mutable metadata is deliberately excluded."""
    fields = {k: v for k, v in checkpoint.items()
              if k not in {"created_utc", "revision", "reason", "content_sha256"}}
    return hashlib.sha256(_canonical(fields).encode("utf-8")).hexdigest()


def _compact_document_digest(value: Any) -> str:
    """Full SHA-256 in unpadded URL-safe base64 to conserve checkpoint space."""
    return base64.urlsafe_b64encode(hashlib.sha256(
        _canonical(value).encode("utf-8")).digest()).decode("ascii").rstrip("=")


def _document_tail_digest(matches: Sequence[Mapping[str, Any]]) -> str:
    """Commit to every ordered captured match without another excerpt body."""
    identities = [[hit["relative_path"], hit["line"], hit["match_kind"],
                   hit["excerpt_sha256"], hit["source_sha256"]] for hit in matches]
    return _compact_document_digest(identities)


def _new_step_id() -> str:
    return "step_" + uuid.uuid4().hex[:12]


SUPPORTED_STEP_CAPABILITIES = frozenset(
    {
        "calculator.labor",
        "local.documents.search",
        "estimate.assemble",
        "estimate.draft",
        "compose.aggregate_usd",
        "compose.synthesize",
        "compose.extract_fields",
        "compose.extract_records",
    }
)


def _normalize_labor_arguments(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContinuityError("calculator.labor arguments must be an object")
    rate = raw.get("hourly_rate_usd")
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        rate_s = format(Decimal(str(rate)).normalize(), "f")
    elif isinstance(rate, str) and re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,2})?", rate.strip()):
        rate_s = rate.strip()
    else:
        raise ContinuityError("hourly_rate_usd must be a USD amount")
    args: Dict[str, Any] = {"hourly_rate_usd": rate_s}
    for key, limit in (("painters", 100), ("days", 366), ("hours_per_day", 24)):
        value = raw.get(key)
        if type(value) is bool:
            raise ContinuityError(f"invalid {key}")
        if type(value) is int:
            num = value
        elif type(value) is float and value.is_integer():
            num = int(value)
        elif isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,3}", value.strip()):
            num = int(value.strip())
        else:
            raise ContinuityError(f"invalid {key}")
        if not 1 <= num <= limit:
            raise ContinuityError(f"{key} out of range")
        args[key] = num
    return args


def _admit_review_calculator_completions(record: Mapping[str, Any]) -> None:
    # Agreement with a committed checkpoint is necessary, but cannot
    # establish that a calculator completion has writer-consistent metadata.
    # Scope this to opt-in review, not ordinary proposals or receipt recovery.
    for step in record.get("task_steps", []):
        if (step.get("capability") != "calculator.labor"
                or step["status"] != "completed"
                or step.get("completion_source") != "operator_verified_execution"):
            continue
        args = step.get("arguments")
        if (type(args) is not dict or type(args.get("hourly_rate_usd")) is not str
                or any(type(args.get(key)) is not int
                       for key in ("painters", "days", "hours_per_day"))
                or step.get("expected_result_type") != "usd_total"
                or step.get("verification_rule") != "deterministic_recompute"
                or step.get("execution_status") != "succeeded"
                or step.get("verification_status") != "verified"
                or step.get("last_failure_category") is not None):
            raise ContinuityError("plan task state unavailable")
        try:
            normalized = _normalize_labor_arguments(args)
        except ContinuityError:
            raise ContinuityError("plan task state unavailable") from None
        if args != normalized:
            raise ContinuityError("plan task state unavailable")


def _normalize_documents_search_arguments(raw: Any) -> Dict[str, Any]:
    """Normalize durable bind args for local.documents.search.

    Absolute folder paths are never stored as authorization. An optional
    folder_label / folder_fingerprint may be recorded as non-authorizing identity.
    """
    if not isinstance(raw, dict):
        raise ContinuityError("local.documents.search arguments must be an object")
    banned = {
        "authorization",
        "authorize_search",
        "token",
        "credential",
        "folder",
        "folder_path",
        "absolute_folder",
    }
    for key in banned:
        if key in raw:
            raise ContinuityError(
                f"{key} cannot be stored in a durable document-search binding"
            )
    query = raw.get("query")
    if not isinstance(query, str) or not query.strip() or len(query.strip()) > 200:
        raise ContinuityError("query is required (1..200 chars)")
    min_matches = raw.get("min_matches", 1)
    if type(min_matches) is bool or type(min_matches) is not int or not 1 <= min_matches <= 12:
        raise ContinuityError("min_matches must be an integer 1..12")
    args: Dict[str, Any] = {
        "query": query.strip(),
        "min_matches": min_matches,
    }
    required_substring = raw.get("required_substring")
    if required_substring is not None:
        if (
            not isinstance(required_substring, str)
            or not required_substring.strip()
            or len(required_substring.strip()) > 120
        ):
            raise ContinuityError("required_substring must be 1..120 chars")
        args["required_substring"] = required_substring.strip()
    expected_relative_path = raw.get("expected_relative_path")
    if expected_relative_path is not None:
        if (
            not isinstance(expected_relative_path, str)
            or not expected_relative_path.strip()
            or ".." in Path(expected_relative_path).parts
            or len(expected_relative_path.strip()) > 200
        ):
            raise ContinuityError("expected_relative_path is invalid")
        args["expected_relative_path"] = expected_relative_path.strip().replace("\\", "/")
    folder_label = raw.get("folder_label")
    if folder_label is not None:
        if (
            not isinstance(folder_label, str)
            or not folder_label.strip()
            or len(folder_label.strip()) > 120
            or "/" in folder_label
            or "\\" in folder_label
        ):
            raise ContinuityError("folder_label must be a short directory name")
        args["folder_label"] = folder_label.strip()
    folder_fingerprint = raw.get("folder_fingerprint")
    if folder_fingerprint is not None:
        if (
            not isinstance(folder_fingerprint, str)
            or not re.fullmatch(r"[a-f0-9]{16}", folder_fingerprint)
        ):
            raise ContinuityError("folder_fingerprint must be a 16-hex identity")
        args["folder_fingerprint"] = folder_fingerprint
    return args


def _normalize_estimate_assemble_arguments(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContinuityError("estimate.assemble arguments must be an object")
    for banned in ("authorization", "token", "credential", "folder", "amount_usd"):
        if banned in raw:
            raise ContinuityError(
                f"{banned} cannot be stored in a durable estimate.assemble binding"
            )
    material_step_id = raw.get("material_step_id")
    labor_step_id = raw.get("labor_step_id")
    if not isinstance(material_step_id, str) or not re.fullmatch(
        r"step_[a-f0-9]{12}", material_step_id
    ):
        raise ContinuityError("material_step_id is required")
    if not isinstance(labor_step_id, str) or not re.fullmatch(
        r"step_[a-f0-9]{12}", labor_step_id
    ):
        raise ContinuityError("labor_step_id is required")
    if material_step_id == labor_step_id:
        raise ContinuityError("material_step_id and labor_step_id must differ")
    return {
        "material_step_id": material_step_id,
        "labor_step_id": labor_step_id,
    }


def _normalize_estimate_draft_arguments(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContinuityError("estimate.draft arguments must be an object")
    for banned in ("authorization", "token", "credential", "folder", "draft"):
        if banned in raw:
            raise ContinuityError(
                f"{banned} cannot be stored in a durable estimate.draft binding"
            )
    assemble_step_id = raw.get("assemble_step_id")
    if not isinstance(assemble_step_id, str) or not re.fullmatch(
        r"step_[a-f0-9]{12}", assemble_step_id
    ):
        raise ContinuityError("assemble_step_id is required")
    args: Dict[str, Any] = {"assemble_step_id": assemble_step_id}
    scope_notes = raw.get("scope_notes")
    if scope_notes is not None:
        if not isinstance(scope_notes, str) or len(scope_notes.strip()) > 400:
            raise ContinuityError("scope_notes must be a short string")
        args["scope_notes"] = scope_notes.strip()
    return args


def _normalize_step_id_list(raw: Any, *, field: str, min_n: int = 1, max_n: int = 12) -> List[str]:
    if not isinstance(raw, list) or not min_n <= len(raw) <= max_n:
        raise ContinuityError(f"{field} must be a list of {min_n}..{max_n} step ids")
    out: List[str] = []
    for item in raw:
        if not isinstance(item, str) or not re.fullmatch(r"step_[a-f0-9]{12}", item):
            raise ContinuityError(f"invalid step id in {field}")
        if item in out:
            raise ContinuityError(f"duplicate step id in {field}")
        out.append(item)
    return out


def _normalize_compose_aggregate_arguments(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContinuityError("compose.aggregate_usd arguments must be an object")
    for banned in ("authorization", "token", "credential", "folder", "amount_usd"):
        if banned in raw:
            raise ContinuityError(
                f"{banned} cannot be stored in a durable compose.aggregate_usd binding"
            )
    args: Dict[str, Any] = {}
    line_items = raw.get("line_items")
    if line_items is not None:
        if not isinstance(line_items, dict):
            raise ContinuityError("line_items must be an object")
        rid = line_items.get("record_step_id")
        if not isinstance(rid, str) or not re.fullmatch(r"step_[a-f0-9]{12}", rid):
            raise ContinuityError("line_items.record_step_id invalid")
        qf = line_items.get("quantity_field")
        pf = line_items.get("unit_price_field")
        if not isinstance(qf, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", qf):
            raise ContinuityError("line_items.quantity_field invalid")
        if not isinstance(pf, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", pf):
            raise ContinuityError("line_items.unit_price_field invalid")
        args["line_items"] = {
            "record_step_id": rid,
            "quantity_field": qf,
            "unit_price_field": pf,
        }
        args["source_step_ids"] = [rid]
    else:
        components_spec = raw.get("components")
        if components_spec is not None:
            if not isinstance(components_spec, list) or not 1 <= len(components_spec) <= 12:
                raise ContinuityError("components must be a list of 1..12 items")
            cleaned_components = []
            source_step_ids: List[str] = []
            for item in components_spec:
                if not isinstance(item, dict):
                    raise ContinuityError("aggregate component invalid")
                sid = item.get("step_id")
                if not isinstance(sid, str) or not re.fullmatch(r"step_[a-f0-9]{12}", sid):
                    raise ContinuityError("invalid component step_id")
                entry: Dict[str, Any] = {"step_id": sid}
                fid = item.get("field_id")
                if fid is not None:
                    if not isinstance(fid, str) or not re.fullmatch(
                        r"[a-z][a-z0-9_]{0,39}", fid
                    ):
                        raise ContinuityError("invalid component field_id")
                    entry["field_id"] = fid
                lab = item.get("label")
                if lab is not None:
                    if not isinstance(lab, str) or not lab.strip() or len(lab.strip()) > 40:
                        raise ContinuityError("invalid component label")
                    entry["label"] = lab.strip()
                cleaned_components.append(entry)
                source_step_ids.append(sid)
            args["components"] = cleaned_components
            args["source_step_ids"] = source_step_ids
        else:
            source_step_ids = _normalize_step_id_list(
                raw.get("source_step_ids"), field="source_step_ids"
            )
            args["source_step_ids"] = source_step_ids
            labels = raw.get("component_labels")
            if labels is not None:
                if not isinstance(labels, list) or len(labels) != len(source_step_ids):
                    raise ContinuityError(
                        "component_labels must match source_step_ids length"
                    )
                cleaned = []
                for lab in labels:
                    if not isinstance(lab, str) or not lab.strip() or len(lab.strip()) > 40:
                        raise ContinuityError("invalid component label")
                    cleaned.append(lab.strip())
                args["component_labels"] = cleaned
            field_ids = raw.get("component_field_ids")
            if field_ids is not None:
                if not isinstance(field_ids, list) or len(field_ids) != len(
                    source_step_ids
                ):
                    raise ContinuityError(
                        "component_field_ids must match source_step_ids length"
                    )
                cleaned_f = []
                for fid in field_ids:
                    if fid is None:
                        cleaned_f.append(None)
                        continue
                    if not isinstance(fid, str) or not re.fullmatch(
                        r"[a-z][a-z0-9_]{0,39}", fid
                    ):
                        raise ContinuityError("invalid component_field_id")
                    cleaned_f.append(fid)
                args["component_field_ids"] = cleaned_f
    missing = raw.get("missing_categories")
    if missing is not None:
        if not isinstance(missing, list) or len(missing) > 12:
            raise ContinuityError("missing_categories must be a short list")
        args["missing_categories"] = [
            str(m).strip()[:80] for m in missing if str(m).strip()
        ][:12]
    bundle_label = raw.get("bundle_label")
    if bundle_label is not None:
        if not isinstance(bundle_label, str) or not bundle_label.strip() or len(bundle_label) > 160:
            raise ContinuityError("bundle_label invalid")
        args["bundle_label"] = bundle_label.strip()
    domain = raw.get("domain_template")
    if domain is not None:
        if not isinstance(domain, str) or domain not in {
            "painting_estimate",
            "event_budget",
            "research_comparison",
        }:
            raise ContinuityError("unknown domain_template")
        args["domain_template"] = domain
    return args


def _normalize_compose_extract_arguments(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContinuityError("compose.extract_fields arguments must be an object")
    for banned in ("authorization", "token", "credential", "folder", "code", "eval"):
        if banned in raw:
            raise ContinuityError(
                f"{banned} cannot be stored in a durable compose.extract_fields binding"
            )
    evidence_step_ids = _normalize_step_id_list(
        raw.get("evidence_step_ids"), field="evidence_step_ids"
    )
    schema = raw.get("schema")
    from project_guardian.structured_field_extraction import (
        ExtractionError,
        validate_extraction_schema,
    )

    try:
        cleaned_schema = validate_extraction_schema(schema)
    except ExtractionError as exc:
        raise ContinuityError(f"invalid extraction schema: {exc}") from exc
    args: Dict[str, Any] = {
        "evidence_step_ids": evidence_step_ids,
        "schema": cleaned_schema,
    }
    if "require_verified_required" in raw:
        args["require_verified_required"] = bool(raw.get("require_verified_required"))
    return args


def _normalize_compose_extract_records_arguments(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContinuityError("compose.extract_records arguments must be an object")
    for banned in ("authorization", "token", "credential", "folder", "code", "eval"):
        if banned in raw:
            raise ContinuityError(
                f"{banned} cannot be stored in a durable compose.extract_records binding"
            )
    evidence_step_ids = _normalize_step_id_list(
        raw.get("evidence_step_ids"), field="evidence_step_ids"
    )
    from project_guardian.structured_field_extraction import (
        ExtractionError,
        validate_record_schema,
    )

    try:
        cleaned_schema = validate_record_schema(raw.get("schema"))
    except ExtractionError as exc:
        raise ContinuityError(f"invalid record schema: {exc}") from exc
    args: Dict[str, Any] = {
        "evidence_step_ids": evidence_step_ids,
        "schema": cleaned_schema,
    }
    if "require_verified_required" in raw:
        args["require_verified_required"] = bool(raw.get("require_verified_required"))
    structures = raw.get("structures")
    if structures is not None:
        if not isinstance(structures, list) or not structures or len(structures) > 3:
            raise ContinuityError("structures must be a short list")
        allowed = {"markdown_table", "labeled_block", "bullet_list"}
        cleaned = []
        for s in structures:
            if s not in allowed:
                raise ContinuityError(f"unsupported structure: {s}")
            cleaned.append(s)
        args["structures"] = cleaned
    return args


def _normalize_compose_synthesize_arguments(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContinuityError("compose.synthesize arguments must be an object")
    for banned in ("authorization", "token", "credential", "folder", "draft"):
        if banned in raw:
            raise ContinuityError(
                f"{banned} cannot be stored in a durable compose.synthesize binding"
            )
    evidence_step_ids = _normalize_step_id_list(
        raw.get("evidence_step_ids"), field="evidence_step_ids"
    )
    mode = raw.get("mode", "summary")
    if mode not in {"summary", "comparison", "draft"}:
        raise ContinuityError("mode must be summary, comparison, or draft")
    args: Dict[str, Any] = {
        "evidence_step_ids": evidence_step_ids,
        "mode": mode,
    }
    aggregate_step_id = raw.get("aggregate_step_id")
    if aggregate_step_id is not None:
        if not isinstance(aggregate_step_id, str) or not re.fullmatch(
            r"step_[a-f0-9]{12}", aggregate_step_id
        ):
            raise ContinuityError("invalid aggregate_step_id")
        args["aggregate_step_id"] = aggregate_step_id
    phrases = raw.get("required_phrases")
    if phrases is not None:
        if not isinstance(phrases, list) or len(phrases) > 12:
            raise ContinuityError("required_phrases must be a short list")
        args["required_phrases"] = [
            str(p).strip()[:120] for p in phrases if str(p).strip()
        ][:12]
    banner = raw.get("banner")
    if banner is not None:
        if not isinstance(banner, str) or not banner.strip() or len(banner) > 120:
            raise ContinuityError("banner invalid")
        args["banner"] = banner.strip()
    scope_notes = raw.get("scope_notes")
    if scope_notes is not None:
        if not isinstance(scope_notes, str) or len(scope_notes.strip()) > 400:
            raise ContinuityError("scope_notes must be a short string")
        args["scope_notes"] = scope_notes.strip()
    domain = raw.get("domain_template")
    if domain is not None:
        if not isinstance(domain, str) or domain not in {
            "painting_estimate",
            "event_budget",
            "research_comparison",
        }:
            raise ContinuityError("unknown domain_template")
        args["domain_template"] = domain
    return args


def _normalize_step_capability_arguments(capability: str, raw: Any) -> Dict[str, Any]:
    if capability == "calculator.labor":
        return _normalize_labor_arguments(raw)
    if capability == "local.documents.search":
        return _normalize_documents_search_arguments(raw)
    if capability == "estimate.assemble":
        return _normalize_estimate_assemble_arguments(raw)
    if capability == "estimate.draft":
        return _normalize_estimate_draft_arguments(raw)
    if capability == "compose.aggregate_usd":
        return _normalize_compose_aggregate_arguments(raw)
    if capability == "compose.synthesize":
        return _normalize_compose_synthesize_arguments(raw)
    if capability == "compose.extract_fields":
        return _normalize_compose_extract_arguments(raw)
    if capability == "compose.extract_records":
        return _normalize_compose_extract_records_arguments(raw)
    raise ContinuityError("unsupported step capability")


def _admit_task_steps(document: Mapping[str, Any], *, allow_legacy_absence: bool = False) -> None:
    """Validate persisted structured steps without repairing or returning a projection.

    A legacy conversation record may omit the structured list (the existing
    outstanding_steps bootstrap). A committed checkpoint writer always emits
    task_steps, including the empty list. A present list is authoritative.
    Sparse writer/legacy rows may omit optional metadata; null is supported only
    for nullable metadata. History rows and result/argument objects keep their
    existing opaque, capability-specific schemas.
    """
    def refuse():
        raise ContinuityError("invalid persisted task steps")

    if "task_steps" not in document:
        if allow_legacy_absence:
            return
        refuse()
    rows = document["task_steps"]
    if type(rows) is not list or len(rows) > 40:
        refuse()
    fields = {"step_id", "description", "status", "order", "completed_utc",
              "completion_source", "completed_at_revision", "capability", "arguments",
              "expected_result_type", "verification_rule", "execution_status",
              "verification_status", "execution_receipt_id", "last_failure_category",
              "result_reference", "execution_history", "planned_capability", "prerequisite_step_ids"}
    ids = set()
    for order, row in enumerate(rows):
        if type(row) is not dict or set(row) - fields:
            refuse()
        sid = row.get("step_id")
        description = row.get("description")
        status = row.get("status")
        if (type(sid) is not str or not re.fullmatch(r"step_[a-f0-9]{12}", sid)
                or sid in ids or type(description) is not str
                or not description or description != description.strip()
                or len(description) > 400 or type(status) is not str
                or status not in ("pending", "completed")
                or type(row.get("order")) is not int or row["order"] != order):
            refuse()
        ids.add(sid)
        for field, choices in (
            ("execution_status", ("none", "succeeded", "failed")),
            ("verification_status", ("none", "verified", "failed")),
        ):
            if field in row and (type(row[field]) is not str or row[field] not in choices):
                refuse()
        capability = row.get("capability")
        if capability is not None and (type(capability) is not str
                                       or capability not in SUPPORTED_STEP_CAPABILITIES):
            refuse()
        for field in ("arguments", "result_reference"):
            if row.get(field) is not None and type(row[field]) is not dict:
                refuse()
        if "execution_history" in row:
            history = row["execution_history"]
            if type(history) is not list or len(history) > 12 or any(type(h) is not dict for h in history):
                refuse()
        for field in ("expected_result_type", "verification_rule", "execution_receipt_id",
                      "last_failure_category"):
            if row.get(field) is not None and type(row[field]) is not str:
                refuse()
        completed_utc = row.get("completed_utc")
        source = row.get("completion_source")
        revision = row.get("completed_at_revision")
        if status == "pending":
            if any(value is not None for value in (completed_utc, source, revision)):
                refuse()
        elif (type(completed_utc) is not str or not completed_utc.strip()
              or type(source) is not str or source not in ("operator", "operator_verified_execution")
              or type(revision) is not int or revision < 1):
            refuse()
        if "planned_capability" in row or "prerequisite_step_ids" in row:
            planned = row.get("planned_capability")
            deps = row.get("prerequisite_step_ids")
            if (type(planned) is not str or planned not in SUPPORTED_STEP_CAPABILITIES
                    or capability not in (None, planned) or type(deps) is not list or len(deps) > 8
                    or any(type(dep) is not str or not re.fullmatch(r"step_[a-f0-9]{12}", dep)
                           for dep in deps) or len(set(deps)) != len(deps)):
                refuse()

    # Reuse the writer's graph validator: planned prerequisites must exist,
    # IDs must be unique, and both plan and bound input edges must be acyclic.
    # Historical missing bound inputs remain subject to execution verification
    # (unlike explicit planned prerequisites, which are structural edges).
    from project_guardian.capability_composition import CompositionError, dependency_index
    try:
        dependency_index(rows)
    except (CompositionError, TypeError, ValueError, RecursionError):
        raise ContinuityError("invalid persisted task steps") from None


def _normalize_task_steps(raw: Any) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    if not isinstance(raw, list):
        return steps
    for idx, item in enumerate(raw[:40]):
        if not isinstance(item, dict):
            continue
        step_id = item.get("step_id")
        description = item.get("description")
        if not isinstance(step_id, str) or not re.fullmatch(r"step_[a-f0-9]{12}", step_id):
            continue
        if not isinstance(description, str) or not description.strip():
            continue
        status = item.get("status") if item.get("status") in {"pending", "completed"} else "pending"
        capability = item.get("capability")
        if capability is not None and capability not in SUPPORTED_STEP_CAPABILITIES:
            capability = None
        step = {
            "step_id": step_id,
            "description": description.strip()[:400],
            "status": status,
            "order": idx,
            "completed_utc": item.get("completed_utc") if status == "completed" else None,
            "completion_source": item.get("completion_source") if status == "completed" else None,
            "completed_at_revision": item.get("completed_at_revision")
            if status == "completed"
            else None,
            "capability": capability,
            "arguments": item.get("arguments") if isinstance(item.get("arguments"), dict) else None,
            "expected_result_type": item.get("expected_result_type"),
            "verification_rule": item.get("verification_rule"),
            "execution_status": item.get("execution_status")
            if item.get("execution_status") in {"none", "succeeded", "failed"}
            else "none",
            "verification_status": item.get("verification_status")
            if item.get("verification_status") in {"none", "verified", "failed"}
            else "none",
            "execution_receipt_id": item.get("execution_receipt_id"),
            "last_failure_category": item.get("last_failure_category"),
            "result_reference": item.get("result_reference")
            if isinstance(item.get("result_reference"), dict)
            else None,
            "execution_history": [
                h for h in (item.get("execution_history") or []) if isinstance(h, dict)
            ][:12],
        }
        if "planned_capability" in item or "prerequisite_step_ids" in item:
            planned = item.get("planned_capability")
            deps = item.get("prerequisite_step_ids")
            if (not isinstance(planned, str) or planned not in SUPPORTED_STEP_CAPABILITIES
                    or capability not in (None, planned)
                    or not isinstance(deps, list) or len(deps) > 8
                    or any(not isinstance(dep, str) or not re.fullmatch(r"step_[a-f0-9]{12}", dep)
                           for dep in deps) or len(set(deps)) != len(deps)):
                raise ContinuityError("invalid saved plan prerequisites")
            step.update(planned_capability=planned, prerequisite_step_ids=list(deps))
        steps.append(step)
    if any("planned_capability" in step for step in steps):
        from project_guardian.capability_composition import CompositionError, dependency_index
        try:
            dependency_index(steps)
        except CompositionError as exc:
            raise ContinuityError(str(exc)) from exc
    return steps


def _require_prerequisites(steps, target):
    from project_guardian.capability_composition import plan_prerequisites_ready
    if not plan_prerequisites_ready(target, {s["step_id"]: s for s in steps}):
        raise ContinuityError("verify the plan prerequisites before completing this step")


def _plan_rows(raw, *, include_notes=True):
    """Accept only plan intent, never model bindings, grants, status or receipt fields."""
    from project_guardian.capability_composition import (
        CompositionError, map_validated_plan_to_outstanding_steps, plan_indices,
    )
    if not isinstance(raw, list) or not 1 <= len(raw) <= 12:
        raise ContinuityError("apply requires 1..12 plan steps")
    clean, edges = [], []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ContinuityError("invalid plan step")
        cap, outcome = item.get("capability"), item.get("expected_outcome")
        if (not isinstance(cap, str) or cap not in SUPPORTED_STEP_CAPABILITIES
                or not isinstance(outcome, str) or not outcome.strip() or len(outcome) > 400
                or type(item.get("order", i)) is not int or item.get("order", i) != i):
            raise ContinuityError("invalid plan capability, order or expected outcome")
        clean.append({"capability": cap, "expected_outcome": outcome,
                      "notes": item.get("notes") if include_notes else ""})
        try:
            edges.append(plan_indices(item, i))
        except CompositionError as exc:
            raise ContinuityError(str(exc)) from exc
    try:
        labels = map_validated_plan_to_outstanding_steps({"steps": clean})
    except CompositionError as exc:
        raise ContinuityError(str(exc)) from exc
    if any("\n" in label or "\r" in label for label in labels):
        raise ContinuityError("plan steps must fit one line each")
    return [(label, item["capability"], deps) for label, item, deps in zip(labels, clean, edges)]


def _install_plan(existing, rows):
    # Apply is an explicit replacement. A matching label is no proof that the
    # new plan intended the old binding, folder, receipt or dependencies.
    done = [s for s in existing if s["status"] == "completed"]
    pending = _rebuild_pending_steps([], [row[0] for row in rows])
    if len(done) + len(pending) > 40:
        raise ContinuityError("insufficient space for all plan steps")
    for step, (_, cap, deps) in zip(pending, rows):
        step.update(planned_capability=cap,
                    prerequisite_step_ids=[pending[n]["step_id"] for n in deps])
    merged = done + pending
    for idx, step in enumerate(merged):
        step["order"] = idx
    return merged


def _same_plan(checkpoint, rows):
    pending = [s for s in _normalize_task_steps(checkpoint.get("task_steps"))
               if s["status"] == "pending"]
    return len(pending) == len(rows) and all(
        step["description"] == label and step.get("planned_capability") == cap
        and step.get("prerequisite_step_ids") == [pending[n]["step_id"] for n in deps]
        for step, (label, cap, deps) in zip(pending, rows))



def _sync_lists_from_task_steps(record: Dict[str, Any]) -> None:
    _admit_task_steps(record, allow_legacy_absence=True)
    steps = _normalize_task_steps(record.get("task_steps"))
    record["task_steps"] = steps
    record["outstanding_steps"] = [
        s["description"] for s in steps if s.get("status") == "pending"
    ]
    completed = [s["description"] for s in steps if s.get("status") == "completed"]
    step_descriptions = {s["description"] for s in steps}
    # Preserve any non-step completed_work notes while preferring structured completions.
    prior = [
        c
        for c in (record.get("completed_work") or [])
        if isinstance(c, str) and c.strip() and c.strip() not in step_descriptions
    ]
    record["completed_work"] = (completed + prior)[:20]


def _first_ready_pending_step(steps: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    from project_guardian.capability_composition import first_ready_pending_step

    return first_ready_pending_step(steps)


def _rebuild_pending_steps(
    existing: Sequence[Mapping[str, Any]],
    pending_descriptions: Sequence[str],
) -> List[Dict[str, Any]]:
    """Keep completed steps; rebuild pending list reusing IDs when descriptions match."""
    completed = [
        dict(s)
        for s in existing
        if isinstance(s, dict) and s.get("status") == "completed"
    ]
    pending_pool = [
        dict(s)
        for s in existing
        if isinstance(s, dict) and s.get("status") == "pending"
    ]
    used_ids: set[str] = set()
    new_pending: List[Dict[str, Any]] = []
    for desc in pending_descriptions:
        match = None
        for candidate in pending_pool:
            if candidate["step_id"] in used_ids:
                continue
            if candidate.get("description") == desc:
                match = candidate
                break
        if match is None:
            match = {
                "step_id": _new_step_id(),
                "description": desc,
                "status": "pending",
                "completed_utc": None,
                "completion_source": None,
                "completed_at_revision": None,
                "capability": None,
                "arguments": None,
                "execution_status": "none",
                "verification_status": "none",
                "execution_history": [],
            }
        else:
            match["description"] = desc
            match["status"] = "pending"
            match["completed_utc"] = None
            match["completion_source"] = None
            match["completed_at_revision"] = None
            # Preserve capability binding and prior execution evidence.
        used_ids.add(match["step_id"])
        new_pending.append(match)
    merged = completed + new_pending
    if len(merged) > 40:
        raise ContinuityError("insufficient space for all task steps")
    for idx, step in enumerate(merged):
        step["order"] = idx
    return merged


def estimate_tokens(text: str) -> int:
    """Conservative char/4 estimate when a tokenizer is unavailable."""
    if not text:
        return 0
    return max(1, (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN)


def configured_context_budget_tokens() -> int:
    raw = os.environ.get("ELYSIA_CONTEXT_BUDGET_TOKENS", "").strip()
    if not raw:
        return DEFAULT_CONTEXT_BUDGET_TOKENS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_CONTEXT_BUDGET_TOKENS
    return max(256, min(value, 8192))


def _admit_storage_path(path: Path | str, *, directory: bool = False) -> Path:
    from project_guardian.contained_startup import (
        ContainedStartupError, admit_runtime_storage_path,
    )
    try:
        return admit_runtime_storage_path(path, directory=directory)
    except ContainedStartupError as exc:
        raise ContinuityError("Unsafe or unavailable conversation storage path") from exc


def _admit_json_destination(path: Path) -> Path:
    path = _admit_storage_path(path)
    _admit_storage_path(path.with_suffix(path.suffix + ".tmp"))
    return path


def _json_write_text(payload: Mapping[str, Any]) -> str:
    # Keep the historical writer policy (including permissive numeric values).
    return json.dumps(payload, indent=2, ensure_ascii=True) + "\n"


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path = _admit_json_destination(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    data = _json_write_text(payload)
    tmp.write_text(data, encoding="utf-8")
    # Windows-friendly replace
    os.replace(str(tmp), str(path))
    # Readback verification
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or loaded.get("schema") != payload.get("schema"):
        raise ContinuityError("checkpoint/conversation readback failed")


def _safe_title(text: str) -> str:
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return "Untitled conversation"
    return cleaned[:80]


# The dashboard creates a fresh store for each request. Share the same
# in-process lock for each resolved store root, including index initialization.
_STORE_LOCKS = WeakValueDictionary()
_STORE_LOCKS_GUARD = threading.Lock()


@dataclass
class ConversationStore:
    root: Path
    outcome_store: Any = None
    initialize: bool = True

    def __post_init__(self) -> None:
        # Keep the admitted lexical root. Resolving a redirected child first
        # would lose the disposable parent's identity and redirect feedback too.
        self.root = _admit_storage_path(self.root, directory=True)
        with _STORE_LOCKS_GUARD:
            self._lock = _STORE_LOCKS.get(self.root)
            if self._lock is None:
                self._lock = threading.Lock()
                _STORE_LOCKS[self.root] = self._lock
        from project_guardian.composition_outcome_feedback import resolve_outcome_feedback_root

        disposable = self.root.parent if self.root.name == "conversations" else self.root
        outcome_root = resolve_outcome_feedback_root(disposable)
        self._outcome_root = outcome_root if self.outcome_store is None else None
        with self._lock:
            # Preflight every shared destination and existing conversation
            # before creating even the index or the derived outcome store.
            self._admit_shared_paths()
            index = self._index_path()
            missing_identity = self.initialize and (
                not self._storage_present(index)
                or (self._outcome_root is not None
                    and not self._storage_present(self._outcome_root / "store.json"))
            )
            # Missing identity plus ANY pending execution residue is degraded
            # state, not a fresh store. Do not parse receipts to infer safety;
            # even a genuine legacy marker cannot authorize initialization.
            self._admit_layout(reject_pending=missing_identity)
            # Advisory observation has no reason to initialize missing state.
            if self.initialize:
                self.root.mkdir(parents=True, exist_ok=True)
                if not index.exists():
                    _atomic_write_json(
                        index,
                        {"schema": "elysia.conversation-index.v1", "conversations": []},
                    )
            # Keep both default initialization operations under the same root
            # lock as admission. An injected outcome store is not ours to scan
            # or initialize; the conversation index fence still applies.
            if self.outcome_store is None:
                try:
                    from project_guardian.composition_outcome_feedback import (
                        OutcomeFeedbackStore,
                    )

                    self.outcome_store = OutcomeFeedbackStore(outcome_root, initialize=self.initialize)
                except Exception:
                    if not self.initialize:
                        raise ContinuityError("plan task state unavailable") from None
                    self.outcome_store = None

    def _index_path(self) -> Path:
        return _admit_json_destination(self.root / "index.json")

    def _admit_shared_paths(self) -> None:
        _admit_storage_path(self.root, directory=True)
        self._index_path()
        if self._outcome_root is not None:
            _admit_storage_path(self._outcome_root, directory=True)
            for name in ("store.json", "store.json.bak", "store.json.tmp"):
                _admit_storage_path(self._outcome_root / name)

    @staticmethod
    def _storage_present(path: Path) -> bool:
        # Call only for admitted paths. Do not let an access/inspection error
        # become apparent absence (Path.exists/is_dir can suppress errors).
        try:
            path.lstat()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise ContinuityError("Cannot inspect conversation storage layout") from exc

    def _admit_layout(self, *, reject_pending: bool = False) -> None:
        self._admit_shared_paths()
        try:
            if self._storage_present(self.root):
                for child in self.root.iterdir():
                    # Windows enumeration preserves spelling even when a
                    # differently cased name addresses the same directory.
                    # Only widen the degraded initialization fence, not the
                    # accepted public conversation-ID grammar.
                    name = child.name.lower() if reject_pending else child.name
                    if re.fullmatch(r"conv_[a-f0-9]{16}", name):
                        # Inspect every enumerated spelling, not the folded
                        # path (which could miss residue on a case-sensitive
                        # volume). Never coalesce distinct directory entries.
                        self._admit_conv_footprint(child, reject_pending=reject_pending)
        except OSError as exc:
            raise ContinuityError("Cannot inspect conversation storage layout") from exc

    def _conv_dir(self, conversation_id: str) -> Path:
        self._admit_shared_paths()
        return self._admit_conv_directory(conversation_id)

    def _admit_conv_directory(self, conversation_id: str) -> Path:
        checked_conversation_id(conversation_id)
        return self._admit_conv_footprint(self.root / conversation_id)

    def _admit_conv_footprint(self, directory: Path, *, reject_pending: bool = False) -> Path:
        directory = _admit_storage_path(directory, directory=True)
        # Check the complete known per-conversation footprint before any
        # record/checkpoint/archive operation, including recoverable journals.
        for name in ("conversation.json", "conversation.json.tmp", "checkpoint.json",
                     "checkpoint.json.tmp", "messages_archive.jsonl"):
            _admit_storage_path(directory / name)
        try:
            if self._storage_present(directory):
                for child in directory.iterdir():
                    # Match ordinary Windows case aliases conservatively on
                    # every host during the missing-identity check. The real
                    # enumerated entry still goes through path/link admission.
                    name = child.name.lower() if reject_pending else child.name
                    if name.endswith((".pending.json", ".pending.json.tmp")):
                        _admit_storage_path(child)
                        if reject_pending:
                            raise ContinuityError(
                                "Pending execution state with missing identity storage; initialization refused"
                            )
        except OSError as exc:
            raise ContinuityError("Cannot inspect conversation storage layout") from exc
        return directory

    def _conv_path(self, conversation_id: str) -> Path:
        return self._conv_dir(conversation_id) / "conversation.json"

    def _checkpoint_path(self, conversation_id: str) -> Path:
        return self._conv_dir(conversation_id) / "checkpoint.json"

    def list_conversations(self) -> List[Dict[str, Any]]:
        with self._lock:
            index = json.loads(self._index_path().read_text(encoding="utf-8"))
            rows = index.get("conversations") or []
            return [r for r in rows if isinstance(r, dict)]

    def create(
        self,
        *,
        title: str = "",
        objective: str = "",
        completion_condition: str = "",
        constraints: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        conversation_id = "conv_" + uuid.uuid4().hex[:16]
        now = _utc_now()
        record = {
            "schema": SCHEMA_CONVERSATION,
            "conversation_id": conversation_id,
            "title": _safe_title(title or objective or "Conversation"),
            "objective": checked_objective(objective or ""),
            "completion_condition": checked_completion_condition(completion_condition),
            "constraints": checked_constraints(constraints),
            "confirmed_facts": [],
            "assumptions": [],
            "memory_refs": [],
            "completed_work": [],
            "outstanding_steps": [],
            "task_steps": [],
            "status": "active",
            "next_safe_action": "",
            "advancement_needs_review": False,
            "unresolved_questions": [],
            "messages": [],
            "checkpoint_revision": 0,
            "created_utc": now,
            "updated_utc": now,
            "last_rollover_utc": None,
            "operator_task_state": {
                "locked": False,
                "outstanding_steps": False,
                "next_safe_action": False,
                "updated_utc": None,
                "source": None,
            },
            "authorization_note": "No tool authorization is stored with this conversation.",
        }
        with self._lock:
            d = self._conv_dir(conversation_id)
            index = self._prepare_normal_write_unlocked(record)
            d.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(self._conv_path(conversation_id), record)
            _atomic_write_json(self._index_path(), index)
        return record

    def get(self, conversation_id: str) -> Dict[str, Any]:
        with self._lock:
            return self._load_unlocked(conversation_id)

    @staticmethod
    def _current_evidence_checker(
        steps: Sequence[Mapping[str, Any]], *, authorize_documents_search: bool = False,
        documents_folder: Optional[str] = None,
    ):
        """Request-local verifier over the supplied record snapshot; no writes."""
        from project_guardian.capability_composition import (
            _dependency_ids, CompositionError, DOMAIN_TEMPLATES,
            aggregate_usd_amounts, assemble_estimate_subtotal,
            extract_amount_usd_from_required, resolve_upstream_amount,
        )
        from project_guardian.structured_field_extraction import (
            ExtractionError, aggregate_record_line_items,
        )
        from project_guardian.local_documents_search import (
            DEFAULT_MAX_EXCERPT_CHARS, DEFAULT_MAX_MATCHES, DocumentSearchError,
            expand_document_reference_excerpts, expand_document_tail_paths, folder_fingerprint, meets_evidence_criteria,
            reconstruct_document_tail, verify_document_matches,
        )

        by_id = {s["step_id"]: s for s in steps}
        checked = {}

        def current_document(step, args, history):
            if (authorize_documents_search is not True
                    or not isinstance(documents_folder, str) or not documents_folder.strip()):
                return False
            ref = step.get("result_reference") or {}
            stored_excerpts = ref.get("excerpts")
            tail = history.get("verification_tail")
            count = ref.get("match_count")
            if (type(count) is not int or not 1 <= count <= DEFAULT_MAX_MATCHES
                    or not isinstance(stored_excerpts, list) or len(stored_excerpts) != min(6, count)):
                return False
            try:
                identity = folder_fingerprint(documents_folder)
                # A fresh grant authorizes reads, not rebinding the original
                # source identity to a different saved reference.
                expected_fp = args.get("folder_fingerprint")
                expected_label = args.get("folder_label")
                if (expected_fp and expected_fp != identity
                        or expected_label and (Path(documents_folder).name != expected_label
                                               or ref.get("folder_label") != expected_label)):
                    return False
                excerpts = expand_document_reference_excerpts(ref)
                if (identity != ref.get("folder_fingerprint")
                        or any(not isinstance(hit, dict)
                               or hit.get("folder_fingerprint") != identity
                               or expected_label and hit.get("folder_label") != expected_label
                               or not isinstance(hit.get("excerpt"), str)
                               or len(hit["excerpt"]) > DEFAULT_MAX_EXCERPT_CHARS + 2
                               for hit in excerpts)):
                    return False
                hits = list(excerpts)
                if count > 6:
                    # Do not store another body of UTF-8 excerpts in checkpoints.
                    # Check manifest integrity before reading only its captured
                    # sources, then compare all regenerated match/source digests.
                    # Compact schema: [ordered source paths, match digest,
                    # folder-bound manifest digest].
                    if not isinstance(tail, list) or len(tail) != 3:
                        return False
                    path_payload, matches_sha256, manifest_sha256 = tail
                    paths = expand_document_tail_paths(path_payload)
                    if (not isinstance(paths, list)
                            or not 1 <= len(paths) <= count - 6
                            or not all(isinstance(path, str) for path in paths)
                            or not isinstance(matches_sha256, str)
                            or re.fullmatch(r"[A-Za-z0-9_-]{43}", matches_sha256) is None):
                        return False
                    # New compact references bind their exact prefix rows and
                    # common scope to the same manifest, without another digest.
                    proof = _compact_document_digest(
                        [identity, ref["folder_label"], stored_excerpts, paths, matches_sha256]
                        if "excerpt_format" in ref else [identity, paths, matches_sha256])
                    if manifest_sha256 != proof:
                        return False
                    rebuilt = reconstruct_document_tail(
                        documents_folder, args["query"], excerpts, paths,
                        count=count - 6, authorize_search=True)
                    if _document_tail_digest(rebuilt) != matches_sha256:
                        return False
                    hits.extend(rebuilt)
                elif tail is not None or "verification_tail_sha256" in history:
                    return False
                result = verify_document_matches(
                    documents_folder, hits, authorize_search=True, query=args["query"])
                return (result.get("ok") is True and result.get("exact_verified") is True
                        and result.get("verified_count") == len(hits)
                        and result.get("folder_fingerprint") == identity
                        and (not expected_label or result.get("folder_label") == expected_label)
                        and meets_evidence_criteria(
                            hits, min_matches=args["min_matches"],
                            required_substring=args.get("required_substring"),
                            expected_relative_path=args.get("expected_relative_path"))[0])
            except (DocumentSearchError, OSError, ValueError):
                return False

        def expected_bundle(step, args):
            """Re-use the execution-time calculation and input link constructors."""
            capability = step["capability"]
            if capability == "estimate.assemble":
                material, material_link = resolve_upstream_amount(
                    steps, args["material_step_id"], expected_capability="local.documents.search")
                labor, labor_link = resolve_upstream_amount(
                    steps, args["labor_step_id"], expected_capability="calculator.labor")
                return assemble_estimate_subtotal(
                    material_usd=material, labor_usd=labor,
                    material_link=material_link, labor_link=labor_link)
            template = DOMAIN_TEMPLATES.get(args.get("domain_template") or "", {})
            missing = args.get("missing_categories") or list(template.get("missing_categories") or [])
            if args.get("line_items"):
                li = args["line_items"]
                source = by_id[li["record_step_id"]]
                if source["capability"] != "compose.extract_records":
                    raise CompositionError("invalid line-item source")
                assembled = aggregate_record_line_items(
                    source["result_reference"].get("records") or [],
                    quantity_field=li["quantity_field"], unit_price_field=li["unit_price_field"])
                return {
                    "subtotal_usd": assembled["subtotal_usd"],
                    "components": {item["record_id"]: item["extension_usd"]
                                   for item in assembled["line_items"]},
                    "missing_cost_categories": missing,
                    "inputs": {"line_items": assembled["line_items"],
                               "record_step_id": li["record_step_id"]},
                }
            components = []
            specs = args.get("components")
            if not specs:
                ids = args["source_step_ids"]
                labels = args.get("component_labels") or [f"item_{i+1}" for i in range(len(ids))]
                fields = args.get("component_field_ids") or [None] * len(ids)
                specs = [{"step_id": sid, "label": label, "field_id": field}
                         for sid, label, field in zip(ids, labels, fields)]
            for i, spec in enumerate(specs):
                amount, link = resolve_upstream_amount(
                    steps, spec["step_id"], field_id=spec.get("field_id"))
                label = spec.get("label") or spec.get("field_id") or f"item_{i+1}"
                components.append({**link, "amount_usd": amount, "label": label})
            return aggregate_usd_amounts(components=components, missing_categories=missing)

        def current(step_id):
            if step_id in checked:
                return checked[step_id]
            checked[step_id] = False  # cycles and missing prerequisites fail closed
            step = by_id.get(step_id)
            if not step or step["status"] != "completed":
                return False
            if not all(current(dep) for dep in step.get("prerequisite_step_ids", ())):
                return False
            ref = step.get("result_reference") or {}
            receipt = step.get("execution_receipt_id")
            if (ref.get("stale") or step.get("verification_status") != "verified"
                    or step.get("execution_status") != "succeeded"
                    or not receipt or ref.get("execution_id") != receipt):
                return False
            history = [h for h in step["execution_history"] if h.get("execution_id") == receipt]
            if (len(history) != 1 or history[0].get("verified") is not True
                    or history[0].get("checkpoint_revision") != step["completed_at_revision"]
                    or history[0].get("result") != ref.get("result")):
                return False
            try:
                capability = step["capability"]
                args = _normalize_step_capability_arguments(capability, step["arguments"])
                if capability == "local.documents.search":
                    checked[step_id] = (
                        history[0].get("amount_usd") == ref.get("amount_usd")
                        == extract_amount_usd_from_required(args.get("required_substring"))
                        and history[0].get("match_count") == ref.get("match_count")
                        and current_document(step, args, history[0]))
                elif all(current(dep) for dep in _dependency_ids(args)):
                    if capability in ("estimate.assemble", "compose.aggregate_usd"):
                        expected = expected_bundle(step, args)
                        checked[step_id] = (
                            ref.get("result") == ref.get("amount_usd") == expected["subtotal_usd"]
                            and all(ref.get(key) == expected[key] for key in
                                    ("components", "missing_cost_categories", "inputs")))
                    elif capability in ("estimate.draft", "compose.synthesize"):
                        digest = ref.get("draft_sha256")
                        checked[step_id] = (
                            isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) is not None
                            and history[0].get("draft_sha256") == digest)
                        if capability == "estimate.draft":
                            source = by_id[args["assemble_step_id"]]
                            checked[step_id] = (checked[step_id]
                                and source["capability"] == "estimate.assemble"
                                and ref.get("assemble_step_id") == source["step_id"]
                                and ref.get("subtotal_usd") == source["result_reference"].get("amount_usd"))
                    elif capability == "calculator.labor":
                        checked[step_id] = ref.get("amount_usd") == ref.get("result")
                    else:
                        checked[step_id] = True
            except (ContinuityError, CompositionError, ExtractionError, KeyError, TypeError, ValueError, ArithmeticError):
                return False
            return checked[step_id]

        return current

    @staticmethod
    def _chat_document_snapshot(record, steps, step_ids, summary_keys):
        """Only the admitted receipt ancestry and exposed summary slots."""
        selected = sorted((s for s in steps if s["step_id"] in step_ids),
                          key=lambda s: s["step_id"])
        return _canonical({
            "steps": selected,
            "summaries": {key: record.get(key) for key in summary_keys},
        })

    def _capture_chat_document_proof(self, record, steps, current, projected,
                                     owners, completed_ids, include_recent):
        """Select initially current, exposed document-backed receipt roots.

        Historical replies have no receipt IDs; when history is exposed, all
        current bound completions may support it, just as withholding checks do.
        """
        from project_guardian.capability_composition import _dependency_ids

        by_id = {s["step_id"]: s for s in steps}
        candidates = {sid for sid in completed_ids if sid in by_id}
        if include_recent and not projected["withhold_recent"]:
            candidates.update(s["step_id"] for s in steps
                              if s["capability"] in SUPPORTED_STEP_CAPABILITIES)
        candidates.update(owners.values())
        roots, ancestry = set(), set()
        for sid in candidates:
            if sid not in by_id or not current(sid):
                continue
            pending, visited = [sid], set()
            while pending:
                dep = pending.pop()
                if dep in visited:
                    continue
                visited.add(dep)
                step = by_id[dep]  # current() admitted all required dependencies
                args = _normalize_step_capability_arguments(step["capability"], step["arguments"])
                pending.extend(_dependency_ids(args) | set(step.get("prerequisite_step_ids", ())))
            if any(by_id[dep]["capability"] == "local.documents.search" for dep in visited):
                roots.add(sid)
                ancestry.update(visited)
        if not roots:
            return {}
        summary_keys = sorted(key for key, sid in owners.items() if sid in roots)
        return {
            "root_ids": tuple(sorted(roots)),
            "step_ids": tuple(sorted(ancestry)),
            "summary_keys": tuple(summary_keys),
            "snapshot": self._chat_document_snapshot(record, steps, ancestry, summary_keys),
        }

    def verify_chat_document_sources(self, proof, *, authorize_documents_search, documents_folder):
        """Reobserve only captured receipt sources, never rerun folder search."""
        if not proof:
            return
        try:
            steps = json.loads(proof["snapshot"])["steps"]
            current = self._current_evidence_checker(
                steps, authorize_documents_search=authorize_documents_search,
                documents_folder=documents_folder)
            if all(current(sid) for sid in proof["root_ids"]):
                return
        except (ContinuityError, OSError, TypeError, ValueError, KeyError):
            pass
        raise ConstraintConflict("Chat document summary changed or unavailable. Refresh and retry.") from None

    @classmethod
    def _require_chat_document_identity(cls, record, proof):
        """Under the existing record lock, compare the exact admitted ancestry."""
        if not proof:
            return
        try:
            steps = _normalize_task_steps(record.get("task_steps"))
            if cls._chat_document_snapshot(record, steps, proof["step_ids"],
                                            proof["summary_keys"]) == proof["snapshot"]:
                return
        except (ContinuityError, TypeError, ValueError, KeyError):
            pass
        raise ConstraintConflict("Chat document summary changed or unavailable. Refresh and retry.") from None

    def chat_summaries(
        self, conversation_id: str, *, authorize_documents_search: bool = False,
        documents_folder: Optional[str] = None,
        document_proof: Optional[Dict[str, Any]] = None,
        completed_step_ids: Sequence[str] = (),
        include_recent: bool = False,
    ) -> Dict[str, Any]:
        """Project saved computations for this request without changing task history."""
        from project_guardian.capability_composition import DOMAIN_TEMPLATES

        record = self.get(conversation_id)
        steps = _normalize_task_steps(record.get("task_steps"))
        by_id = {s["step_id"]: s for s in steps}
        current = self._current_evidence_checker(
            steps, authorize_documents_search=authorize_documents_search,
            documents_folder=documents_folder)

        def matches_summary(key, value, owner):
            ref = owner["result_reference"]
            capability = owner["capability"]
            if value.get("approved") is not False:
                return False
            if key == "estimate_bundle":
                schema = {"estimate.assemble": "elysia.estimate-bundle.v1",
                          "compose.aggregate_usd": "elysia.compose-bundle.v1"}.get(capability)
                return (schema is not None and value.get("schema") == schema
                        and value.get("subtotal_usd") == ref.get("amount_usd")
                        and (capability != "compose.aggregate_usd" or value.get("capability") == capability)
                        and all(value.get(k) == ref.get(k) for k in
                                ("components", "missing_cost_categories", "inputs")))
            text = value.get("text")
            if (not isinstance(text, str)
                    or hashlib.sha256(text.encode("utf-8")).hexdigest() != ref.get("draft_sha256")
                    or value.get("draft_sha256") != ref.get("draft_sha256")):
                return False
            if capability == "estimate.draft":
                return (value.get("schema") == "elysia.estimate-draft.v1"
                        and value.get("subtotal_usd") == ref.get("subtotal_usd")
                        and value.get("assemble_step_id") == ref.get("assemble_step_id")
                        and value.get("banner") == "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY")
            if capability == "compose.synthesize":
                args = _normalize_step_capability_arguments(capability, owner["arguments"])
                tmpl = DOMAIN_TEMPLATES.get(args.get("domain_template") or "", {})
                banner = str(args.get("banner") or tmpl.get("banner")
                             or "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY")
                mode = str(args.get("mode") or tmpl.get("draft_mode") or "summary")
                return (value.get("schema") == "elysia.compose-synthesis.v1"
                        and value.get("capability") == capability
                        and value.get("mode") == ref.get("mode") == mode
                        and value.get("banner") == banner and value.get("subtotal_usd") is None)
            return False

        # Assess historical bound completions independently of the last-written summary slots.
        bound_steps = [s for s in steps if s["capability"] in SUPPORTED_STEP_CAPABILITIES]
        stale_steps = {s["step_id"] for s in bound_steps
                       if (s["status"] == "completed" or s.get("execution_receipt_id"))
                       and not current(s["step_id"])}
        # Re-executed/reopened steps retain earlier receipts, but saved messages
        # do not identify the receipt generation that supplied their claims.
        prior_generations = any(
            h.get("verified") is True and h.get("execution_id") != s.get("execution_receipt_id")
            or h.get("event") == "reopened"
            for s in bound_steps for h in s["execution_history"])
        projected = {}
        valid_owners = {}
        for key in ("estimate_bundle", "estimate_draft"):
            value = record.get(key)
            if isinstance(value, dict) and value.get("stale") is not True:
                owners = [s for s in steps if value.get("execution_id")
                          and s.get("execution_receipt_id") == value["execution_id"]]
                if (len(by_id) != len(steps) or len(owners) != 1
                        or not current(owners[0]["step_id"])
                        or not matches_summary(key, value, owners[0])):
                    stale_steps.update(s["step_id"] for s in owners)
                    value = {"stale": True}
                else:
                    valid_owners[key] = owners[0]["step_id"]
            elif value is not None:
                value = {"stale": True}
            projected[key] = value
        projected["stale_step_ids"] = sorted(stale_steps)
        projected["withhold_recent"] = bool(stale_steps or prior_generations or len(by_id) != len(steps)
            or any(isinstance(v, dict) and v.get("stale") is True for v in projected.values()))
        if document_proof is not None:
            document_proof.clear()
            if authorize_documents_search is True:
                exposed = [sid for sid in completed_step_ids if sid not in stale_steps][:8]
                document_proof.update(self._capture_chat_document_proof(
                    record, steps, current, projected, valid_owners, exposed, include_recent))
        return projected

    def get_checkpoint(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            # Checkpoint-only access is still a view of an authoritative
            # conversation; an invalid record cannot be recovered by exposing
            # its healthy (or absent) checkpoint. Internal callers already load.
            self._load_unlocked(conversation_id)
            return self._get_checkpoint_unlocked(conversation_id)

    def _get_checkpoint_unlocked(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        path = self._checkpoint_path(conversation_id)
        if not path.is_file():
            return None
        data = _decode_checkpoint_json(path.read_text(encoding="utf-8"))
        return self._admit_checkpoint(data, conversation_id)

    def _observe_plan_review_unlocked(self, conversation_id: str, *, strict_record: bool = False):
        """Read a bound review snapshot under the caller's existing store lock.

        Unlike record-only recovery, a positive revision requires a strictly
        admitted checkpoint. A missing file is legitimate only at revision zero.
        """
        if strict_record:
            # Offline redemption binds to an existing admitted task, not a
            # newly initialized index or a permissively decoded record.
            self._admit_layout()
            if not self._index_path().is_file():
                raise ContinuityError("plan task state unavailable")
        record = (self._load_unlocked(conversation_id, strict_record=True)
                  if strict_record else self._load_unlocked(conversation_id))
        revision = record.get("checkpoint_revision")
        if (type(revision) is not int or revision < 0
                or type(record.get("objective")) is not str
                or type(record.get("completion_condition")) is not str
                or type(record.get("constraints")) is not list
                or any(type(item) is not str for item in record["constraints"])):
            raise ContinuityError("plan task state unavailable")
        _admit_review_calculator_completions(record)
        path = self._checkpoint_path(conversation_id)
        try:
            path.lstat()
        except FileNotFoundError:
            if revision == 0:
                return record, None
            raise ContinuityError("plan task state unavailable")
        checkpoint = self._get_checkpoint_unlocked(conversation_id)
        if (revision == 0 or checkpoint is None
                or type(checkpoint.get("revision")) is not int
                or checkpoint["revision"] != revision
                or _canonical(_normalize_task_steps(record.get("task_steps")))
                   != _canonical(_normalize_task_steps(checkpoint.get("task_steps")))):
            raise ContinuityError("plan task state unavailable")
        return record, checkpoint

    @staticmethod
    def _admit_checkpoint(data: Any, conversation_id: str) -> Dict[str, Any]:
        if not isinstance(data, dict) or data.get("schema") != SCHEMA_CHECKPOINT:
            raise ContinuityError("malformed checkpoint")
        if data.get("conversation_id") != conversation_id:
            raise ContinuityError("checkpoint identity mismatch")
        # Legacy/unverified content is not a usable predecessor. Keep identity
        # errors distinct so only the explicit record-only readers can degrade.
        stored = data.get("content_sha256")
        try:
            committed = isinstance(stored, str) and stored == _checkpoint_content_sha256(data)
        except (TypeError, ValueError, OverflowError, RecursionError):
            committed = False
        if not committed:
            raise CheckpointCommitmentError("checkpoint content commitment mismatch")
        _admit_task_steps(data)
        return data

    def _verify_checkpoint_readback_unlocked(
        self, path: Path, checkpoint: Mapping[str, Any], previous: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        try:
            loaded = self._admit_checkpoint(
                _decode_checkpoint_json(path.read_text(encoding="utf-8")), checkpoint["conversation_id"])
            if loaded["content_sha256"] == checkpoint["content_sha256"]:
                return loaded
        except (OSError, ValueError, RecursionError):
            pass
        if previous is not None:
            _atomic_write_json(path, previous)
        raise ContinuityError("checkpoint readback mismatch")

    def _load_prior_checkpoint_unlocked(
        self, conversation_id: str, path: Path,
    ) -> Optional[Dict[str, Any]]:
        # Preserve the historical absent/unreadable recovery convention,
        # but never treat a successfully decoded foreign record as absent.
        if not path.is_file():
            return None
        try:
            data = _decode_checkpoint_json(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return self._admit_checkpoint(data, conversation_id)

    def update_task_fields(
        self, conversation_id: str, updates: Mapping[str, Any], *,
        require_chat_checkpoint_admission: bool = False,
    ) -> Dict[str, Any]:
        """Host-side field merge. Operator-locked next/outstanding cannot be overwritten here."""
        completion = (checked_completion_condition(updates["completion_condition"])
                      if "completion_condition" in updates else None)
        with self._lock:
            record = self._load_unlocked(conversation_id)
            if require_chat_checkpoint_admission:
                # Chat will read this checkpoint as continuity context. Admit it
                # under the same lock before merging or persisting chat fields.
                self._get_checkpoint_unlocked(conversation_id)
            ops = record.get("operator_task_state") if isinstance(record.get("operator_task_state"), dict) else {}
            if completion is not None:
                record["completion_condition"] = completion
            for key in (
                "objective",
                "next_safe_action",
                "status",
                "title",
            ):
                if key in updates and isinstance(updates[key], str):
                    if key == "next_safe_action" and ops.get("next_safe_action"):
                        # Explicit operator correction wins over model/host summaries.
                        continue
                    record[key] = (
                        checked_objective(updates[key]) if key == "objective"
                        else updates[key].strip()[:800]
                    )
            if "constraints" in updates:
                record["constraints"] = checked_constraints(updates["constraints"])
            for key in (
                "confirmed_facts",
                "assumptions",
                "completed_work",
                "outstanding_steps",
                "unresolved_questions",
                "memory_refs",
            ):
                if key in updates and isinstance(updates[key], list):
                    if key == "outstanding_steps" and ops.get("outstanding_steps"):
                        continue
                    cleaned = []
                    for item in updates[key][:20]:
                        if isinstance(item, str) and item.strip():
                            cleaned.append(item.strip()[:400])
                        elif isinstance(item, dict):
                            # memory_refs may be {fact_id, revision} without statement text required
                            ref = {}
                            if isinstance(item.get("fact_id"), str):
                                ref["fact_id"] = item["fact_id"][:64]
                            if "revision" in item:
                                try:
                                    ref["revision"] = int(item["revision"])
                                except (TypeError, ValueError):
                                    pass
                            if ref:
                                cleaned.append(ref)
                    record[key] = cleaned
            # Structured task_steps are operator-controlled; never accept model/host merges.
            updates_dict = dict(updates)
            updates_dict.pop("task_steps", None)
            record["updated_utc"] = _utc_now()
            index = self._prepare_normal_write_unlocked(record)
            _atomic_write_json(self._conv_path(conversation_id), record)
            _atomic_write_json(self._index_path(), index)
            return record

    @staticmethod
    def _plan_document_sources(steps, target, *, include_target=False):
        """Collect document receipts in the plan and bound-input ancestry."""
        from project_guardian.capability_composition import _dependency_ids

        by_id = {s["step_id"]: s for s in steps}
        documents = set()
        seen = set()
        def visit(step):
            sid = step["step_id"]
            if sid in seen:
                return
            seen.add(sid)
            if step.get("capability") == "local.documents.search":
                documents.add(sid)
            for dep in (set(step.get("prerequisite_step_ids", ()))
                        | _dependency_ids(step.get("arguments") or {})):
                if dep in by_id:
                    visit(by_id[dep])

        if include_target:
            visit(target)
        else:
            for dep in (set(target.get("prerequisite_step_ids", ()))
                        | _dependency_ids(target.get("arguments") or {})):
                if dep in by_id:
                    visit(by_id[dep])
        return documents

    @classmethod
    def plan_readiness(cls, record: Mapping[str, Any]) -> Dict[str, List[str]]:
        """No source I/O: historical receipt and current-readiness are distinct."""
        from project_guardian.capability_composition import plan_prerequisites_ready
        steps = _normalize_task_steps(record.get("task_steps"))
        by_id = {s["step_id"]: s for s in steps}
        blocked, recheck = [], []
        for step in steps:
            if step["status"] != "pending":
                continue
            if not plan_prerequisites_ready(step, by_id):
                blocked.append(step["step_id"])
            elif "planned_capability" in step and cls._plan_document_sources(steps, step):
                recheck.append(step["step_id"])
        return {"blocked_plan_steps": blocked + recheck,
                "historically_blocked_plan_steps": blocked,
                "plan_evidence_recheck_steps": recheck}

    @classmethod
    def blocked_plan_steps(cls, record: Mapping[str, Any]) -> List[str]:
        return cls.plan_readiness(record)["blocked_plan_steps"]

    def _require_current_plan_evidence(self, steps, target, *, include_target=False,
                                       authorize_documents_search=False, documents_folder=None):
        if "planned_capability" not in target:
            return
        source_ids = self._plan_document_sources(steps, target, include_target=include_target)
        if not source_ids:
            return
        if authorize_documents_search is not True:
            raise ContinuityError("current plan prerequisite evidence not authorized for this request")
        if not isinstance(documents_folder, str) or not documents_folder.strip():
            raise ContinuityError("select the authorized source folder to recheck plan evidence")
        current = self._current_evidence_checker(steps, authorize_documents_search=True,
                                                 documents_folder=documents_folder)
        if not all(current(sid) for sid in sorted(source_ids)):
            # Preserve history: a wrong folder or absent current grant is not
            # proof that the saved source was changed. Explicit reopening uses
            # the existing transitive invalidation machinery.
            raise ContinuityError("plan source evidence is not current or unverifiable; recheck the folder or reopen the prerequisite")

    def commit_operator_task_state(
        self,
        conversation_id: str,
        *,
        expected_revision: int,
        outstanding_steps: Optional[Sequence[str]] = None,
        next_safe_action: Optional[str] = None,
        plan_context: Optional[Mapping[str, Any]] = None,
        validated_steps: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Authoritative operator edit of outstanding steps / next action.

        Requires expected_revision to match the current checkpoint revision (0 if none).
        Commits conversation fields then writes a new durable checkpoint with readback.
        Idempotent when the same operator state is already committed at that revision+1.
        """
        if not isinstance(expected_revision, int) or expected_revision < 0:
            raise ContinuityError("expected_revision must be a non-negative integer")
        rows = _plan_rows(validated_steps) if validated_steps is not None else None
        if rows:
            if type(expected_revision) is not int:
                raise ContinuityError("plan revision must be an integer")
            labels = [row[0] for row in rows]
            if outstanding_steps is not None and outstanding_steps != labels:
                raise ContinuityError("plan does not match outstanding steps")
            outstanding_steps = labels
            next_safe_action = labels[0]
        if outstanding_steps is None and next_safe_action is None:
            raise ContinuityError("nothing to save")

        # Manual edits remain revision-scoped. Plan application additionally
        # carries the original requirements as preconditions,
        # not as fields to write or as an authority grant.
        expected_goal = None
        expected_constraints = None
        expected_completion = ""
        if plan_context is not None:
            if (not isinstance(plan_context, Mapping)
                    or set(plan_context) - {"completion_condition"} != {"objective", "constraints"}
                    or not isinstance(plan_context["objective"], str)
                    or not plan_context["objective"].strip()
                    or not isinstance(plan_context["constraints"], list)):
                raise ContinuityError("plan_context requires an objective and constraints list")
            expected_goal = checked_objective(plan_context["objective"])
            expected_constraints = checked_constraints(plan_context["constraints"])
            # Older clients omit the condition. They can only match an empty one.
            expected_completion = plan_context.get("completion_condition", "")
            if not isinstance(expected_completion, str) or len(expected_completion) > 800:
                raise ContinuityError("Invalid plan completion condition")

        cleaned_steps: Optional[List[str]] = None
        if outstanding_steps is not None:
            if not isinstance(outstanding_steps, (list, tuple)):
                raise ContinuityError("outstanding_steps must be a list")
            cleaned_steps = []
            for item in list(outstanding_steps)[:20]:
                if not isinstance(item, str) or not item.strip():
                    raise ContinuityError("outstanding_steps entries must be non-empty strings")
                if len(item.strip()) > 400:
                    raise ContinuityError("outstanding_steps entry too long")
                cleaned_steps.append(item.strip())

        cleaned_next: Optional[str] = None
        if next_safe_action is not None:
            if not isinstance(next_safe_action, str):
                raise ContinuityError("next_safe_action must be a string")
            cleaned_next = next_safe_action.strip()
            if not cleaned_next:
                raise ContinuityError("next_safe_action must be non-empty")
            if len(cleaned_next) > 800:
                raise ContinuityError("next_safe_action too long")

        with self._lock:
            record = self._load_unlocked(conversation_id)
            current_rev = int(record.get("checkpoint_revision") or 0)
            existing = self._load_prior_checkpoint_unlocked(
                conversation_id, self._checkpoint_path(conversation_id))

            # Check the live record under the shared lock, even for a retry.
            # PATCH can change requirements without advancing the checkpoint.
            if expected_goal is not None and (
                record.get("objective") != expected_goal
                or record.get("constraints", []) != expected_constraints
                or record.get("completion_condition", "") != expected_completion
            ):
                raise StaleTaskEditError("Plan requirements changed. Reload the task and propose a new plan.")

            # Idempotent retry after a successful commit whose response was lost:
            # current is already expected_revision+1 with matching operator content.
            if current_rev == expected_revision + 1 and isinstance(existing, dict):
                if (
                    int(existing.get("revision") or 0) == expected_revision + 1
                    and existing.get("reason") == "operator_task_edit"
                    and existing.get("task_state_source") == "operator"
                ):
                    same_steps = (
                        cleaned_steps is None
                        or list(existing.get("outstanding_steps") or []) == cleaned_steps
                    )
                    same_next = (
                        cleaned_next is None
                        or (existing.get("next_safe_action") or "") == cleaned_next
                    )
                    same_context = expected_goal is None or (
                        existing.get("objective") == expected_goal
                        and existing.get("constraints") == expected_constraints
                        and existing.get("completion_condition", "") == expected_completion
                    )
                    if same_steps and same_next and same_context and (
                        _same_plan(existing, rows) if rows else not existing.get("plan_applied")
                    ):
                        return {
                            "conversation": record,
                            "checkpoint": existing,
                            "idempotent": True,
                            "saved": True,
                        }
                raise StaleTaskEditError(
                    f"stale task edit: expected revision {expected_revision}, current is {current_rev}"
                )
            if current_rev != expected_revision:
                raise StaleTaskEditError(
                    f"stale task edit: expected revision {expected_revision}, current is {current_rev}"
                )

            # Mutate in memory only until the checkpoint write succeeds.
            if cleaned_steps is not None:
                existing_steps = _normalize_task_steps(record.get("task_steps"))
                if rows:
                    record["task_steps"] = _install_plan(existing_steps, rows)
                else:
                    rebuilt = _rebuild_pending_steps(existing_steps, cleaned_steps)
                    kept = {t["step_id"] for t in rebuilt}
                    if cleaned_steps and any("planned_capability" in s and s["step_id"] not in kept
                                             for s in existing_steps):
                        raise ContinuityError("apply a revised plan or explicitly clear pending steps first")
                    record["task_steps"] = rebuilt
                _sync_lists_from_task_steps(record)
            if cleaned_next is not None:
                record["next_safe_action"] = cleaned_next
                record["advancement_needs_review"] = False
            now = _utc_now()
            prior_ops = (
                record.get("operator_task_state")
                if isinstance(record.get("operator_task_state"), dict)
                else {}
            )
            record["operator_task_state"] = {
                "locked": True,
                "outstanding_steps": True
                if cleaned_steps is not None
                else bool(prior_ops.get("outstanding_steps")),
                "next_safe_action": True
                if cleaned_next is not None
                else bool(prior_ops.get("next_safe_action")),
                "updated_utc": now,
                "source": "operator",
            }
            record["updated_utc"] = now

            return self._persist_operator_mutation_unlocked(
                record,
                previous=existing if isinstance(existing, dict) else None,
                reason="operator_task_edit",
                require_outstanding=cleaned_steps,
                extra_checkpoint_fields={"plan_applied": True} if rows else None,
            )

    def evaluate_bound_step(
        self,
        conversation_id: str,
        *,
        step_id: str,
        expected_outcome: Optional[str] = None,
        authorize_documents_search: bool = False,
        documents_folder: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read-only host evaluation of whether a step met its objective."""
        from project_guardian.capability_composition import (
            evaluate_step_outcome,
            list_composable_capabilities,
        )

        if not isinstance(step_id, str) or not re.fullmatch(r"step_[a-f0-9]{12}", step_id):
            raise ContinuityError("invalid step_id")
        record = self.get(conversation_id)
        steps = _normalize_task_steps(record.get("task_steps"))
        target = next((s for s in steps if s.get("step_id") == step_id), None)
        if target is None:
            raise ContinuityError("step not found")
        expected = expected_outcome
        if not expected:
            # Prefer description after "capability: " when present.
            desc = str(target.get("description") or "")
            if ": " in desc:
                expected = desc.split(": ", 1)[1]
            else:
                expected = desc
        evaluation = evaluate_step_outcome(
            target,
            expected_outcome=expected,
            available_capabilities=list_composable_capabilities(),
        )
        if "planned_capability" in target:
            from project_guardian.capability_composition import plan_prerequisites_ready
            by_id = {s["step_id"]: s for s in steps}
            historical_ready = plan_prerequisites_ready(target, by_id)
            historical_receipt = (evaluation.get("met") is True and
                plan_prerequisites_ready({"prerequisite_step_ids": [step_id]}, by_id))
            sources = self._plan_document_sources(steps, target)
            receipt_sources = self._plan_document_sources(steps, target, include_target=True)
            current = self._current_evidence_checker(steps,
                authorize_documents_search=authorize_documents_search, documents_folder=documents_folder)
            has_scope = (authorize_documents_search is True and isinstance(documents_folder, str)
                         and bool(documents_folder.strip()))
            ready = historical_ready and (not sources or (has_scope and all(current(sid) for sid in sorted(sources))))
            receipt_verified = historical_receipt and (not receipt_sources or (has_scope and current(step_id)))
            evidence_status = ("not_applicable" if not receipt_sources else "unknown" if not has_scope
                               else "verified" if receipt_verified else "unverified")
            evaluation.update(historical_receipt_verified=historical_receipt,
                              historical_prerequisites_ready=historical_ready,
                              receipt_verified=receipt_verified, current_evidence_status=evidence_status,
                              goal_completion_verified=False, prerequisites_ready=ready)
            if evaluation.get("met") is True or not ready:
                evaluation.update(
                    met=False,
                    category=("receipt_verified_review_required" if receipt_verified else
                              "plan_prerequisites_blocked" if not ready else "receipt_review_required"),
                    reason=("Receipt verification does not establish the requested outcome or goal; review requirements."
                            if receipt_verified else "Recheck current source evidence with a fresh authorized folder, or reopen the prerequisite."
                            if receipt_sources else "Verify plan prerequisites and receipt before evaluating this step."),
                    replanning_recommended=False)
        return {
            "conversation_id": conversation_id,
            "step_id": step_id,
            "objective": record.get("objective") or "",
            "evaluation": evaluation,
            "authorization_granted": False,
            "authorization_inherited": False,
        }

    def apply_validated_replan(
        self,
        conversation_id: str,
        *,
        expected_revision: int,
        validated_plan: Mapping[str, Any],
        evaluation: Mapping[str, Any],
        failed_step_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Apply a host-validated replan without granting execution authority.

        Preserves completed verified steps and archives failed pending attempts.
        """
        from project_guardian.capability_composition import (
            MAX_REPLAN_ATTEMPTS,
            collect_verified_links,
            sanitize_prompt_injection_claims,
        )

        if not isinstance(expected_revision, int) or expected_revision < 0:
            raise ContinuityError("expected_revision must be a non-negative integer")
        if not isinstance(validated_plan, Mapping) or not validated_plan.get("ok"):
            raise ContinuityError("validated_plan required")
        if validated_plan.get("authorization_granted") or validated_plan.get("executable"):
            raise ContinuityError("validated replan must not claim execution authority")
        if validated_plan.get("authorization_inherited"):
            raise ContinuityError("validated replan must not inherit authorization")
        if not isinstance(evaluation, Mapping) or evaluation.get("met") is True:
            raise ContinuityError("replan requires unmet step evaluation")

        rows = _plan_rows(validated_plan.get("steps"), include_notes=True)
        outstanding = [row[0] for row in rows]

        with self._lock:
            record = self._load_unlocked(conversation_id)
            current_rev = int(record.get("checkpoint_revision") or 0)
            existing = self._load_prior_checkpoint_unlocked(
                conversation_id, self._checkpoint_path(conversation_id))

            original_objective = checked_objective(record.get("objective") or "")
            plan_objective = checked_objective(str(validated_plan.get("objective") or ""))
            stored_constraints = checked_constraints(record.get("constraints"))
            if "constraints" in validated_plan and checked_constraints(validated_plan["constraints"]) != stored_constraints:
                raise ContinuityError("replan cannot change the operator constraints")
            if original_objective and plan_objective and plan_objective != original_objective:
                raise ContinuityError("replan cannot change the original objective")

            if current_rev == expected_revision + 1 and isinstance(existing, dict):
                if (
                    int(existing.get("revision") or 0) == expected_revision + 1
                    and existing.get("reason") == "adaptive_replan"
                ):
                    same_steps = list(existing.get("outstanding_steps") or []) == outstanding
                    history = (record.get("adaptive_replan") or {}).get("history") or []
                    if (same_steps and _same_plan(existing, rows) and history
                            and history[-1].get("failed_step_id") == failed_step_id
                            and str(validated_plan.get("objective") or "").strip()
                            == str(record.get("objective") or "").strip()):
                        return {
                            "conversation": record,
                            "checkpoint": existing,
                            "idempotent": True,
                            "saved": True,
                            "authorization_granted": False,
                        }
                raise StaleTaskEditError(
                    f"stale task edit: expected revision {expected_revision}, current is {current_rev}"
                )
            if current_rev != expected_revision:
                raise StaleTaskEditError(
                    f"stale task edit: expected revision {expected_revision}, current is {current_rev}"
                )

            if not original_objective and plan_objective:
                record["objective"] = plan_objective
                original_objective = plan_objective

            prior_adaptive = (
                record.get("adaptive_replan")
                if isinstance(record.get("adaptive_replan"), dict)
                else {}
            )
            attempt_count = int(prior_adaptive.get("attempt_count") or 0)
            if attempt_count >= MAX_REPLAN_ATTEMPTS:
                raise ContinuityError(
                    f"replan attempt limit reached ({MAX_REPLAN_ATTEMPTS}); "
                    "operator blocker required"
                )

            steps = _normalize_task_steps(record.get("task_steps"))
            failed_archive = list(prior_adaptive.get("failed_attempts") or [])
            failed_step = None
            if isinstance(failed_step_id, str):
                failed_step = next(
                    (s for s in steps if s.get("step_id") == failed_step_id), None
                )
            # Archive pending steps that will be replaced (preserve failure evidence).
            pending_to_drop = [
                s for s in steps if s.get("status") == "pending"
            ]
            for s in pending_to_drop:
                failed_archive.append(
                    {
                        "step_id": s.get("step_id"),
                        "description": s.get("description"),
                        "capability": s.get("capability"),
                        **({"planned_capability": s["planned_capability"],
                            "prerequisite_step_ids": s["prerequisite_step_ids"]}
                           if "planned_capability" in s else {}),
                        "execution_status": s.get("execution_status"),
                        "verification_status": s.get("verification_status"),
                        "last_failure_category": s.get("last_failure_category"),
                        "result_reference": s.get("result_reference"),
                        "archived_utc": _utc_now(),
                    }
                )
            failed_archive = failed_archive[-12:]

            verified_links = collect_verified_links(
                conversation_id,
                steps,
                checkpoint_revision=current_rev,
            )

            record["task_steps"] = _install_plan(steps, rows)
            _sync_lists_from_task_steps(record)
            next_action = outstanding[0]
            record["next_safe_action"] = next_action
            record["advancement_needs_review"] = True

            history = list(prior_adaptive.get("history") or [])
            history.append(
                {
                    "attempt": attempt_count + 1,
                    "revision_reason": sanitize_prompt_injection_claims(
                        str(validated_plan.get("revision_reason") or evaluation.get("reason") or "")
                    ),
                    "failure_category": evaluation.get("category"),
                    "failed_step_id": failed_step_id,
                    "failed_capability": (failed_step or {}).get("capability")
                    if isinstance(failed_step, dict)
                    else None,
                    "selected_next_capability": validated_plan.get("selected_next_capability"),
                    "outstanding_steps": outstanding,
                    "verified_progress_count": len(verified_links),
                    "created_utc": _utc_now(),
                }
            )
            record["adaptive_replan"] = {
                "attempt_count": attempt_count + 1,
                "max_attempts": MAX_REPLAN_ATTEMPTS,
                "original_objective": original_objective,
                "latest_failure_category": evaluation.get("category"),
                "latest_revision_reason": sanitize_prompt_injection_claims(
                    str(validated_plan.get("revision_reason") or "")
                ),
                "history": history[-MAX_REPLAN_ATTEMPTS:],
                "failed_attempts": failed_archive,
                "authorization_inherited": False,
                "authorization_granted": False,
                "updated_utc": _utc_now(),
            }
            now = _utc_now()
            prior_ops = (
                record.get("operator_task_state")
                if isinstance(record.get("operator_task_state"), dict)
                else {}
            )
            record["operator_task_state"] = {
                "locked": True,
                "outstanding_steps": True,
                "next_safe_action": True,
                "updated_utc": now,
                "source": "operator",
            }
            record["updated_utc"] = now

            result = self._persist_operator_mutation_unlocked(
                record,
                previous=existing if isinstance(existing, dict) else None,
                reason="adaptive_replan",
                require_outstanding=outstanding,
                extra_checkpoint_fields={
                    "adaptive_replan": record["adaptive_replan"],
                    "authorization_state": "none",
                    "authorization_inherited": False,
                },
            )
            result["authorization_granted"] = False
            result["authorization_inherited"] = False
            result["evaluation"] = dict(evaluation)
            result["validated_plan"] = {
                "objective": validated_plan.get("objective"),
                "steps": validated_plan.get("steps"),
                "revision_reason": validated_plan.get("revision_reason"),
                "executable": False,
                "authorization_inherited": False,
            }
            return result

    def complete_operator_step(
        self,
        conversation_id: str,
        *,
        step_id: str,
        expected_revision: int,
    ) -> Dict[str, Any]:
        """Mark one pending step completed by stable ID and safely advance next action."""
        if not isinstance(step_id, str) or not re.fullmatch(r"step_[a-f0-9]{12}", step_id):
            raise ContinuityError("invalid step_id")
        if not isinstance(expected_revision, int) or expected_revision < 0:
            raise ContinuityError("expected_revision must be a non-negative integer")

        with self._lock:
            record = self._load_unlocked(conversation_id)
            current_rev = int(record.get("checkpoint_revision") or 0)
            existing = self._load_prior_checkpoint_unlocked(
                conversation_id, self._checkpoint_path(conversation_id))

            # Idempotent retry: same step already completed at expected_revision+1.
            if current_rev == expected_revision + 1 and isinstance(existing, dict):
                if (
                    int(existing.get("revision") or 0) == expected_revision + 1
                    and existing.get("reason") == "operator_step_complete"
                ):
                    done = existing.get("last_completed_step") or {}
                    if isinstance(done, dict) and done.get("step_id") == step_id:
                        return {
                            "conversation": record,
                            "checkpoint": existing,
                            "idempotent": True,
                            "saved": True,
                            "advanced": bool(existing.get("advanced_next_action")),
                            "advancement_needs_review": bool(
                                existing.get("advancement_needs_review")
                            ),
                        }
                raise StaleTaskEditError(
                    f"stale task edit: expected revision {expected_revision}, current is {current_rev}"
                )
            if current_rev != expected_revision:
                raise StaleTaskEditError(
                    f"stale task edit: expected revision {expected_revision}, current is {current_rev}"
                )

            steps = _normalize_task_steps(record.get("task_steps"))
            # Bootstrap structured steps from legacy outstanding_steps when needed.
            if not steps and record.get("outstanding_steps"):
                legacy = [
                    str(s).strip()
                    for s in (record.get("outstanding_steps") or [])
                    if isinstance(s, str) and str(s).strip()
                ]
                steps = _rebuild_pending_steps([], legacy)
                record["task_steps"] = steps
                _sync_lists_from_task_steps(record)
                steps = _normalize_task_steps(record.get("task_steps"))

            target = next((s for s in steps if s["step_id"] == step_id), None)
            if target is None:
                raise ContinuityError("step not found")
            if target.get("status") == "completed":
                # Already complete at this revision — no duplicate history.
                raise ContinuityError("step already completed")

            now = _utc_now()
            next_rev = current_rev + 1
            _require_prerequisites(steps, target)
            self._require_current_plan_evidence(steps, target)
            target["status"] = "completed"
            target["completed_utc"] = now
            target["completion_source"] = "operator"
            target["completed_at_revision"] = next_rev
            for idx, step in enumerate(steps):
                if step["step_id"] == step_id:
                    steps[idx] = target
                    break
            record["task_steps"] = steps
            _sync_lists_from_task_steps(record)

            current_next = (record.get("next_safe_action") or "").strip()
            completed_desc = target["description"]
            pending = [s for s in steps if s.get("status") == "pending"]
            linked = (
                not current_next
                or current_next == completed_desc
                or current_next in (NO_OUTSTANDING_STEPS, BLOCKED_PREREQUISITES)
            )
            advanced = False
            needs_review = False
            if linked:
                ready = _first_ready_pending_step(steps)
                if ready is not None:
                    record["next_safe_action"] = ready["description"]
                    advanced = True
                elif not pending:
                    record["next_safe_action"] = NO_OUTSTANDING_STEPS
                    advanced = True
                else:
                    record["next_safe_action"] = BLOCKED_PREREQUISITES
                    needs_review = True
            else:
                # Preserve unrelated operator next action.
                needs_review = True
                advanced = False
            record["advancement_needs_review"] = needs_review

            prior_ops = (
                record.get("operator_task_state")
                if isinstance(record.get("operator_task_state"), dict)
                else {}
            )
            record["operator_task_state"] = {
                "locked": True,
                "outstanding_steps": True,
                "next_safe_action": True if advanced or prior_ops.get("next_safe_action") else True,
                "updated_utc": now,
                "source": "operator",
            }
            record["updated_utc"] = now

            result = self._persist_operator_mutation_unlocked(
                record,
                previous=existing if isinstance(existing, dict) else None,
                reason="operator_step_complete",
                require_outstanding=None,
                extra_checkpoint_fields={
                    "last_completed_step": {
                        "step_id": step_id,
                        "description": completed_desc,
                        "completion_source": "operator",
                        "completed_utc": now,
                    },
                    "advanced_next_action": advanced,
                    "advancement_needs_review": needs_review,
                },
            )
            result["advanced"] = advanced
            result["advancement_needs_review"] = needs_review
            result["completed_step"] = {
                "step_id": step_id,
                "description": completed_desc,
                "completion_source": "operator",
                "completed_utc": now,
            }
            return result

    def bind_operator_step(
        self,
        conversation_id: str,
        *,
        step_id: str,
        expected_revision: int,
        capability: str,
        arguments: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """Attach a supported capability binding to a pending step."""
        if capability not in SUPPORTED_STEP_CAPABILITIES:
            raise ContinuityError("unsupported step capability")
        if not isinstance(step_id, str) or not re.fullmatch(r"step_[a-f0-9]{12}", step_id):
            raise ContinuityError("invalid step_id")
        if not isinstance(expected_revision, int) or expected_revision < 0:
            raise ContinuityError("expected_revision must be a non-negative integer")
        cleaned_args = _normalize_step_capability_arguments(capability, arguments)
        if capability == "calculator.labor":
            expected_result_type = "usd_total"
            verification_rule = "deterministic_recompute"
        elif capability == "local.documents.search":
            expected_result_type = "document_evidence"
            verification_rule = "source_excerpt_reverify"
        elif capability in {"estimate.assemble", "compose.aggregate_usd"}:
            expected_result_type = "estimate_subtotal"
            verification_rule = "deterministic_decimal_sum"
        elif capability == "compose.extract_fields":
            expected_result_type = "structured_fields"
            verification_rule = "source_span_and_type_check"
        elif capability == "compose.extract_records":
            expected_result_type = "structured_records"
            verification_rule = "row_cell_span_and_type_check"
        else:
            expected_result_type = "estimate_draft"
            verification_rule = "draft_amount_postcheck"

        with self._lock:
            record, existing, current_rev = self._revision_gate_unlocked(
                conversation_id,
                expected_revision=expected_revision,
                idempotent_reason="operator_step_bind",
                idempotent_match=lambda ckpt: (
                    isinstance(ckpt.get("last_bound_step"), dict)
                    and ckpt["last_bound_step"].get("step_id") == step_id
                    and ckpt["last_bound_step"].get("capability") == capability
                    and ckpt["last_bound_step"].get("arguments") == cleaned_args
                ),
            )
            if record.get("_idempotent_hit"):
                return {
                    "conversation": {k: v for k, v in record.items() if k != "_idempotent_hit"},
                    "checkpoint": existing,
                    "idempotent": True,
                    "saved": True,
                }

            steps = _normalize_task_steps(record.get("task_steps"))
            target = next((s for s in steps if s["step_id"] == step_id), None)
            if target is None:
                raise ContinuityError("step not found")
            if target.get("status") != "pending":
                raise ContinuityError("only pending steps can be bound")
            if target.get("planned_capability", capability) != capability:
                raise ContinuityError("bind the planned capability or apply a revised plan")
            target["capability"] = capability
            target["arguments"] = cleaned_args
            target["expected_result_type"] = expected_result_type
            target["verification_rule"] = verification_rule
            target["execution_status"] = "none"
            target["verification_status"] = "none"
            target["last_failure_category"] = None
            for idx, step in enumerate(steps):
                if step["step_id"] == step_id:
                    steps[idx] = target
                    break
            record["task_steps"] = steps
            _sync_lists_from_task_steps(record)
            now = _utc_now()
            record["operator_task_state"] = {
                "locked": True,
                "outstanding_steps": True,
                "next_safe_action": bool(
                    (record.get("operator_task_state") or {}).get("next_safe_action")
                ),
                "updated_utc": now,
                "source": "operator",
            }
            record["updated_utc"] = now
            return self._persist_operator_mutation_unlocked(
                record,
                previous=existing if isinstance(existing, dict) else None,
                reason="operator_step_bind",
                require_outstanding=None,
                extra_checkpoint_fields={
                    "last_bound_step": {
                        "step_id": step_id,
                        "capability": capability,
                        "arguments": cleaned_args,
                    }
                },
            )

    def execute_verified_bound_step(
        self,
        conversation_id: str,
        *,
        step_id: str,
        expected_revision: int,
        authorize_calculator: bool = False,
        authorize_documents_search: bool = False,
        authorize_estimate_assemble: bool = False,
        authorize_estimate_draft: bool = False,
        authorize_compose_aggregate: bool = False,
        authorize_compose_synthesize: bool = False,
        authorize_compose_extract: bool = False,
        authorize_compose_extract_records: bool = False,
        authorize_record_completion: bool,
        execution_id: Optional[str] = None,
        documents_folder: Optional[str] = None,
        draft_model: Any = None,
        recover_calculator_feedback_only: bool = False,
    ) -> Dict[str, Any]:
        """Execute a bound step (calculator/docs/compose/estimate), verify, and complete."""
        from project_guardian.local_memory_chat import calculate_local
        from project_guardian.local_documents_search import (
            DocumentSearchError,
            folder_fingerprint,
            meets_evidence_criteria,
            search_local_documents,
            verify_document_matches, SHARED_EXCERPT_FORMAT, compact_document_excerpt,
            compact_document_tail_paths,
        )
        from project_guardian.capability_composition import (
            CAPABILITY_AGGREGATE,
            CAPABILITY_ASSEMBLE,
            CAPABILITY_DRAFT,
            CAPABILITY_EXTRACT,
            CAPABILITY_EXTRACT_RECORDS,
            CAPABILITY_SYNTHESIZE,
            DOMAIN_TEMPLATES,
            CompositionError,
            aggregate_usd_amounts,
            assemble_estimate_subtotal,
            build_draft_user_payload,
            build_synthesize_payload,
            draft_system_prompt,
            extract_amount_usd_from_required,
            host_grounded_summary_draft,
            parse_model_draft,
            recordable_outcome,
            resolve_upstream_amount,
            resolve_upstream_evidence,
            synthesize_system_prompt,
            verify_draft_amounts,
            verify_synthesize_output,
        )
        from project_guardian.structured_field_extraction import (
            ExtractionError,
            aggregate_record_line_items,
            extract_fields as run_extract_fields,
            extract_records as run_extract_records,
        )
        EstimateWorkflowError = CompositionError

        if not authorize_record_completion:
            raise ContinuityError("recording completion not authorized for this request")
        if not isinstance(step_id, str) or not re.fullmatch(r"step_[a-f0-9]{12}", step_id):
            raise ContinuityError("invalid step_id")
        if not isinstance(expected_revision, int) or expected_revision < 0:
            raise ContinuityError("expected_revision must be a non-negative integer")
        if type(recover_calculator_feedback_only) is not bool:
            raise ContinuityError("invalid calculator feedback recovery request")
        if recover_calculator_feedback_only:
            if type(expected_revision) is not int:
                raise ContinuityError("invalid calculator feedback recovery revision")
            if not authorize_calculator:
                raise ContinuityError("calculator execution not authorized for this request")
            if execution_id is None:
                raise ContinuityError("retained execution_id is required for feedback recovery")
        if execution_id is None:
            execution_id = "exec_" + uuid.uuid4().hex[:16]
        elif not isinstance(execution_id, str) or not re.fullmatch(
            r"exec_[a-f0-9]{16}", execution_id
        ):
            raise ContinuityError("invalid execution_id")

        with self._lock:
            try:
                record, existing, current_rev = self._revision_gate_unlocked(
                    conversation_id,
                    expected_revision=expected_revision,
                    idempotent_reason="operator_verified_execution",
                    idempotent_match=lambda ckpt: (
                        isinstance(ckpt.get("last_execution_receipt"), dict)
                        and ckpt["last_execution_receipt"].get("execution_id") == execution_id
                    ),
                )
            except (TypeError, ValueError, OverflowError) as exc:
                if not recover_calculator_feedback_only:
                    raise
                raise ContinuityError("invalid retained calculator revision") from exc
            if record.get("_idempotent_hit"):
                clean = {k: v for k, v in record.items() if k != "_idempotent_hit"}
                receipt = existing.get("last_execution_receipt") if existing else None
                retained_steps = _normalize_task_steps(clean.get("task_steps"))
                planned_target = next((s for s in retained_steps if s["step_id"] == step_id), None)
                receipt_target = next((s for s in retained_steps
                    if isinstance(receipt, dict) and s["step_id"] == receipt.get("step_id")), None)
                if any(s and "planned_capability" in s for s in (planned_target, receipt_target)):
                    if not planned_target or not isinstance(receipt, dict) or receipt.get("step_id") != step_id:
                        raise ContinuityError("receipt does not belong to this planned step")
                    grants = {
                        "calculator.labor": authorize_calculator,
                        "local.documents.search": authorize_documents_search,
                        CAPABILITY_ASSEMBLE: authorize_estimate_assemble,
                        CAPABILITY_DRAFT: authorize_estimate_draft,
                        CAPABILITY_AGGREGATE: authorize_compose_aggregate,
                        CAPABILITY_SYNTHESIZE: authorize_compose_synthesize,
                        CAPABILITY_EXTRACT: authorize_compose_extract,
                        CAPABILITY_EXTRACT_RECORDS: authorize_compose_extract_records,
                    }
                    if grants.get(planned_target.get("capability")) is not True:
                        raise ContinuityError("planned receipt replay not authorized for this request")
                    _require_prerequisites(retained_steps, planned_target)
                    # Feedback-only recovery reconciles a historical calculator
                    # receipt, not current plan execution or source verification.
                    if not recover_calculator_feedback_only:
                        self._require_current_plan_evidence(
                            retained_steps, planned_target, include_target=True,
                            authorize_documents_search=authorize_documents_search,
                            documents_folder=documents_folder)
                synthesis_replay = (isinstance(receipt, dict)
                    and receipt.get("capability") == CAPABILITY_SYNTHESIZE) or any(
                    s.get("capability") == CAPABILITY_SYNTHESIZE
                    and s.get("step_id") in (step_id, (receipt or {}).get("step_id"))
                    for s in retained_steps
                )
                # Preserve the original immediately committed same-ID retry.
                # Also recognize a calculator step if receipt capability was damaged.
                calculator_retry = (isinstance(receipt, dict)
                    and receipt.get("capability") == "calculator.labor") or any(
                    s.get("capability") == "calculator.labor"
                    and s.get("step_id") in (step_id, (receipt or {}).get("step_id"))
                    for s in retained_steps
                )
                feedback = {}
                if recover_calculator_feedback_only and not calculator_retry:
                    raise ContinuityError("retained calculator receipt required for feedback recovery")
                if calculator_retry:
                    if authorize_calculator is not True or authorize_record_completion is not True:
                        raise ContinuityError("calculator execution not authorized for this request")
                    feedback["outcome_feedback_status"] = self._reconcile_calculator_feedback_unlocked(
                        conversation_id, clean, existing, step_id, execution_id, expected_revision + 1,
                        recovery_only=recover_calculator_feedback_only,
                    )
                elif synthesis_replay:
                    if authorize_compose_synthesize is not True or authorize_record_completion is not True:
                        raise ContinuityError("compose.synthesize not authorized for this request")
                    self._validate_synthesis_replay(
                        conversation_id, clean, existing, step_id, execution_id, expected_revision + 1)
                    if type(expected_revision) is not int:
                        raise ContinuityError("invalid synthesis feedback revision")
                    feedback["outcome_feedback_status"] = self._reconcile_synthesis_feedback_unlocked(
                        conversation_id, clean, existing, step_id, execution_id, expected_revision + 1,
                        authorize_documents_search=authorize_documents_search,
                        documents_folder=documents_folder)
                return {
                    "conversation": clean,
                    "checkpoint": existing,
                    "idempotent": True,
                    "saved": True,
                    "executed": not (recover_calculator_feedback_only or synthesis_replay
                                     or (planned_target and "planned_capability" in planned_target)),
                    "verified": True,
                    "receipt": receipt,
                    "advanced": not synthesis_replay and not (planned_target and "planned_capability" in planned_target)
                        and bool((existing or {}).get("advanced_next_action")),
                    "advancement_needs_review": bool(
                        (existing or {}).get("advancement_needs_review")
                    ),
                    **feedback,
                }

            if recover_calculator_feedback_only:
                if authorize_calculator is not True or authorize_record_completion is not True:
                    raise ContinuityError("calculator execution not authorized for this request")
                if not isinstance(existing, Mapping):
                    raise ContinuityError("retained calculator checkpoint required")
                receipt, step, _ = self._validated_calculator_receipt(
                    conversation_id, record, existing, step_id, execution_id, current_rev)
                if step["completed_at_revision"] >= current_rev:
                    raise ContinuityError("historical calculator receipt required")
                status = self._reconcile_calculator_feedback_unlocked(
                    conversation_id, record, existing, step_id, execution_id, current_rev,
                    recovery_only=True)
                return {"conversation": record, "checkpoint": existing, "saved": True,
                        "idempotent": True, "executed": False, "verified": True,
                        "receipt": receipt, "advanced": False,
                        "advancement_needs_review": bool(record.get("advancement_needs_review")),
                        "outcome_feedback_status": status}
            steps = _normalize_task_steps(record.get("task_steps"))
            target = next((s for s in steps if s["step_id"] == step_id), None)
            if target is None:
                raise ContinuityError("step not found")
            if target.get("status") != "pending":
                raise ContinuityError("step is not pending")
            _require_prerequisites(steps, target)
            capability = target.get("capability")
            if capability not in SUPPORTED_STEP_CAPABILITIES:
                raise ContinuityError("step has no supported capability binding")
            # Committed receipt replay and historical feedback-only recovery
            # returned above. Fresh work must not overwrite unresolved evidence
            # of a previous execution, even when its journal cannot be decoded.
            pending_path = _admit_json_destination(
                self._conv_dir(conversation_id) / f"{execution_id}.pending.json"
            )
            for artifact in (pending_path, pending_path.with_suffix(".json.tmp")):
                try:
                    artifact.lstat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise ContinuityError("Unsafe or unavailable conversation storage path") from exc
                # A partially recorded synthesis failure still has its original
                # diagnostic; the journal remains a refusal fence, not authority.
                if (capability == CAPABILITY_SYNTHESIZE
                        and authorize_compose_synthesize is True
                        and authorize_record_completion is True
                        and any(h.get("execution_id") == execution_id and h.get("verified") is False
                                for s in steps for h in s.get("execution_history", []))):
                    raise ContinuityError(
                        "execution_id already failed; unresolved pending execution state; execution refused"
                    )
                raise ContinuityError("unresolved pending execution state; execution refused")

            if "planned_capability" in target:
                grants = {
                    "calculator.labor": authorize_calculator,
                    "local.documents.search": authorize_documents_search,
                    CAPABILITY_ASSEMBLE: authorize_estimate_assemble,
                    CAPABILITY_DRAFT: authorize_estimate_draft,
                    CAPABILITY_AGGREGATE: authorize_compose_aggregate,
                    CAPABILITY_SYNTHESIZE: authorize_compose_synthesize,
                    CAPABILITY_EXTRACT: authorize_compose_extract,
                    CAPABILITY_EXTRACT_RECORDS: authorize_compose_extract_records,
                }
                if grants.get(capability) is not True:
                    raise ContinuityError("planned execution not authorized for this request")
                self._require_current_plan_evidence(
                    steps, target, authorize_documents_search=authorize_documents_search,
                    documents_folder=documents_folder)

            if capability == "calculator.labor":
                if authorize_calculator is not True or authorize_record_completion is not True:
                    raise ContinuityError(
                        "calculator execution not authorized for this request"
                    )
                if any(
                    s.get("execution_receipt_id") == execution_id
                    or any(h.get("execution_id") == execution_id for h in s.get("execution_history", []))
                    for s in steps
                ):
                    raise ContinuityError("calculator execution_id already used; a new execution requires a new ID")
                try:
                    args = _normalize_labor_arguments(target.get("arguments") or {})
                except ContinuityError as exc:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "invalid_arguments"
                    raise ContinuityError(str(exc)) from exc

                expression = (
                    f"{args['hourly_rate_usd']} * {args['painters']} * "
                    f"{args['days']} * {args['hours_per_day']}"
                )
                try:
                    total = calculate_local(expression)
                except ValueError as exc:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "tool_exception"
                    for idx, step in enumerate(steps):
                        if step["step_id"] == step_id:
                            steps[idx] = target
                            break
                    record["task_steps"] = steps
                    raise ContinuityError(f"calculator failed: {exc}") from exc

                expected = (
                    Decimal(args["hourly_rate_usd"])
                    * Decimal(args["painters"])
                    * Decimal(args["days"])
                    * Decimal(args["hours_per_day"])
                )
                expected_s = format(expected.normalize(), "f")
                if total != expected_s:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "incorrect_result"
                    raise ContinuityError(
                        "calculator result failed independent verification"
                    )

                now = _utc_now()
                next_rev = current_rev + 1
                receipt = {
                    "execution_id": execution_id,
                    "step_id": step_id,
                    "capability": "calculator.labor",
                    "verified": True,
                    "result": total,
                    "currency": "USD",
                    "expression": expression,
                    "checkpoint_revision": next_rev,
                    "created_utc": now,
                    "verification_rule": "deterministic_recompute",
                    "outcome": recordable_outcome(
                        capability="calculator.labor",
                        task_class="general_composition",
                        success=True,
                    ),
                }
                result_reference = {
                    "execution_id": execution_id,
                    "result": total,
                    "amount_usd": total,
                    "result_type": "labor_amount_usd",
                    "currency": "USD",
                    "stale": False,
                }
                history_entry = {
                    "execution_id": execution_id,
                    "result": total,
                    "verified": True,
                    "created_utc": now,
                    "checkpoint_revision": next_rev,
                }
                # Preserve original host receipt and only the comparison context
                # needed by the existing outcome ingest, inside bounded history.
                proof = {
                    "receipt": receipt,
                    "step_description": target["description"],
                    "context": {"completion_condition": str(record.get("completion_condition") or "")},
                }
                proof["sha256"] = hashlib.sha256(_canonical({
                    "conversation_id": conversation_id, **proof,
                }).encode("utf-8")).hexdigest()
                history_entry["calculator_recovery"] = proof
                persist_failure_prefix = "calculation succeeded but completion was not durably recorded"
            elif capability == "local.documents.search":
                if not authorize_documents_search:
                    raise ContinuityError(
                        "document search not authorized for this request"
                    )
                if not isinstance(documents_folder, str) or not documents_folder.strip():
                    raise ContinuityError(
                        "documents_folder is required for this request (not inherited)"
                    )
                try:
                    args = _normalize_documents_search_arguments(
                        target.get("arguments") or {}
                    )
                except ContinuityError as exc:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "invalid_arguments"
                    raise ContinuityError(str(exc)) from exc

                try:
                    fp = folder_fingerprint(documents_folder)
                except DocumentSearchError as exc:
                    raise ContinuityError(str(exc)) from exc
                expected_fp = args.get("folder_fingerprint")
                if expected_fp and expected_fp != fp:
                    raise ContinuityError(
                        "documents_folder fingerprint does not match bound identity"
                    )
                expected_label = args.get("folder_label")
                if expected_label and Path(documents_folder).name != expected_label:
                    raise ContinuityError(
                        "documents_folder label does not match bound folder_label"
                    )

                try:
                    search = search_local_documents(
                        documents_folder,
                        args["query"],
                        authorize_search=True,
                    )
                except DocumentSearchError as exc:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "tool_exception"
                    for idx, step in enumerate(steps):
                        if step["step_id"] == step_id:
                            steps[idx] = target
                            break
                    record["task_steps"] = steps
                    self._persist_step_failure_unlocked(
                        record, step=target, execution_id=execution_id
                    )
                    raise ContinuityError(f"document search failed: {exc}") from exc

                matches = search.get("matches") or []
                try:
                    verified = verify_document_matches(
                        documents_folder,
                        matches,
                        authorize_search=True,
                        query=args["query"],
                        require_full_rows=True,
                    )
                    if (verified.get("exact_verified") is not True
                            or verified.get("verified_count") != len(matches)
                            or matches and (type(search.get("match_count")) is not int
                                            or search["match_count"] != len(matches))):
                        raise DocumentSearchError("exact document query evidence verification required")
                except DocumentSearchError as exc:
                    target["execution_status"] = "succeeded"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "incorrect_result"
                    for idx, step in enumerate(steps):
                        if step["step_id"] == step_id:
                            steps[idx] = target
                            break
                    record["task_steps"] = steps
                    self._persist_step_failure_unlocked(
                        record, step=target, execution_id=execution_id
                    )
                    raise ContinuityError(f"document evidence verification failed: {exc}") from exc

                ok, reason = meets_evidence_criteria(
                    matches,
                    min_matches=int(args["min_matches"]),
                    required_substring=args.get("required_substring"),
                    expected_relative_path=args.get("expected_relative_path"),
                )
                if not ok:
                    # Tool ran; evidence-finding task remains incomplete.
                    target["execution_status"] = "succeeded"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "evidence_criteria_unmet"
                    for idx, step in enumerate(steps):
                        if step["step_id"] == step_id:
                            steps[idx] = target
                            break
                    record["task_steps"] = steps
                    self._persist_step_failure_unlocked(
                        record, step=target, execution_id=execution_id
                    )
                    raise ContinuityError(
                        f"document search completed but evidence criteria unmet: {reason}"
                    )

                now = _utc_now()
                next_rev = current_rev + 1
                safe_hits = [
                    {
                        "relative_path": m.get("relative_path"),
                        "filename": m.get("filename"),
                        "line": m.get("line"),
                        "excerpt_sha256": m.get("excerpt_sha256"),
                        "source_sha256": m.get("source_sha256"),
                    }
                    for m in verified.get("matches") or []
                ][:8]
                # Keep the existing six-excerpt extraction window, plus all
                # remaining bounded matches as verification-only evidence.
                # Preserve the exact captured text: trimming changes its digest.
                bounded_excerpts = []
                for m in matches[:6]:
                    hit = {
                        "relative_path": m["relative_path"],
                        "line": m["line"],
                        "excerpt": m["excerpt"],
                        "excerpt_sha256": m["excerpt_sha256"],
                        "source_sha256": m["source_sha256"],
                    }
                    if len(matches) <= 6:
                        hit.update(filename=m["filename"], folder_label=verified["folder_label"],
                                   folder_fingerprint=verified["folder_fingerprint"])
                    bounded_excerpts.append(compact_document_excerpt(hit) if len(matches) > 6 else hit)
                verification_tail = None
                if len(matches) > 6:
                    paths = list(dict.fromkeys(m["relative_path"] for m in matches[6:]))
                    matches_sha256 = _document_tail_digest(matches[6:])
                    verification_tail = [compact_document_tail_paths(paths), matches_sha256, _compact_document_digest(
                        [verified["folder_fingerprint"], verified["folder_label"],
                         bounded_excerpts, paths, matches_sha256])]
                receipt = {
                    "execution_id": execution_id,
                    "step_id": step_id,
                    "capability": "local.documents.search",
                    "verified": True,
                    "match_count": int(search.get("match_count") or 0),
                    "folder_label": verified.get("folder_label"),
                    "folder_fingerprint": verified.get("folder_fingerprint"),
                    "query": args["query"],
                    "hits": safe_hits,
                    "checkpoint_revision": next_rev,
                    "created_utc": now,
                    "verification_rule": "source_excerpt_reverify",
                    "operations": ["read"],
                    "forbidden_operations": [],
                }
                # Summarize without storing full document bodies.
                result_summary = (
                    f"{receipt['match_count']} verified match(es) in "
                    f"{receipt['folder_label']}"
                )
                if safe_hits:
                    result_summary += f"; top={safe_hits[0].get('relative_path')}"
                amount_usd = extract_amount_usd_from_required(args.get("required_substring"))
                result_reference = {
                    "execution_id": execution_id,
                    "result": result_summary,
                    "match_count": receipt["match_count"],
                    "folder_label": receipt["folder_label"],
                    "folder_fingerprint": receipt["folder_fingerprint"],
                    "top_relative_path": (
                        safe_hits[0].get("relative_path") if safe_hits else None
                    ),
                    "amount_usd": amount_usd,
                    "result_type": "material_amount_usd" if amount_usd else "document_evidence",
                    "currency": "USD" if amount_usd else None,
                    "excerpts": bounded_excerpts,
                    **({"excerpt_format": SHARED_EXCERPT_FORMAT} if verification_tail else {}),
                    "stale": False,
                }
                history_entry = {
                    "execution_id": execution_id,
                    "result": result_summary,
                    "match_count": receipt["match_count"],
                    "amount_usd": amount_usd,
                    "verified": True,
                    "created_utc": now,
                    "checkpoint_revision": next_rev,
                    # Store the supplemental proof once, in the execution row.
                    # Reopening copies the result reference, never this tail.
                    **({"verification_tail": verification_tail} if verification_tail else {}),
                }
                persist_failure_prefix = (
                    "document search verified but completion was not durably recorded"
                )
                args = dict(args)  # durable bind args only; no absolute folder
            elif capability == CAPABILITY_ASSEMBLE:
                if not authorize_estimate_assemble:
                    raise ContinuityError(
                        "estimate assembly not authorized for this request"
                    )
                try:
                    args = _normalize_estimate_assemble_arguments(
                        target.get("arguments") or {}
                    )
                except ContinuityError as exc:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "invalid_arguments"
                    raise ContinuityError(str(exc)) from exc
                try:
                    material_usd, material_link = resolve_upstream_amount(
                        steps,
                        args["material_step_id"],
                        expected_capability="local.documents.search",
                    )
                    labor_usd, labor_link = resolve_upstream_amount(
                        steps,
                        args["labor_step_id"],
                        expected_capability="calculator.labor",
                    )
                    assembled = assemble_estimate_subtotal(
                        material_usd=material_usd,
                        labor_usd=labor_usd,
                        material_link=material_link,
                        labor_link=labor_link,
                    )
                except EstimateWorkflowError as exc:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "incorrect_result"
                    for idx, step in enumerate(steps):
                        if step["step_id"] == step_id:
                            steps[idx] = target
                            break
                    record["task_steps"] = steps
                    raise ContinuityError(f"estimate assembly failed: {exc}") from exc

                # Independent verification of the decimal sum.
                from decimal import Decimal as _Decimal

                expected_sum = (
                    _Decimal(material_usd) + _Decimal(labor_usd)
                ).quantize(_Decimal("0.01"))
                if assembled["subtotal_usd"] != format(expected_sum, "f"):
                    raise ContinuityError(
                        "estimate subtotal failed independent verification"
                    )

                now = _utc_now()
                next_rev = current_rev + 1
                receipt = {
                    "execution_id": execution_id,
                    "step_id": step_id,
                    "capability": CAPABILITY_ASSEMBLE,
                    "verified": True,
                    "components": assembled["components"],
                    "subtotal_usd": assembled["subtotal_usd"],
                    "label": assembled["label"],
                    "missing_cost_categories": assembled["missing_cost_categories"],
                    "inputs": assembled["inputs"],
                    "checkpoint_revision": next_rev,
                    "created_utc": now,
                    "verification_rule": "deterministic_decimal_sum",
                }
                result_reference = {
                    "execution_id": execution_id,
                    "result": assembled["subtotal_usd"],
                    "amount_usd": assembled["subtotal_usd"],
                    "result_type": "estimate_subtotal_usd",
                    "currency": "USD",
                    "components": assembled["components"],
                    "missing_cost_categories": assembled["missing_cost_categories"],
                    "inputs": assembled["inputs"],
                    "stale": False,
                }
                history_entry = {
                    "execution_id": execution_id,
                    "result": assembled["subtotal_usd"],
                    "verified": True,
                    "created_utc": now,
                    "checkpoint_revision": next_rev,
                }
                persist_failure_prefix = (
                    "estimate assembly verified but completion was not durably recorded"
                )
                record["estimate_bundle"] = {
                    "schema": "elysia.estimate-bundle.v1",
                    "subtotal_usd": assembled["subtotal_usd"],
                    "components": assembled["components"],
                    "missing_cost_categories": assembled["missing_cost_categories"],
                    "inputs": assembled["inputs"],
                    "execution_id": execution_id,
                    "updated_utc": now,
                    "approved": False,
                }
            elif capability == CAPABILITY_DRAFT:
                if not authorize_estimate_draft:
                    raise ContinuityError(
                        "estimate draft generation not authorized for this request"
                    )
                if draft_model is None:
                    raise ContinuityError(
                        "local draft model is required for estimate.draft"
                    )
                try:
                    args = _normalize_estimate_draft_arguments(
                        target.get("arguments") or {}
                    )
                except ContinuityError as exc:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "invalid_arguments"
                    raise ContinuityError(str(exc)) from exc

                assemble_step = next(
                    (s for s in steps if s.get("step_id") == args["assemble_step_id"]),
                    None,
                )
                if assemble_step is None:
                    raise ContinuityError("assemble_step_id not found")
                if assemble_step.get("status") != "completed":
                    raise ContinuityError("assemble step is not completed")
                if assemble_step.get("verification_status") != "verified":
                    raise ContinuityError("assemble step is not verified")
                if assemble_step.get("capability") != CAPABILITY_ASSEMBLE:
                    raise ContinuityError("assemble_step_id is not estimate.assemble")
                assemble_ref = (
                    assemble_step.get("result_reference")
                    if isinstance(assemble_step.get("result_reference"), dict)
                    else {}
                )
                if assemble_ref.get("stale"):
                    raise ContinuityError(
                        "assemble result is stale; reassemble before drafting"
                    )
                components = assemble_ref.get("components") or {}
                material_usd = components.get("materials") or assemble_ref.get(
                    "inputs", {}
                ).get("material", {}).get("amount_usd")
                labor_usd = components.get("labor") or assemble_ref.get(
                    "inputs", {}
                ).get("labor", {}).get("amount_usd")
                subtotal_usd = assemble_ref.get("amount_usd") or assemble_ref.get(
                    "result"
                )
                if not (material_usd and labor_usd and subtotal_usd):
                    raise ContinuityError(
                        "assemble result lacks verified component amounts"
                    )
                assembled_view = {
                    "components": {
                        "materials": str(material_usd),
                        "labor": str(labor_usd),
                        "materials_plus_labor_subtotal": str(subtotal_usd),
                    },
                    "subtotal_usd": str(subtotal_usd),
                    "label": "materials + labor subtotal (not a final customer bid)",
                    "missing_cost_categories": assemble_ref.get(
                        "missing_cost_categories"
                    )
                    or [],
                    "inputs": assemble_ref.get("inputs") or {},
                }
                payload = build_draft_user_payload(
                    objective=str(record.get("objective") or ""),
                    assembled=assembled_view,
                    scope_notes=str(args.get("scope_notes") or ""),
                )
                try:
                    from project_guardian.local_memory_chat import canonical

                    messages = [
                        {"role": "system", "content": draft_system_prompt()},
                        {"role": "user", "content": canonical(payload)},
                    ]
                    draft_check = None
                    try:
                        raw_out = draft_model.generate(messages, json_mode=True)
                        draft_text = parse_model_draft(raw_out)
                        draft_check = verify_draft_amounts(
                            draft_text,
                            materials_usd=str(material_usd),
                            labor_usd=str(labor_usd),
                            subtotal_usd=str(subtotal_usd),
                        )
                    except Exception:
                        try:
                            retry_messages = messages + [
                                {
                                    "role": "user",
                                    "content": (
                                        "Rejected: keep the banner and include these exact amounts "
                                        f"with no other totals over 100: materials={material_usd}, "
                                        f"labor={labor_usd}, subtotal={subtotal_usd}. "
                                        'Return JSON {"draft":"..."} only.'
                                    ),
                                },
                            ]
                            raw_out = draft_model.generate(retry_messages, json_mode=True)
                            draft_text = parse_model_draft(raw_out)
                            draft_check = verify_draft_amounts(
                                draft_text,
                                materials_usd=str(material_usd),
                                labor_usd=str(labor_usd),
                                subtotal_usd=str(subtotal_usd),
                            )
                        except Exception:
                            draft_check = None
                    if draft_check is None:
                        draft_text = host_grounded_summary_draft(
                            banner="DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY",
                            evidence=[
                                {
                                    "top_relative_path": "materials",
                                    "amount_usd": str(material_usd),
                                },
                                {
                                    "top_relative_path": "labor",
                                    "amount_usd": str(labor_usd),
                                },
                            ],
                            aggregated={
                                "components": {
                                    "materials": str(material_usd),
                                    "labor": str(labor_usd),
                                },
                                "subtotal_usd": str(subtotal_usd),
                                "missing_cost_categories": assembled_view.get(
                                    "missing_cost_categories"
                                )
                                or [],
                            },
                        )
                        draft_check = verify_draft_amounts(
                            draft_text,
                            materials_usd=str(material_usd),
                            labor_usd=str(labor_usd),
                            subtotal_usd=str(subtotal_usd),
                        )
                except EstimateWorkflowError as exc:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "incorrect_result"
                    for idx, step in enumerate(steps):
                        if step["step_id"] == step_id:
                            steps[idx] = target
                            break
                    record["task_steps"] = steps
                    raise ContinuityError(f"estimate draft rejected: {exc}") from exc
                except Exception as exc:
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "tool_exception"
                    for idx, step in enumerate(steps):
                        if step["step_id"] == step_id:
                            steps[idx] = target
                            break
                    record["task_steps"] = steps
                    raise ContinuityError(f"estimate draft generation failed: {exc}") from exc

                now = _utc_now()
                next_rev = current_rev + 1
                receipt = {
                    "execution_id": execution_id,
                    "step_id": step_id,
                    "capability": CAPABILITY_DRAFT,
                    "verified": True,
                    "draft_sha256": draft_check["draft_sha256"],
                    "char_count": draft_check["char_count"],
                    "verified_amounts": draft_check["verified_amounts_present"],
                    "assemble_execution_id": assemble_ref.get("execution_id"),
                    "subtotal_usd": str(subtotal_usd),
                    "checkpoint_revision": next_rev,
                    "created_utc": now,
                    "verification_rule": "draft_amount_postcheck",
                    # Draft body stored on conversation; receipt keeps hash only.
                }
                result_reference = {
                    "execution_id": execution_id,
                    "result": "draft_verified",
                    "result_type": "estimate_draft",
                    "draft_sha256": draft_check["draft_sha256"],
                    "subtotal_usd": str(subtotal_usd),
                    "assemble_step_id": args["assemble_step_id"],
                    "stale": False,
                }
                history_entry = {
                    "execution_id": execution_id,
                    "result": "draft_verified",
                    "draft_sha256": draft_check["draft_sha256"],
                    "verified": True,
                    "created_utc": now,
                    "checkpoint_revision": next_rev,
                }
                persist_failure_prefix = (
                    "estimate draft verified but completion was not durably recorded"
                )
                record["estimate_draft"] = {
                    "schema": "elysia.estimate-draft.v1",
                    "text": draft_text,
                    "draft_sha256": draft_check["draft_sha256"],
                    "execution_id": execution_id,
                    "assemble_step_id": args["assemble_step_id"],
                    "subtotal_usd": str(subtotal_usd),
                    "banner": "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY",
                    "approved": False,
                    "updated_utc": now,
                }
            elif capability == CAPABILITY_EXTRACT:
                if not authorize_compose_extract:
                    raise ContinuityError(
                        "compose.extract_fields not authorized for this request"
                    )
                try:
                    args = _normalize_compose_extract_arguments(
                        target.get("arguments") or {}
                    )
                except ContinuityError as exc:
                    raise ContinuityError(str(exc)) from exc
                excerpts: List[Dict[str, Any]] = []
                try:
                    for sid in args["evidence_step_ids"]:
                        ev = resolve_upstream_evidence(steps, sid)
                        if ev.get("capability") != "local.documents.search":
                            raise ContinuityError(
                                "extract evidence_step_ids must be local.documents.search"
                            )
                        raw_ex = ev.get("excerpts") or []
                        if isinstance(raw_ex, list):
                            raw_ex = [item for item in raw_ex[:6] if isinstance(item, dict)
                                      and isinstance(item.get("excerpt"), str) and item["excerpt"].strip()]
                        if not isinstance(raw_ex, list) or not raw_ex:
                            raise ContinuityError(
                                "upstream document step has no durable verified excerpts"
                            )
                        for item in raw_ex:
                            if isinstance(item, dict):
                                excerpts.append(item)
                except CompositionError as exc:
                    raise ContinuityError(str(exc)) from exc
                try:
                    extracted = run_extract_fields(
                        schema=args["schema"],
                        excerpts=excerpts,
                        model=draft_model,
                        require_verified_required=bool(
                            args.get("require_verified_required", True)
                        ),
                    )
                except ExtractionError as exc:
                    raise ContinuityError(f"compose.extract_fields failed: {exc}") from exc
                # Model claims of verification are ignored; only host statuses count.
                if not extracted.get("ok"):
                    partial_fields = {}
                    for fid, entry in (extracted.get("fields") or {}).items():
                        if isinstance(entry, dict):
                            partial_fields[fid] = {
                                "field_id": fid,
                                "status": entry.get("status"),
                                "normalized_value": entry.get("normalized_value"),
                                "candidates": (entry.get("candidates") or [])[:4],
                            }
                    target["execution_status"] = "succeeded"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "incorrect_result"
                    target["result_reference"] = {
                        "result": "extract incomplete",
                        "result_type": "structured_fields",
                        "fields": partial_fields,
                        "required_unverified": extracted.get("required_unverified"),
                    }
                    for idx, step in enumerate(steps):
                        if step["step_id"] == step_id:
                            steps[idx] = target
                            break
                    record["task_steps"] = steps
                    self._persist_step_failure_unlocked(
                        record, step=target, execution_id=execution_id
                    )
                    raise ContinuityError(
                        "compose.extract_fields incomplete: required fields unverified: "
                        + ", ".join(extracted.get("required_unverified") or [])
                    )
                # Persist compact field map (no full excerpt bodies in receipt).
                compact_fields = {}
                for fid, entry in (extracted.get("fields") or {}).items():
                    if not isinstance(entry, dict):
                        continue
                    compact_fields[fid] = {
                        "field_id": fid,
                        "status": entry.get("status"),
                        "normalized_value": entry.get("normalized_value"),
                        "original_source_value": entry.get("original_source_value"),
                        "source_span": entry.get("source_span"),
                        "source_document": entry.get("source_document"),
                        "excerpt_sha256": entry.get("excerpt_sha256"),
                        "source_sha256": entry.get("source_sha256"),
                        "folder_fingerprint": entry.get("folder_fingerprint"),
                        "validation": entry.get("validation"),
                        "extraction_method": entry.get("extraction_method"),
                        "uncertainty": entry.get("uncertainty"),
                        "candidates": (entry.get("candidates") or [])[:4],
                    }
                now = _utc_now()
                next_rev = current_rev + 1
                receipt = {
                    "execution_id": execution_id,
                    "step_id": step_id,
                    "capability": CAPABILITY_EXTRACT,
                    "verified": True,
                    "verified_field_count": extracted.get("verified_field_count"),
                    "field_ids": list(compact_fields.keys()),
                    "model_attempted": extracted.get("model_attempted"),
                    "checkpoint_revision": next_rev,
                    "created_utc": now,
                    "verification_rule": "source_span_and_type_check",
                    "outcome": recordable_outcome(
                        capability=CAPABILITY_EXTRACT,
                        task_class="structured_extraction",
                        success=True,
                    ),
                }
                result_reference = {
                    "execution_id": execution_id,
                    "result": f"{extracted.get('verified_field_count')} verified fields",
                    "result_type": "structured_fields",
                    "fields": compact_fields,
                    "amount_usd": extracted.get("amount_usd"),
                    "currency": "USD" if extracted.get("amount_usd") else None,
                    "folder_fingerprint": next(
                        (
                            e.get("folder_fingerprint")
                            for e in excerpts
                            if isinstance(e, dict) and e.get("folder_fingerprint")
                        ),
                        None,
                    ),
                    "stale": False,
                }
                history_entry = {
                    "execution_id": execution_id,
                    "result": result_reference["result"],
                    "verified": True,
                    "created_utc": now,
                    "checkpoint_revision": next_rev,
                }
                persist_failure_prefix = (
                    "compose.extract_fields verified but completion was not durably recorded"
                )
                record["extracted_fields"] = {
                    "schema": "elysia.extracted-fields.v1",
                    "fields": compact_fields,
                    "execution_id": execution_id,
                    "updated_utc": now,
                    "capability": CAPABILITY_EXTRACT,
                }
            elif capability == CAPABILITY_EXTRACT_RECORDS:
                if not authorize_compose_extract_records:
                    raise ContinuityError(
                        "compose.extract_records not authorized for this request"
                    )
                try:
                    args = _normalize_compose_extract_records_arguments(
                        target.get("arguments") or {}
                    )
                except ContinuityError as exc:
                    raise ContinuityError(str(exc)) from exc
                excerpts = []
                try:
                    for sid in args["evidence_step_ids"]:
                        ev = resolve_upstream_evidence(steps, sid)
                        if ev.get("capability") != "local.documents.search":
                            raise ContinuityError(
                                "extract_records evidence must be local.documents.search"
                            )
                        raw_ex = ev.get("excerpts") or []
                        if isinstance(raw_ex, list):
                            raw_ex = [item for item in raw_ex[:6] if isinstance(item, dict)
                                      and isinstance(item.get("excerpt"), str) and item["excerpt"].strip()]
                        if not isinstance(raw_ex, list) or not raw_ex:
                            raise ContinuityError(
                                "upstream document step has no durable verified excerpts"
                            )
                        for item in raw_ex:
                            if isinstance(item, dict):
                                excerpts.append(item)
                except CompositionError as exc:
                    raise ContinuityError(str(exc)) from exc
                try:
                    extracted = run_extract_records(
                        schema=args["schema"],
                        excerpts=excerpts,
                        model=draft_model,
                        require_verified_required=bool(
                            args.get("require_verified_required", True)
                        ),
                        structures=args.get("structures"),
                    )
                except ExtractionError as exc:
                    raise ContinuityError(
                        f"compose.extract_records failed: {exc}"
                    ) from exc
                if not extracted.get("ok"):
                    target["execution_status"] = "succeeded"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = "incorrect_result"
                    target["result_reference"] = {
                        "result": "extract_records incomplete",
                        "result_type": "structured_records",
                        "records": (extracted.get("records") or [])[:8],
                    }
                    for idx, step in enumerate(steps):
                        if step["step_id"] == step_id:
                            steps[idx] = target
                            break
                    record["task_steps"] = steps
                    self._persist_step_failure_unlocked(
                        record, step=target, execution_id=execution_id
                    )
                    detail = "compose.extract_records incomplete: no verified records"
                    hint = extracted.get("column_suggestion")
                    if hint:
                        detail += (
                            f". Local AI suggests checking column {hint['column']} "
                            f"for {hint['field']}. Verify the heading before adding it "
                            "to the field labels and retrying."
                        )
                    elif extracted.get("model_attempted"):
                        detail += ". Local AI provided no usable heading suggestion."
                    raise RecordExtractionIncomplete(
                        detail, execution_id=execution_id,
                        model_attempted=extracted.get("model_attempted") is True,
                    )
                # Compact records for durable storage (no full excerpt bodies).
                compact_records = []
                for rec in extracted.get("records") or []:
                    if not isinstance(rec, dict):
                        continue
                    compact_fields = {}
                    for fid, entry in (rec.get("fields") or {}).items():
                        if not isinstance(entry, dict):
                            continue
                        compact_fields[fid] = {
                            "field_id": fid,
                            "status": entry.get("status"),
                            "normalized_value": entry.get("normalized_value"),
                            "original_source_value": entry.get("original_source_value"),
                            "source_span": entry.get("source_span"),
                            "source_document": entry.get("source_document"),
                            "excerpt_sha256": entry.get("excerpt_sha256"),
                            "validation": entry.get("validation"),
                            "extraction_method": entry.get("extraction_method"),
                            "uncertainty": entry.get("uncertainty"),
                        }
                    compact_records.append(
                        {
                            "record_id": rec.get("record_id"),
                            "schema_id": rec.get("schema_id"),
                            "source_document": rec.get("source_document"),
                            "folder_fingerprint": rec.get("folder_fingerprint"),
                            "excerpt_sha256": rec.get("excerpt_sha256"),
                            "source_sha256": rec.get("source_sha256"),
                            "location": rec.get("location"),
                            "row_source_span": rec.get("row_source_span"),
                            "status": rec.get("status"),
                            "structure": rec.get("structure"),
                            "fields": compact_fields,
                        }
                    )
                now = _utc_now()
                next_rev = current_rev + 1
                receipt = {
                    "execution_id": execution_id,
                    "step_id": step_id,
                    "capability": CAPABILITY_EXTRACT_RECORDS,
                    "verified": True,
                    "verified_record_count": extracted.get("verified_record_count"),
                    "record_count": extracted.get("record_count"),
                    "schema_id": extracted.get("schema_id"),
                    "model_attempted": extracted.get("model_attempted"),
                    "checkpoint_revision": next_rev,
                    "created_utc": now,
                    "verification_rule": "row_cell_span_and_type_check",
                    "outcome": recordable_outcome(
                        capability=CAPABILITY_EXTRACT_RECORDS,
                        task_class="structured_record_extraction",
                        success=True,
                    ),
                }
                result_reference = {
                    "execution_id": execution_id,
                    "result": (
                        f"{extracted.get('verified_record_count')} verified records"
                    ),
                    "result_type": "structured_records",
                    "records": compact_records,
                    "schema_id": extracted.get("schema_id"),
                    "folder_fingerprint": next(
                        (
                            e.get("folder_fingerprint")
                            for e in excerpts
                            if isinstance(e, dict) and e.get("folder_fingerprint")
                        ),
                        None,
                    ),
                    "stale": False,
                }
                history_entry = {
                    "execution_id": execution_id,
                    "result": result_reference["result"],
                    "verified": True,
                    "created_utc": now,
                    "checkpoint_revision": next_rev,
                }
                persist_failure_prefix = (
                    "compose.extract_records verified but completion was not durably recorded"
                )
                record["extracted_records"] = {
                    "schema": "elysia.extracted-records.v1",
                    "schema_id": extracted.get("schema_id"),
                    "records": compact_records,
                    "execution_id": execution_id,
                    "updated_utc": now,
                    "capability": CAPABILITY_EXTRACT_RECORDS,
                }
            elif capability == CAPABILITY_AGGREGATE:
                if not authorize_compose_aggregate:
                    raise ContinuityError(
                        "compose.aggregate_usd not authorized for this request"
                    )
                try:
                    args = _normalize_compose_aggregate_arguments(
                        target.get("arguments") or {}
                    )
                except ContinuityError as exc:
                    raise ContinuityError(str(exc)) from exc
                tmpl = DOMAIN_TEMPLATES.get(args.get("domain_template") or "", {})
                labels = args.get("component_labels") or [
                    f"item_{i + 1}"
                    for i in range(len(args.get("source_step_ids") or []))
                ]
                try:
                    if args.get("line_items"):
                        li = args["line_items"]
                        rec_step = next(
                            (
                                s
                                for s in steps
                                if s.get("step_id") == li["record_step_id"]
                            ),
                            None,
                        )
                        if rec_step is None:
                            raise CompositionError("record_step_id not found")
                        if rec_step.get("status") != "completed":
                            raise CompositionError("record step not completed")
                        if rec_step.get("verification_status") != "verified":
                            raise CompositionError("record step not verified")
                        if rec_step.get("capability") != CAPABILITY_EXTRACT_RECORDS:
                            raise CompositionError(
                                "line_items require compose.extract_records upstream"
                            )
                        ref = (
                            rec_step.get("result_reference")
                            if isinstance(rec_step.get("result_reference"), dict)
                            else {}
                        )
                        if ref.get("stale"):
                            raise CompositionError("record extraction is stale")
                        try:
                            assembled = aggregate_record_line_items(
                                ref.get("records") or [],
                                quantity_field=li["quantity_field"],
                                unit_price_field=li["unit_price_field"],
                            )
                        except ExtractionError as exc:
                            raise CompositionError(str(exc)) from exc
                        components = [
                            {
                                "label": item.get("record_id"),
                                "amount_usd": item.get("extension_usd"),
                                "record_id": item.get("record_id"),
                                "source_reference": item.get("source_document"),
                            }
                            for item in assembled.get("line_items") or []
                        ]
                        assembled = {
                            **assembled,
                            "components": {
                                c["label"]: c["amount_usd"] for c in components
                            },
                            "missing_cost_categories": args.get("missing_categories")
                            or list(tmpl.get("missing_categories") or []),
                            "inputs": {
                                "line_items": assembled.get("line_items"),
                                "record_step_id": li["record_step_id"],
                            },
                        }
                    else:
                        components = []
                        if args.get("components"):
                            for idx, spec in enumerate(args["components"]):
                                amount, link = resolve_upstream_amount(
                                    steps,
                                    spec["step_id"],
                                    field_id=spec.get("field_id"),
                                )
                                label = (
                                    spec.get("label")
                                    or spec.get("field_id")
                                    or f"item_{idx + 1}"
                                )
                                components.append(
                                    {**link, "amount_usd": amount, "label": label}
                                )
                        else:
                            field_ids = args.get("component_field_ids") or [None] * len(
                                args["source_step_ids"]
                            )
                            for sid, label, field_id in zip(
                                args["source_step_ids"], labels, field_ids
                            ):
                                amount, link = resolve_upstream_amount(
                                    steps, sid, field_id=field_id
                                )
                                components.append(
                                    {**link, "amount_usd": amount, "label": label}
                                )
                        assembled = aggregate_usd_amounts(
                            components=components,
                            bundle_label=str(
                                args.get("bundle_label")
                                or tmpl.get("bundle_label")
                                or "verified amount subtotal"
                            ),
                            missing_categories=args.get("missing_categories")
                            or list(tmpl.get("missing_categories") or []),
                            capability=CAPABILITY_AGGREGATE,
                        )
                except (CompositionError, ExtractionError) as exc:
                    raise ContinuityError(f"compose.aggregate_usd failed: {exc}") from exc
                from decimal import Decimal as _Decimal

                expected_sum = sum(
                    (_Decimal(str(c["amount_usd"])) for c in components),
                    _Decimal("0.00"),
                ).quantize(_Decimal("0.01"))
                if assembled["subtotal_usd"] != format(expected_sum, "f"):
                    raise ContinuityError(
                        "aggregate subtotal failed independent verification"
                    )
                now = _utc_now()
                next_rev = current_rev + 1
                receipt = {
                    "execution_id": execution_id,
                    "step_id": step_id,
                    "capability": CAPABILITY_AGGREGATE,
                    "verified": True,
                    "components": assembled["components"],
                    "subtotal_usd": assembled["subtotal_usd"],
                    "label": assembled["label"],
                    "missing_cost_categories": assembled.get("missing_cost_categories")
                    or [],
                    "inputs": assembled.get("inputs") or {},
                    "checkpoint_revision": next_rev,
                    "created_utc": now,
                    "verification_rule": assembled.get("verification_rule")
                    or "deterministic_decimal_sum",
                    "outcome": recordable_outcome(
                        capability=CAPABILITY_AGGREGATE,
                        task_class=str(
                            args.get("domain_template")
                            or (
                                "line_items"
                                if args.get("line_items")
                                else "compose"
                            )
                        ),
                        success=True,
                    ),
                }
                result_reference = {
                    "execution_id": execution_id,
                    "result": assembled["subtotal_usd"],
                    "amount_usd": assembled["subtotal_usd"],
                    "result_type": "aggregate_subtotal_usd",
                    "currency": "USD",
                    "components": assembled["components"],
                    "missing_cost_categories": assembled["missing_cost_categories"],
                    "inputs": assembled["inputs"],
                    "stale": False,
                }
                history_entry = {
                    "execution_id": execution_id,
                    "result": assembled["subtotal_usd"],
                    "verified": True,
                    "created_utc": now,
                    "checkpoint_revision": next_rev,
                }
                persist_failure_prefix = (
                    "compose.aggregate_usd verified but completion was not durably recorded"
                )
                record["estimate_bundle"] = {
                    "schema": "elysia.compose-bundle.v1",
                    "subtotal_usd": assembled["subtotal_usd"],
                    "components": assembled["components"],
                    "missing_cost_categories": assembled["missing_cost_categories"],
                    "inputs": assembled["inputs"],
                    "execution_id": execution_id,
                    "updated_utc": now,
                    "approved": False,
                    "capability": CAPABILITY_AGGREGATE,
                }
            elif capability == CAPABILITY_SYNTHESIZE:
                if authorize_compose_synthesize is not True or authorize_record_completion is not True:
                    raise ContinuityError(
                        "compose.synthesize not authorized for this request"
                    )
                previous_failures = [
                    h for s in steps for h in (s.get("execution_history") or [])
                    if isinstance(h, dict) and h.get("verified") is False
                ]
                adaptive = record.get("adaptive_replan")
                if adaptive is not None:
                    if not isinstance(adaptive, dict) or not isinstance(adaptive.get("failed_attempts", []), list):
                        raise ContinuityError("malformed adaptive failure history; review required before retry")
                    for row in adaptive.get("failed_attempts", []):
                        if not isinstance(row, dict):
                            raise ContinuityError("malformed adaptive failure history; review required before retry")
                        reference = row.get("result_reference")
                        if reference is not None and not isinstance(reference, dict):
                            raise ContinuityError("malformed adaptive failure history; review required before retry")
                        if reference is not None:
                            previous_failures.append(reference)
                if any(row.get("execution_id") == execution_id for row in previous_failures):
                    raise ContinuityError(
                        "execution_id already failed; review the failure and use a new execution_id to retry"
                    )
                if any(s.get("execution_receipt_id") == execution_id
                       or any(h.get("execution_id") == execution_id for h in s.get("execution_history", []))
                       for s in steps):
                    raise ContinuityError("execution_id already used; use a new execution_id")
                # The existing outcome store outlives the 12-row step history.
                # Check the globally retained ID before any draft model call.
                # Never use its mutating load/recovery path or infer newness
                # from unavailable/ambiguous identity evidence.
                try:
                    if self.outcome_store is None:
                        raise ContinuityError("outcome identity evidence unavailable")
                    retained = self.outcome_store.read_receipt_entries(
                        execution_id, require_identity_integrity=True)
                except Exception as exc:
                    raise ContinuityError(
                        "synthesis execution_id cannot be checked: outcome identity evidence unavailable"
                    ) from exc
                if retained:
                    raise ContinuityError(
                        "execution_id already used in retained outcome evidence; use a new execution_id"
                    )
                if draft_model is None:
                    raise ContinuityError(
                        "local draft model is required for compose.synthesize"
                    )
                try:
                    args = _normalize_compose_synthesize_arguments(
                        target.get("arguments") or {}
                    )
                except ContinuityError as exc:
                    raise ContinuityError(str(exc)) from exc
                tmpl = DOMAIN_TEMPLATES.get(args.get("domain_template") or "", {})
                banner = str(
                    args.get("banner") or tmpl.get("banner") or "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY"
                )
                mode = str(args.get("mode") or tmpl.get("draft_mode") or "summary")
                try:
                    evidence = [
                        resolve_upstream_evidence(steps, sid)
                        for sid in args["evidence_step_ids"]
                    ]
                except CompositionError as exc:
                    raise ContinuityError(str(exc)) from exc
                aggregated = None
                required_amounts: List[str] = []
                if args.get("aggregate_step_id"):
                    agg_step = next(
                        (
                            s
                            for s in steps
                            if s.get("step_id") == args["aggregate_step_id"]
                        ),
                        None,
                    )
                    if agg_step is None:
                        raise ContinuityError("aggregate_step_id not found")
                    if agg_step.get("status") != "completed":
                        raise ContinuityError("aggregate step is not completed")
                    if agg_step.get("verification_status") != "verified":
                        raise ContinuityError("aggregate step is not verified")
                    if agg_step.get("capability") not in {
                        CAPABILITY_AGGREGATE,
                        CAPABILITY_ASSEMBLE,
                    }:
                        raise ContinuityError(
                            "aggregate_step_id must be compose.aggregate_usd or estimate.assemble"
                        )
                    agg_ref = (
                        agg_step.get("result_reference")
                        if isinstance(agg_step.get("result_reference"), dict)
                        else {}
                    )
                    if agg_ref.get("stale"):
                        raise ContinuityError("aggregate result is stale")
                    aggregated = {
                        "components": agg_ref.get("components"),
                        "subtotal_usd": agg_ref.get("amount_usd") or agg_ref.get("result"),
                        "label": "verified aggregate",
                        "missing_cost_categories": agg_ref.get("missing_cost_categories")
                        or [],
                        "inputs": agg_ref.get("inputs") or {},
                    }
                    if aggregated.get("subtotal_usd"):
                        required_amounts.append(str(aggregated["subtotal_usd"]))
                    for val in (aggregated.get("components") or {}).values():
                        required_amounts.append(str(val))
                for ev in evidence:
                    if ev.get("amount_usd"):
                        required_amounts.append(str(ev["amount_usd"]))
                payload = build_synthesize_payload(
                    objective=str(record.get("objective") or ""),
                    evidence=evidence,
                    aggregated=aggregated,
                    mode=mode,
                    banner=banner,
                    scope_notes=str(args.get("scope_notes") or ""),
                )
                # The existing same-ID journal fence must become durable before
                # the first model call, not after a verified result. It stores
                # only request identity, never a grant or draft/prompt contents.
                admission_marker = {
                    "schema": "elysia.execution-pending.v1",
                    "phase": "ADMITTED",
                    "conversation_id": conversation_id,
                    "execution_id": execution_id,
                    "step_id": step_id,
                    "expected_revision": current_rev,
                    "capability": CAPABILITY_SYNTHESIZE,
                    "binding_sha256": hashlib.sha256(_canonical(args).encode("utf-8")).hexdigest(),
                    "authorization_state": "request_only_not_persisted",
                }
                try:
                    _atomic_write_json(pending_path, admission_marker)
                    self._require_synthesis_journal_unlocked(pending_path, admission_marker)
                except Exception as exc:
                    raise ContinuityError(
                        "could not durably admit synthesis before model invocation"
                    ) from exc
                # Host-authored provenance survives restart without retaining rejected
                # drafts or exception messages in task/learning records.
                generation = {
                    "source": "local_model",
                    "model_attempts": 0,
                    "model_failures": [],
                }
                try:
                    from project_guardian.local_memory_chat import canonical

                    messages = [
                        {
                            "role": "system",
                            "content": synthesize_system_prompt(
                                mode=mode,
                                banner=banner,
                                required_amounts=required_amounts,
                            ),
                        },
                        {"role": "user", "content": canonical(payload)},
                    ]
                    phrases = args.get("required_phrases") or []
                    draft_text = None
                    draft_check = None
                    attempt_messages = messages
                    for attempt in range(2):
                        raw_out = None
                        model_returned = False
                        generation["model_attempts"] += 1
                        try:
                            raw_out = draft_model.generate(attempt_messages, json_mode=True)
                            model_returned = True
                            draft_text = parse_model_draft(raw_out)
                            draft_check = verify_synthesize_output(
                                draft_text,
                                banner=banner,
                                required_amounts=required_amounts,
                                required_phrases=phrases,
                            )
                            break
                        except Exception:
                            generation["model_failures"].append(
                                "output_rejected" if model_returned else "generation_failed"
                            )
                            draft_text = None
                            draft_check = None
                            if attempt == 0:
                                attempt_messages = messages + (
                                    [{"role": "assistant", "content": raw_out}]
                                    if isinstance(raw_out, str) else []
                                ) + [{
                                    "role": "user",
                                    "content": (
                                        "Retry once. Keep the exact banner, required source "
                                        f"phrases {phrases}, and these verified amounts with "
                                        f"no other totals over 100: {required_amounts}. "
                                        'Return JSON {"draft":"..."} only.'
                                    ),
                                }]
                    if draft_check is None:
                        # Host-grounded fallback: verified evidence only, no invented totals.
                        generation["source"] = "host_fallback"
                        draft_text = host_grounded_summary_draft(
                            banner=banner,
                            evidence=evidence,
                            aggregated=aggregated,
                            required_phrases=phrases,
                            required_amounts=required_amounts,
                        )
                        draft_check = verify_synthesize_output(
                            draft_text,
                            banner=banner,
                            required_amounts=required_amounts,
                            required_phrases=phrases,
                        )
                except Exception as exc:
                    failure_category = (
                        "incorrect_result" if isinstance(exc, CompositionError) else "tool_exception"
                    )
                    target["execution_status"] = "failed"
                    target["verification_status"] = "failed"
                    target["last_failure_category"] = failure_category
                    target["result_reference"] = {
                        "execution_id": execution_id,
                        "result": "synthesize_failed",
                        "result_type": "composed_synthesis",
                        "generation": generation,
                        "stale": False,
                    }
                    target["execution_history"] = (list(target.get("execution_history") or []) + [{
                        "execution_id": execution_id,
                        "verified": False,
                        "failure_category": failure_category,
                        "generation": generation,
                        "created_utc": _utc_now(),
                        "checkpoint_revision": current_rev,
                    }])[-12:]
                    record["task_steps"] = steps
                    record["advancement_needs_review"] = True
                    try:
                        self._persist_step_failure_unlocked(
                            record, step=target, execution_id=execution_id,
                            generation=generation,
                        )
                    except SynthesisAttemptError:
                        raise
                    except Exception as persistence_error:
                        raise SynthesisAttemptError(
                            "compose.synthesize failed; failure state could not be durably recorded",
                            execution_id=execution_id, attempts=generation["model_attempts"],
                            recorded=False, checkpoint_saved=False, index_saved=False,
                        ) from persistence_error
                    # Incomplete persistence raises above and leaves ADMITTED
                    # intact. Retire only after the recorded failure is verified.
                    try:
                        self._verify_synthesis_persistence_unlocked(
                            record, step_id, execution_id, success=False)
                    except Exception as persistence_error:
                        raise SynthesisAttemptError(
                            "compose.synthesize failed; failure state could not be durably recorded",
                            execution_id=execution_id, attempts=generation["model_attempts"],
                            recorded=False, checkpoint_saved=False, index_saved=False,
                        ) from persistence_error
                    self._retire_synthesis_journal_unlocked(
                        pending_path, admission_marker, generation, success=False)
                    raise SynthesisAttemptError(
                        ("compose.synthesize rejected: the draft failed verification"
                         if isinstance(exc, CompositionError)
                         else "compose.synthesize generation failed; inspect the recorded failure category"),
                        execution_id=execution_id, attempts=generation["model_attempts"],
                        recorded=True, checkpoint_saved=True, index_saved=True,
                    ) from exc
                now = _utc_now()
                next_rev = current_rev + 1
                receipt = {
                    "execution_id": execution_id,
                    "step_id": step_id,
                    "capability": CAPABILITY_SYNTHESIZE,
                    "verified": True,
                    "draft_sha256": draft_check["draft_sha256"],
                    "char_count": draft_check["char_count"],
                    "mode": mode,
                    "checkpoint_revision": next_rev,
                    "created_utc": now,
                    "verification_rule": "synthesize_postcheck",
                    "generation": generation,
                    "outcome": recordable_outcome(
                        capability=CAPABILITY_SYNTHESIZE,
                        task_class=str(args.get("domain_template") or mode or "compose"),
                        success=True,
                        recovery=(
                            "host_grounded_summary" if generation["source"] == "host_fallback" else None
                        ),
                    ),
                }
                result_reference = {
                    "execution_id": execution_id,
                    "result": "synthesize_verified",
                    "result_type": "composed_synthesis",
                    "draft_sha256": draft_check["draft_sha256"],
                    "mode": mode,
                    "generation": generation,
                    "stale": False,
                }
                history_entry = {
                    "execution_id": execution_id,
                    "result": "synthesize_verified",
                    "draft_sha256": draft_check["draft_sha256"],
                    "verified": True,
                    "generation": generation,
                    "created_utc": now,
                    "checkpoint_revision": next_rev,
                }
                persist_failure_prefix = (
                    "compose.synthesize verified but completion was not durably recorded"
                )
                record["estimate_draft"] = {
                    "schema": "elysia.compose-synthesis.v1",
                    "text": draft_text,
                    "draft_sha256": draft_check["draft_sha256"],
                    "execution_id": execution_id,
                    "mode": mode,
                    "banner": banner,
                    "approved": False,
                    "updated_utc": now,
                    "capability": CAPABILITY_SYNTHESIZE,
                    "generation": generation,
                }
            else:
                raise ContinuityError("unsupported bound capability")

            history = list(target.get("execution_history") or [])
            history.append(history_entry)
            target["execution_history"] = history[-12:]
            target["execution_status"] = "succeeded"
            target["verification_status"] = "verified"
            target["execution_receipt_id"] = execution_id
            target["result_reference"] = result_reference
            target["last_failure_category"] = None
            target["status"] = "completed"
            target["completed_utc"] = now
            target["completion_source"] = "operator_verified_execution"
            target["completed_at_revision"] = next_rev
            target["arguments"] = args

            for idx, step in enumerate(steps):
                if step["step_id"] == step_id:
                    steps[idx] = target
                    break
            record["task_steps"] = steps
            _sync_lists_from_task_steps(record)

            current_next = (record.get("next_safe_action") or "").strip()
            completed_desc = target["description"]
            pending = [s for s in steps if s.get("status") == "pending"]
            linked = (
                not current_next
                or current_next == completed_desc
                or current_next in (NO_OUTSTANDING_STEPS, BLOCKED_PREREQUISITES)
            )
            advanced = False
            needs_review = False
            if linked:
                ready = _first_ready_pending_step(steps)
                if ready is not None:
                    record["next_safe_action"] = ready["description"]
                    advanced = True
                elif not pending:
                    record["next_safe_action"] = NO_OUTSTANDING_STEPS
                    advanced = True
                else:
                    record["next_safe_action"] = BLOCKED_PREREQUISITES
                    needs_review = True
            else:
                needs_review = True
            record["advancement_needs_review"] = needs_review
            record["operator_task_state"] = {
                "locked": True,
                "outstanding_steps": True,
                "next_safe_action": True,
                "updated_utc": now,
                "source": "operator",
            }
            record["updated_utc"] = now

            pending_path = self._conv_dir(conversation_id) / f"{execution_id}.pending.json"
            pending_payload = {
                "schema": "elysia.execution-pending.v1",
                "receipt": receipt,
                "step_id": step_id,
                "expected_revision": expected_revision,
            }
            try:
                if capability == CAPABILITY_SYNTHESIZE:
                    self._require_synthesis_journal_unlocked(pending_path, admission_marker)
                    pending_payload = {
                        **admission_marker, "phase": "VERIFIED_RECEIPT", "receipt": receipt,
                    }
                    # Bind the original credit and existing outcome history
                    # before record persistence or any best-effort feedback write.
                    # Legacy/injected writers retain ordinary behavior; missing
                    # proof cannot authorize a later recovery insertion.
                    if self._outcome_root is not None and self.outcome_store is not None:
                        pending_payload["feedback_proof"] = self.outcome_store.capture_synthesis_feedback_proof(
                            receipt=receipt, step=target, conversation=record,
                            conversation_id=conversation_id)
                _atomic_write_json(pending_path, pending_payload)
                if capability == CAPABILITY_SYNTHESIZE:
                    self._require_synthesis_journal_unlocked(pending_path, pending_payload)
            except Exception as exc:
                if capability == CAPABILITY_SYNTHESIZE:
                    # Use the existing synthesis-attempt response contract:
                    # model work happened, but no completion was saved.
                    raise SynthesisAttemptError(
                        "could not preserve recoverable execution state before checkpoint",
                        execution_id=execution_id, attempts=generation["model_attempts"],
                        recorded=False, checkpoint_saved=False, index_saved=False,
                    ) from exc
                raise ContinuityError(
                    "could not preserve recoverable execution state before checkpoint"
                )

            try:
                result = self._persist_operator_mutation_unlocked(
                    record,
                    previous=existing if isinstance(existing, dict) else None,
                    reason="operator_verified_execution",
                    require_outstanding=None,
                    execution_already_performed=True,
                    extra_checkpoint_fields={
                        "last_completed_step": {
                            "step_id": step_id,
                            "description": completed_desc,
                            "completion_source": "operator_verified_execution",
                            "completed_utc": now,
                        },
                        "last_execution_receipt": receipt,
                        "advanced_next_action": advanced,
                        "advancement_needs_review": needs_review,
                    },
                )
            except ContinuityError as exc:
                raise ContinuityError(
                    f"{persist_failure_prefix}: {exc}; "
                    f"recoverable execution_id={execution_id}"
                ) from exc

            if capability == CAPABILITY_SYNTHESIZE:
                try:
                    self._verify_synthesis_persistence_unlocked(
                        record, step_id, execution_id, success=True)
                except Exception as exc:
                    raise ContinuityError(
                        f"{persist_failure_prefix}; recoverable execution_id={execution_id}"
                    ) from exc
            else:
                try:
                    if pending_path.is_file():
                        pending_path.unlink()
                except OSError:
                    pass

            if capability == "calculator.labor":
                result["outcome_feedback_status"] = self._reconcile_calculator_feedback_unlocked(
                    conversation_id, record, result["checkpoint"], step_id, execution_id, next_rev,
                )
            else:
                # Ensure every success receipt carries host outcome metadata for feedback.
                if not isinstance(receipt.get("outcome"), dict):
                    receipt["outcome"] = recordable_outcome(
                        capability=str(capability or ""),
                        task_class="general_composition",
                        success=True,
                    )
                self._record_outcome_feedback(
                    receipt=receipt,
                    step=target,
                    conversation_id=conversation_id,
                    conversation=record,
                    evaluation={
                        "met": True,
                        "category": "verified_success",
                        "reason": "host-verified execution with durable receipt",
                    },
                )

            if capability == CAPABILITY_SYNTHESIZE:
                # Initial ingest stays the ordinary single host write. Inspect
                # its result read-only; a failed write is not retried here.
                result["outcome_feedback_status"] = self._reconcile_synthesis_feedback_unlocked(
                    conversation_id, record, result["checkpoint"], step_id, execution_id, next_rev,
                    authorize_documents_search=authorize_documents_search, documents_folder=documents_folder,
                    allow_insert=False)
                # Preserve the ordinary initial writer's existing retirement
                # policy (including injected feedback implementations).
                self._retire_synthesis_journal_unlocked(
                    pending_path, pending_payload, generation, success=True)

            result.update(
                {
                    "executed": True,
                    "verified": True,
                    "receipt": receipt,
                    "advanced": advanced,
                    "advancement_needs_review": needs_review,
                    "completed_step": {
                        "step_id": step_id,
                        "description": completed_desc,
                        "completion_source": "operator_verified_execution",
                        "completed_utc": now,
                    },
                }
            )
            return result

    def reopen_operator_step(
        self,
        conversation_id: str,
        *,
        step_id: str,
        expected_revision: int,
    ) -> Dict[str, Any]:
        """Operator reopens a completed step without destroying prior execution evidence."""
        if not isinstance(step_id, str) or not re.fullmatch(r"step_[a-f0-9]{12}", step_id):
            raise ContinuityError("invalid step_id")
        if not isinstance(expected_revision, int) or expected_revision < 0:
            raise ContinuityError("expected_revision must be a non-negative integer")

        with self._lock:
            record, existing, current_rev = self._revision_gate_unlocked(
                conversation_id,
                expected_revision=expected_revision,
                idempotent_reason="operator_step_reopen",
                idempotent_match=lambda ckpt: (
                    isinstance(ckpt.get("last_reopened_step"), dict)
                    and ckpt["last_reopened_step"].get("step_id") == step_id
                ),
            )
            if record.get("_idempotent_hit"):
                return {
                    "conversation": {k: v for k, v in record.items() if k != "_idempotent_hit"},
                    "checkpoint": existing,
                    "idempotent": True,
                    "saved": True,
                }

            steps = _normalize_task_steps(record.get("task_steps"))
            target = next((s for s in steps if s["step_id"] == step_id), None)
            if target is None:
                raise ContinuityError("step not found")
            if target.get("status") != "completed":
                raise ContinuityError("only completed steps can be reopened")

            prior_completion = {
                "step_id": step_id,
                "description": target["description"],
                "completed_utc": target.get("completed_utc"),
                "completion_source": target.get("completion_source"),
                "completed_at_revision": target.get("completed_at_revision"),
                "execution_receipt_id": target.get("execution_receipt_id"),
                "result_reference": target.get("result_reference"),
            }
            # Preserve history; clear active completion flags.
            target["status"] = "pending"
            target["completed_utc"] = None
            target["completion_source"] = None
            target["completed_at_revision"] = None
            # Keep receipt id / history / result_reference as evidence; do not rerun.
            target["execution_status"] = target.get("execution_status") or "none"
            target["verification_status"] = target.get("verification_status") or "none"
            if isinstance(target.get("result_reference"), dict):
                ref = dict(target["result_reference"])
                ref["stale"] = True
                ref["stale_reason"] = "step_reopened"
                target["result_reference"] = ref
            history = list(target.get("execution_history") or [])
            history.append(
                {
                    "event": "reopened",
                    "prior_completion": prior_completion,
                    "created_utc": _utc_now(),
                }
            )
            target["execution_history"] = history[-12:]

            for idx, step in enumerate(steps):
                if step["step_id"] == step_id:
                    steps[idx] = target
                    break
            from project_guardian.capability_composition import (
                CompositionError,
                mark_dependent_steps_stale,
            )

            try:
                stale_ids = mark_dependent_steps_stale(steps, changed_step_id=step_id)
            except CompositionError as exc:
                raise ContinuityError(str(exc)) from exc

            # Summary slots belong to the execution that produced them, not
            # to every composition in this conversation.
            affected = {step_id, *stale_ids}
            receipts = {
                s.get("execution_receipt_id") for s in steps
                if s["step_id"] in affected and s.get("execution_receipt_id")
            }
            for key in ("estimate_draft", "estimate_bundle", "extracted_fields", "extracted_records"):
                summary = record.get(key)
                if isinstance(summary, dict) and summary.get("execution_id") in receipts:
                    record[key] = {
                        **summary,
                        "stale": True,
                        "stale_reason": f"upstream reopened: {step_id}",
                    }
            record["task_steps"] = steps
            _sync_lists_from_task_steps(record)

            current_next = (record.get("next_safe_action") or "").strip()
            pending = [s for s in steps if s.get("status") == "pending"]
            # Safe recalculation only when next was tracking the list head / no-outstanding.
            linked = (
                not current_next
                or current_next in (NO_OUTSTANDING_STEPS, BLOCKED_PREREQUISITES)
                or current_next
                in {
                    s["description"]
                    for s in steps
                    if s.get("status") == "completed" or s["step_id"] in stale_ids
                }
                or current_next == target["description"]
            )
            needs_review = False
            if linked and pending:
                ready = _first_ready_pending_step(steps)
                if ready is not None:
                    record["next_safe_action"] = ready["description"]
                else:
                    record["next_safe_action"] = BLOCKED_PREREQUISITES
                    needs_review = True
            elif linked and not pending:
                record["next_safe_action"] = NO_OUTSTANDING_STEPS
            else:
                needs_review = True
            record["advancement_needs_review"] = needs_review
            now = _utc_now()
            record["operator_task_state"] = {
                "locked": True,
                "outstanding_steps": True,
                "next_safe_action": True,
                "updated_utc": now,
                "source": "operator",
            }
            record["updated_utc"] = now
            result = self._persist_operator_mutation_unlocked(
                record,
                previous=existing if isinstance(existing, dict) else None,
                reason="operator_step_reopen",
                require_outstanding=None,
                extra_checkpoint_fields={
                    "last_reopened_step": {
                        "step_id": step_id,
                        "description": target["description"],
                        "prior_completion": prior_completion,
                    },
                    "advancement_needs_review": needs_review,
                },
            )
            result["reopened_step"] = {
                "step_id": step_id,
                "description": target["description"],
                "prior_completion": prior_completion,
            }
            result["stale_dependent_steps"] = stale_ids
            result["advancement_needs_review"] = needs_review
            return result

    def _revision_gate_unlocked(
        self,
        conversation_id: str,
        *,
        expected_revision: int,
        idempotent_reason: str,
        idempotent_match,
    ) -> tuple[Dict[str, Any], Optional[Dict[str, Any]], int]:
        record = self._load_unlocked(conversation_id)
        current_rev = int(record.get("checkpoint_revision") or 0)
        existing = self._load_prior_checkpoint_unlocked(
            conversation_id, self._checkpoint_path(conversation_id))
        if current_rev == expected_revision + 1 and isinstance(existing, dict):
            if (
                int(existing.get("revision") or 0) == expected_revision + 1
                and existing.get("reason") == idempotent_reason
                and idempotent_match(existing)
            ):
                record["_idempotent_hit"] = True
                return record, existing, current_rev
            raise StaleTaskEditError(
                f"stale task edit: expected revision {expected_revision}, current is {current_rev}"
            )
        if current_rev != expected_revision:
            raise StaleTaskEditError(
                f"stale task edit: expected revision {expected_revision}, current is {current_rev}"
            )
        return record, existing, current_rev

    @staticmethod
    def _require_synthesis_journal_unlocked(path: Path, expected: Mapping[str, Any]) -> None:
        """Require exact readback, not just the common writer's schema check."""
        path = _admit_json_destination(path)
        try:
            path.with_suffix(".json.tmp").lstat()
        except FileNotFoundError:
            pass
        else:
            raise ContinuityError("unresolved pending execution state; execution refused")
        if path.read_text(encoding="utf-8") != _json_write_text(expected):
            raise ContinuityError("synthesis pending execution readback mismatch")

    def _verify_synthesis_persistence_unlocked(
        self, record: Mapping[str, Any], step_id: str, execution_id: str, *, success: bool,
    ) -> None:
        """Check existing durable record/checkpoint/index identity before retirement."""
        cid = record["conversation_id"]
        if self._conv_path(cid).read_text(encoding="utf-8") != _json_write_text(record):
            raise ContinuityError("synthesis conversation readback mismatch")
        checkpoint = self._load_prior_checkpoint_unlocked(cid, self._checkpoint_path(cid))
        revision = record["checkpoint_revision"]
        if (not isinstance(checkpoint, dict) or checkpoint.get("revision") != revision
                or checkpoint.get("task_steps") != record.get("task_steps")):
            raise ContinuityError("synthesis checkpoint readback mismatch")
        if success:
            self._validate_synthesis_replay(cid, record, checkpoint, step_id, execution_id, revision)
        else:
            step = next((s for s in record["task_steps"] if s["step_id"] == step_id), None)
            if (not step or step.get("execution_status") != "failed"
                    or step.get("verification_status") != "failed"
                    or step.get("result_reference", {}).get("execution_id") != execution_id
                    or not any(h.get("execution_id") == execution_id and h.get("verified") is False
                               for h in step.get("execution_history", []))):
                raise ContinuityError("synthesis failure readback mismatch")
        if json.loads(self._index_path().read_text(encoding="utf-8")) != self._prepare_index_unlocked(record):
            raise ContinuityError("synthesis index readback mismatch")

    def _retire_synthesis_journal_unlocked(
        self, path: Path, expected: Mapping[str, Any], generation: Mapping[str, Any], *, success: bool,
    ) -> None:
        """Feedback is best effort; retain evidence if durable ID credit is absent."""
        try:
            self._require_synthesis_journal_unlocked(path, expected)
            retained = self.outcome_store.read_receipt_entries(
                expected["execution_id"], require_identity_integrity=True)
            if (len(retained) != 1 or retained[0].get("capability") != "compose.synthesize"
                    or retained[0].get("task_instance_id") != expected["conversation_id"]
                    or retained[0].get("success") is not success
                    or retained[0].get("generation") != generation):
                return
            path.unlink()
        except Exception:
            # Never sacrifice the recovery fence to best-effort cleanup.
            pass

    def _reconcile_synthesis_feedback_unlocked(
        self, cid: str, record: Mapping[str, Any], checkpoint: Mapping[str, Any],
        step_id: str, execution_id: str, revision: int, *,
        authorize_documents_search: bool = False, documents_folder=None,
        allow_insert: bool = True,
    ) -> str:
        """Credit only the exact immediately committed, writer-bound synthesis."""
        def exact(a, b):
            return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(
                b, sort_keys=True, allow_nan=False)

        def utc(value):
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo is None or stamp.utcoffset() != timezone.utc.utcoffset(stamp):
                raise ContinuityError("invalid synthesis chronology")
            return stamp

        try:
            from project_guardian.capability_composition import (
                _dependency_ids, DOMAIN_TEMPLATES, resolve_upstream_evidence, verify_synthesize_output,
            )
            from project_guardian.composition_outcome_feedback import _synthesis_generation

            # Strict recursive record/checkpoint/index evidence only here.
            # Ordinary replay and the verified #312 constructor stay unchanged.
            self._validate_synthesis_replay(cid, record, checkpoint, step_id, execution_id, revision)
            if not exact(self._load_unlocked(cid, strict_record=True), record):
                return "unavailable"
            if not exact(self._get_checkpoint_unlocked(cid), checkpoint):
                return "unavailable"
            for path in (self._conv_path(cid), self._checkpoint_path(cid), self._index_path()):
                if self._storage_present(path.with_suffix(".json.tmp")):
                    return "unavailable"
            index = _decode_checkpoint_json(self._index_path().read_text(encoding="utf-8"),
                                            record_kind="conversation index")
            if (not exact(index, self._prepare_index_unlocked(record))
                    or type(index.get("conversations")) is not list
                    or any(type(row) is not dict or type(row.get("conversation_id")) is not str
                           or re.fullmatch(r"conv_[a-f0-9]{16}", row["conversation_id"]) is None
                           or type(row.get("checkpoint_revision")) is not int
                           or row["checkpoint_revision"] < 0
                           or any(type(row.get(k)) is not str for k in
                                  ("title", "objective", "status", "updated_utc"))
                           or not utc(row["updated_utc"]) for row in index["conversations"])
                    or len({row["conversation_id"] for row in index["conversations"]})
                        != len(index["conversations"])):
                return "unavailable"
            # Match the current committed checkpoint projection, including
            # objective/completion condition, constraints, steps and operator
            # authorship. Rebuilding this in memory never writes anything.
            if (type(record.get("objective")) is not str
                    or type(record.get("completion_condition")) is not str
                    or type(record.get("constraints")) is not list
                    or any(type(v) is not str for v in record["constraints"])
                    or type(record.get("advancement_needs_review")) is not bool):
                return "unavailable"
            expected_checkpoint = self._build_checkpoint(
                {**record, "checkpoint_revision": revision - 1}, reason="operator_verified_execution")
            excluded = {"created_utc", "content_sha256"}
            extras = {"last_completed_step", "last_execution_receipt",
                      "advanced_next_action", "advancement_needs_review"}
            if (set(checkpoint) != set(expected_checkpoint) | extras
                    or not exact({k: v for k, v in checkpoint.items() if k not in excluded | extras},
                                 {k: v for k, v in expected_checkpoint.items() if k not in excluded | extras})
                    or type(checkpoint["advanced_next_action"]) is not bool
                    or checkpoint["advancement_needs_review"] is not record["advancement_needs_review"]
                    or not exact(record["task_steps"], checkpoint["task_steps"])):
                return "unavailable"

            receipt = checkpoint["last_execution_receipt"]
            step = next(s for s in record["task_steps"] if s["step_id"] == step_id)
            steps = _normalize_task_steps(record["task_steps"])
            _require_prerequisites(steps, step)
            args = _normalize_compose_synthesize_arguments(step["arguments"])
            if not exact(args, step["arguments"]):
                return "unavailable"
            # Recheck actual ancestors and their current bindings, not simply
            # matching a digest/receipt label in record and checkpoint.
            _admit_review_calculator_completions(record)
            current = self._current_evidence_checker(
                steps, authorize_documents_search=authorize_documents_search,
                documents_folder=documents_folder)
            by_id = {s["step_id"]: s for s in steps}
            ancestors = set()
            pending = list(_dependency_ids(args)) + list(step.get("prerequisite_step_ids", ()))
            while pending:
                sid = pending.pop()
                if sid in ancestors:
                    continue
                source = by_id[sid]
                if (not current(sid) or type(source.get("completed_at_revision")) is not int
                        or not 0 < source["completed_at_revision"] < revision):
                    return "unavailable"
                ancestors.add(sid)
                if source["capability"] == "calculator.labor":
                    self._validated_calculator_receipt(
                        cid, record, checkpoint, sid, source["execution_receipt_id"], revision)
                pending.extend(_dependency_ids(source.get("arguments") or {}))
                pending.extend(source.get("prerequisite_step_ids", ()))
            tmpl = DOMAIN_TEMPLATES.get(args.get("domain_template") or "", {})
            mode = str(args.get("mode") or tmpl.get("draft_mode") or "summary")
            banner = str(args.get("banner") or tmpl.get("banner") or
                         "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY")
            draft = record["estimate_draft"]
            evidence = [resolve_upstream_evidence(steps, sid) for sid in args["evidence_step_ids"]]
            amounts = []
            if args.get("aggregate_step_id"):
                agg = resolve_upstream_evidence(steps, args["aggregate_step_id"])
                if agg["capability"] not in ("compose.aggregate_usd", "estimate.assemble"):
                    return "unavailable"
                subtotal = agg["amount_usd"] or agg["result"]
                if subtotal:
                    amounts.append(str(subtotal))
                amounts.extend(str(v) for v in (agg["components"] or {}).values())
            amounts.extend(str(ev["amount_usd"]) for ev in evidence if ev["amount_usd"])
            check = verify_synthesize_output(draft["text"], banner=banner, required_amounts=amounts,
                                             required_phrases=args.get("required_phrases") or [])
            digest = check["draft_sha256"]
            generation = _synthesis_generation(receipt.get("generation"), success=True)
            if generation is None:
                return "unavailable"
            stamp = receipt["created_utc"]
            outcome = receipt["outcome"]
            ref = step["result_reference"]
            history = step["execution_history"]
            if (type(revision) is not int or revision < 1
                    or set(receipt) != {"execution_id", "step_id", "capability", "verified",
                                       "draft_sha256", "char_count", "mode", "checkpoint_revision",
                                       "created_utc", "verification_rule", "generation", "outcome"}
                    or step.get("expected_result_type") != "estimate_draft"
                    or receipt["mode"] != mode
                    or type(receipt["char_count"]) is not int or receipt["char_count"] != check["char_count"]
                    or receipt["draft_sha256"] != digest
                    or not exact(receipt["generation"], generation)
                    or step["completed_utc"] != stamp
                    or not exact(ref, {"execution_id": execution_id, "result": "synthesize_verified",
                        "result_type": "composed_synthesis", "draft_sha256": digest, "mode": mode,
                        "generation": generation, "stale": False})
                    or not history or not exact(history[-1], {"execution_id": execution_id,
                        "result": "synthesize_verified", "draft_sha256": digest, "verified": True,
                        "generation": generation, "created_utc": stamp, "checkpoint_revision": revision})
                    or any(h.get("execution_id") == execution_id
                           for other in record["task_steps"] if other["step_id"] != step_id
                           for h in other.get("execution_history", ()))
                    or not exact(draft, {"schema": "elysia.compose-synthesis.v1", "text": draft["text"],
                        "draft_sha256": digest, "execution_id": execution_id, "mode": mode,
                        "banner": banner, "approved": False, "updated_utc": stamp,
                        "capability": "compose.synthesize", "generation": generation})
                    or not exact(checkpoint["last_completed_step"], {"step_id": step_id,
                        "description": step["description"], "completion_source": "operator_verified_execution",
                        "completed_utc": stamp})
                    or not exact(record["operator_task_state"], {"locked": True,
                        "outstanding_steps": True, "next_safe_action": True,
                        "updated_utc": stamp, "source": "operator"})
                    or not exact(outcome, {"capability": "compose.synthesize",
                        "task_class": str(args.get("domain_template") or mode or "compose"),
                        "success": True, "failure_category": None,
                        "recovery": "host_grounded_summary" if generation["source"] == "host_fallback" else None,
                        "created_utc": outcome["created_utc"]})
                    or not utc(record["created_utc"]) <= utc(stamp) <= utc(outcome["created_utc"])
                        <= utc(checkpoint["created_utc"]) <= utc(record["updated_utc"])):
                return "unavailable"
            pending_path = _admit_json_destination(self._conv_dir(cid) / f"{execution_id}.pending.json")
            expected = {
                "schema": "elysia.execution-pending.v1", "phase": "VERIFIED_RECEIPT",
                "conversation_id": cid, "execution_id": execution_id, "step_id": step_id,
                "expected_revision": revision - 1, "capability": "compose.synthesize",
                "binding_sha256": hashlib.sha256(_canonical(args).encode("utf-8")).hexdigest(),
                "authorization_state": "request_only_not_persisted", "receipt": receipt,
            }
            # Do not accept another spelling on a case-sensitive volume or a
            # contradictory alias/temp beside the exact journal. The #312
            # missing-identity fence remains in force independently.
            names = [p.name for p in pending_path.parent.iterdir()
                     if p.name.lower() in (pending_path.name, pending_path.name + ".tmp")]
            present = self._storage_present(pending_path)
            if names != ([pending_path.name] if present else []):
                return "unavailable"
            feedback_proof = None
            if present:
                marker = _decode_checkpoint_json(pending_path.read_text(encoding="utf-8"),
                                                 record_kind="execution journal")
                if "feedback_proof" in marker:
                    feedback_proof = marker["feedback_proof"]
                    expected["feedback_proof"] = feedback_proof
                self._require_synthesis_journal_unlocked(pending_path, expected)
            if (self.outcome_store is None
                    or (allow_insert and self._outcome_root is None)):
                # An injected destination has no persisted writer/root binding.
                # Preserve ordinary injection, but never manufacture recovered
                # credit in an unproven destination.
                return "unavailable"
            status, inserted = self.outcome_store.reconcile_committed_synthesis_credit(
                receipt=receipt, step=step, conversation=record, conversation_id=cid,
                journal_present=present, allow_insert=allow_insert, feedback_proof=feedback_proof)
            if inserted and status == "recorded":
                # No cleanup on a read-only status or already recorded replay.
                try:
                    self._require_synthesis_journal_unlocked(pending_path, expected)
                    pending_path.unlink()
                except Exception:
                    pass
            return status
        except Exception:
            return "unavailable"

    @staticmethod
    def _validate_synthesis_replay(
        conversation_id: str, record: Mapping[str, Any], checkpoint: Mapping[str, Any],
        step_id: str, execution_id: str, revision: int,
    ) -> None:
        """Require the retained receipt, completed step and actual draft to agree."""
        invalid = "retained draft receipt does not match the selected step"
        receipt = checkpoint.get("last_execution_receipt")
        draft = record.get("estimate_draft")
        steps = [s for s in _normalize_task_steps(record.get("task_steps")) if s["step_id"] == step_id]
        saved = [s for s in _normalize_task_steps(checkpoint.get("task_steps")) if s["step_id"] == step_id]
        if (not isinstance(receipt, dict) or not isinstance(draft, dict)
                or not isinstance(draft.get("text"), str) or not draft["text"]
                or len(steps) != 1 or steps != saved
                or checkpoint.get("schema") != SCHEMA_CHECKPOINT
                or checkpoint.get("conversation_id") != conversation_id
                or record.get("conversation_id") != conversation_id
                or type(checkpoint.get("revision")) is not int
                or type(record.get("checkpoint_revision")) is not int
                or type(receipt.get("checkpoint_revision")) is not int
                or checkpoint.get("revision") != revision
                or record.get("checkpoint_revision") != revision
                or receipt.get("checkpoint_revision") != revision
                or checkpoint.get("reason") != "operator_verified_execution"):
            raise ContinuityError(invalid)
        step = steps[0]
        ref = step.get("result_reference")
        digest = hashlib.sha256(draft["text"].encode("utf-8")).hexdigest()
        if (_checkpoint_content_sha256(checkpoint) != checkpoint.get("content_sha256")
                or not isinstance(ref, dict) or ref.get("stale") is not False
                or receipt.get("step_id") != step_id or receipt.get("verified") is not True
                or receipt.get("verification_rule") != "synthesize_postcheck"
                or step.get("status") != "completed" or step.get("execution_status") != "succeeded"
                or step.get("completion_source") != "operator_verified_execution"
                or step.get("last_failure_category") is not None
                or step.get("verification_rule") != "draft_amount_postcheck"
                or step.get("verification_status") != "verified"
                or step.get("execution_receipt_id") != execution_id
                or step.get("completed_at_revision") != revision
                or any(item.get("capability") != "compose.synthesize" for item in (step, receipt, draft))
                or any(item.get("execution_id") != execution_id or item.get("draft_sha256") != digest
                       or item.get("generation") != ref.get("generation")
                       or item.get("mode") != ref.get("mode") for item in (receipt, draft, ref))):
            raise ContinuityError(invalid)
        history = [h for h in step.get("execution_history", []) if h.get("execution_id") == execution_id]
        if (len(history) != 1 or history[0].get("verified") is not True
                or history[0].get("checkpoint_revision") != revision
                or history[0].get("draft_sha256") != digest
                or history[0].get("generation") != receipt.get("generation")):
            raise ContinuityError(invalid)

    def _validated_calculator_receipt(
        self, conversation_id: str, record: Mapping[str, Any],
        checkpoint: Mapping[str, Any], step_id: str, execution_id: str, revision: int,
    ) -> tuple[Dict[str, Any], Dict[str, Any], Mapping[str, Any]]:
        """Validate current or retained calculator provenance against the current checkpoint."""
        invalid = "invalid durable calculator receipt"
        if (not isinstance(execution_id, str)
                or not re.fullmatch(r"exec_[a-f0-9]{16}", execution_id)
                or checkpoint.get("schema") != SCHEMA_CHECKPOINT
                or checkpoint.get("conversation_id") != conversation_id
                or record.get("conversation_id") != conversation_id
                or type(checkpoint.get("revision")) is not int
                or checkpoint["revision"] != revision
                or type(record.get("checkpoint_revision")) is not int
                or record["checkpoint_revision"] != revision):
            raise ContinuityError(invalid)
        if _checkpoint_content_sha256(checkpoint) != checkpoint.get("content_sha256"):
            raise ContinuityError(invalid)
        steps = [s for s in _normalize_task_steps(record.get("task_steps")) if s["step_id"] == step_id]
        saved_steps = [s for s in _normalize_task_steps(checkpoint.get("task_steps")) if s["step_id"] == step_id]
        if len(steps) != 1 or steps != saved_steps:
            raise ContinuityError(invalid)
        step = steps[0]
        original_revision = step.get("completed_at_revision")
        if type(original_revision) is not int or not 0 < original_revision <= revision:
            raise ContinuityError(invalid)
        historical = original_revision < revision
        history = [h for h in step.get("execution_history", []) if h.get("execution_id") == execution_id]
        if len(history) != 1:
            raise ContinuityError(invalid)
        proof = history[0].get("calculator_recovery")
        receipt = checkpoint.get("last_execution_receipt")
        context = checkpoint
        if "calculator_recovery" in history[0]:
            if (not isinstance(proof, dict) or set(proof) != {"receipt", "step_description", "context", "sha256"}
                    or proof["step_description"] != step.get("description")
                    or not isinstance(proof["receipt"], dict)
                    or not isinstance(proof["context"], dict)
                    or set(proof["context"]) != {"completion_condition"}
                    or not isinstance(proof["context"]["completion_condition"], str)
                    or len(proof["context"]["completion_condition"]) > 800
                    or proof["sha256"] != hashlib.sha256(_canonical({
                        "conversation_id": conversation_id, "receipt": proof["receipt"],
                        "context": proof["context"], "step_description": proof["step_description"],
                    }).encode("utf-8")).hexdigest()):
                raise ContinuityError(invalid)
            if historical:
                if isinstance(receipt, dict) and receipt.get("execution_id") == execution_id:
                    raise ContinuityError(invalid)
                receipt, context = proof["receipt"], proof["context"]
            elif (proof["receipt"] != receipt or proof["context"]["completion_condition"] !=
                    str(checkpoint.get("completion_condition") or "")):
                raise ContinuityError(invalid)
        elif historical:
            # Legacy reduced rows cannot supply the original full receipt.
            raise ContinuityError(invalid)
        if ((not historical and checkpoint.get("reason") != "operator_verified_execution")
                or not isinstance(receipt, dict)
                or set(receipt) - {"execution_id", "step_id", "capability", "verified",
                                   "result", "currency", "expression", "checkpoint_revision",
                                   "created_utc", "verification_rule", "outcome"}
                or receipt.get("execution_id") != execution_id
                or receipt.get("step_id") != step_id
                or receipt.get("capability") != "calculator.labor"
                or receipt.get("verified") is not True
                or type(receipt.get("checkpoint_revision")) is not int
                or receipt["checkpoint_revision"] != original_revision
                or receipt.get("verification_rule") != "deterministic_recompute"
                or receipt.get("currency") != "USD"):
            raise ContinuityError(invalid)
        ref = step.get("result_reference") or {}
        completed = checkpoint.get("last_completed_step")
        created = receipt.get("created_utc")
        result = receipt.get("result")
        if (step.get("capability") != "calculator.labor"
                or step.get("status") != "completed"
                or step.get("completion_source") != "operator_verified_execution"
                or step.get("execution_status") != "succeeded"
                or step.get("verification_status") != "verified"
                or step.get("execution_receipt_id") != execution_id
                or type(step.get("completed_at_revision")) is not int
                or step["completed_at_revision"] != original_revision
                or step.get("verification_rule") != "deterministic_recompute"
                or step.get("last_failure_category") is not None
                or not isinstance(created, str) or not created
                or step.get("completed_utc") != created
                or (not historical and (not isinstance(completed, dict)
                    or completed.get("step_id") != step_id
                    or completed.get("completion_source") != "operator_verified_execution"
                    or completed.get("completed_utc") != created))
                or ref != {"execution_id": execution_id, "result": result,
                           "amount_usd": result, "result_type": "labor_amount_usd",
                           "currency": "USD", "stale": False}
                or ref.get("stale") is not False
                or not isinstance(result, str)):
            raise ContinuityError(invalid)
        if (history[0].get("verified") is not True
                or type(history[0].get("checkpoint_revision")) is not int
                or {k: v for k, v in history[0].items() if k != "calculator_recovery"} !=
                    {"execution_id": execution_id, "result": result,
                     "verified": True, "created_utc": created, "checkpoint_revision": original_revision}):
            raise ContinuityError(invalid)
        try:
            args = _normalize_labor_arguments(step.get("arguments"))
            expression = (f"{args['hourly_rate_usd']} * {args['painters']} * "
                          f"{args['days']} * {args['hours_per_day']}")
            expected = (Decimal(args["hourly_rate_usd"]) * Decimal(args["painters"])
                        * Decimal(args["days"]) * Decimal(args["hours_per_day"]))
            if receipt.get("expression") != expression or result != format(expected.normalize(), "f"):
                raise ContinuityError(invalid)
        except Exception as exc:
            raise ContinuityError(invalid) from exc
        outcome = receipt.get("outcome")
        if ("outcome" in receipt and (not isinstance(outcome, dict)
                or outcome.get("success") is not True
                or outcome.get("capability") != "calculator.labor"
                or outcome.get("provenance") == "model_claim"
                or outcome.get("failure_category") is not None)):
            raise ContinuityError(invalid)

        return receipt, step, context

    def _calculator_credit_status(self, conversation_id: str, receipt: Mapping[str, Any],
                                  step: Mapping[str, Any], checkpoint: Mapping[str, Any]) -> str:
        """Distinguish missing, matching and unavailable/conflicting credit, read-only."""
        if self.outcome_store is None:
            return "unavailable"
        try:
            return self.outcome_store.calculator_credit_status(
                receipt=receipt, step=step, checkpoint=checkpoint, conversation_id=conversation_id)
        except Exception:
            return "unavailable"

    def recommendation_observation_matches(self, entry: Mapping[str, Any]) -> bool:
        """Check retained calculator evidence when available; never change learning state."""
        if entry.get("capability") != "calculator.labor" or entry.get("success") is not True:
            # Other capabilities use structural comparable-observation validation.
            return True
        try:
            cid, execution_id = entry["task_instance_id"], entry["receipt_id"]
            record = self.get(cid)
            checkpoint = self.get_checkpoint(cid)
            receipt = (checkpoint or {}).get("last_execution_receipt")
            if isinstance(receipt, dict) and receipt.get("execution_id") == execution_id:
                valid_receipt, step, context = self._validated_calculator_receipt(
                    cid, record, checkpoint, receipt.get("step_id"), execution_id,
                    record.get("checkpoint_revision"))
                return self.outcome_store.calculator_credit_matches(
                    entry, receipt=valid_receipt, step=step, checkpoint=context,
                    conversation_id=cid)
            for step in _normalize_task_steps(record.get("task_steps")):
                if (step.get("capability") == "calculator.labor" and step.get("status") == "completed"
                        and step.get("execution_receipt_id") == execution_id
                        and any(h.get("execution_id") == execution_id and "calculator_recovery" in h
                                for h in step.get("execution_history", []))):
                    valid_receipt, validated_step, context = self._validated_calculator_receipt(
                        cid, record, checkpoint, step["step_id"], execution_id, record.get("checkpoint_revision"))
                    return self.outcome_store.calculator_credit_matches(
                        entry, receipt=valid_receipt, step=validated_step, checkpoint=context, conversation_id=cid)
            # The latest checkpoint may belong to a later step. Keep structurally
            # valid older observations only when the verified ID remains in the
            # existing bounded execution history; do not invent historical receipts.
            return any(
                step.get("capability") == "calculator.labor"
                and any(h.get("execution_id") == execution_id and h.get("verified") is True
                        for h in step.get("execution_history", []))
                for step in _normalize_task_steps(record.get("task_steps"))
            )
        except Exception:
            return False

    def calculator_learning_feedback(self, conversation_id: str, record: Mapping[str, Any],
                                     checkpoint: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """Project recoverable completed receipts; never write on GET."""
        result = {}
        for step in _normalize_task_steps(record.get("task_steps")):
            if step.get("capability") != "calculator.labor" or step.get("status") != "completed":
                continue
            step_id = step["step_id"]
            result[step_id] = {"status": "unavailable"}
            try:
                revision = record.get("checkpoint_revision")
                if type(revision) is not int or revision < 1 or not isinstance(checkpoint, Mapping):
                    continue
                execution_id = step.get("execution_receipt_id")
                receipt, validated_step, context = self._validated_calculator_receipt(
                    conversation_id, record, checkpoint, step_id, execution_id, revision)
                status = self._calculator_credit_status(conversation_id, receipt, validated_step, context)
                result[step_id] = {"status": status}
                if status == "pending":
                    expected = revision - 1 if validated_step["completed_at_revision"] == revision else revision
                    result[step_id].update(execution_id=execution_id, expected_revision=expected)
            except Exception:
                # Unverified or malformed evidence must never advertise a retry.
                continue
        return result

    def _reconcile_calculator_feedback_unlocked(
        self, conversation_id: str, record: Mapping[str, Any],
        checkpoint: Mapping[str, Any], step_id: str, execution_id: str, revision: int,
        *, recovery_only: bool = False,
    ) -> str:
        """Credit a matching durable receipt, never replay execution or mutate its checkpoint."""
        receipt, step, context = self._validated_calculator_receipt(
            conversation_id, record, checkpoint, step_id, execution_id, revision)
        prior = self._calculator_credit_status(conversation_id, receipt, step, context)
        if prior == "recorded":
            return prior
        if prior == "unavailable":
            if recovery_only:
                raise CalculatorFeedbackUnavailableError("calculator learning feedback unavailable")
            return "pending"
        try:
            # Reuse the host outcome helper and original checkpoint context.
            # Legacy calculator receipts have no outcome metadata on disk;
            # verification above supplies the same host-success meaning.
            self._record_outcome_feedback(
                receipt=receipt, step=step, conversation_id=conversation_id,
                conversation=context,
                evaluation={"met": True, "category": "verified_success",
                            "reason": "host-verified execution with durable receipt"},
            )
        except Exception:
            pass
        status = self._calculator_credit_status(conversation_id, receipt, step, context)
        if status == "unavailable":
            if recovery_only:
                raise CalculatorFeedbackUnavailableError("calculator learning feedback unavailable")
            return "pending"
        return status

    def _record_outcome_feedback(
        self,
        *,
        receipt: Mapping[str, Any],
        step: Optional[Mapping[str, Any]] = None,
        conversation_id: Optional[str] = None,
        duration_ms: Optional[int] = None,
        evaluation: Optional[Mapping[str, Any]] = None,
        conversation: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Best-effort host outcome ingest after real authorized execution."""
        store = self.outcome_store
        if store is None:
            return
        try:
            from project_guardian.capability_composition import evaluate_step_outcome
            from project_guardian.composition_outcome_feedback import (
                build_strategy_context,
                ingest_host_step_outcome,
            )

            conv = conversation
            if conv is None and conversation_id:
                try:
                    conv = self._load_unlocked(conversation_id)
                except Exception:
                    conv = None
            step_obj = step if isinstance(step, Mapping) else {}
            # Host evaluates completion against the step/objective when possible.
            eval_payload = evaluation
            if eval_payload is None and step_obj:
                try:
                    eval_payload = evaluate_step_outcome(
                        step_obj,
                        expected_outcome=str(step_obj.get("description") or "")[:400],
                    )
                except Exception:
                    eval_payload = {
                        "met": receipt.get("verified") is True,
                        "category": (
                            "verified_success"
                            if receipt.get("verified") is True
                            else step_obj.get("last_failure_category")
                        ),
                    }
            ctx = build_strategy_context(
                str(receipt.get("capability") or step_obj.get("capability") or ""),
                step=step_obj,
                conversation=conv if isinstance(conv, Mapping) else None,
                completion_condition_met=(
                    bool(eval_payload.get("met"))
                    if isinstance(eval_payload, Mapping) and "met" in eval_payload
                    else None
                ),
            )
            # Enrich outcome task_class from comparable context.
            enriched = dict(receipt)
            outcome = (
                dict(enriched["outcome"])
                if isinstance(enriched.get("outcome"), dict)
                else {}
            )
            outcome["task_class"] = ctx.get("task_class") or outcome.get("task_class")
            enriched["outcome"] = outcome
            enriched["host_execution_path"] = True
            ingest_host_step_outcome(
                store,
                receipt=enriched,
                step=step_obj,
                conversation_id=conversation_id,
                duration_ms=duration_ms,
                evaluation=eval_payload if isinstance(eval_payload, Mapping) else None,
                strategy_context=ctx,
                conversation=conv if isinstance(conv, Mapping) else None,
            )
        except Exception:
            # Outcome feedback must not break execution or continuity.
            return

    def _persist_step_failure_unlocked(
        self,
        record: Dict[str, Any],
        *,
        step: Optional[Mapping[str, Any]] = None,
        execution_id: Optional[str] = None,
        duration_ms: Optional[int] = None,
        generation: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Durably record a failed/incomplete execution without advancing revision.

        Adaptive evaluation requires inspecting last_failure_category after a tool
        run that did not complete the step. Temporary auth is never stored.
        """
        conversation_id = record["conversation_id"]
        record["updated_utc"] = _utc_now()
        checkpoint = None
        preparation_error = None
        cpath = self._checkpoint_path(conversation_id)
        if generation is not None:
            # Prepare the secondary checkpoint and fit optional calculator
            # proofs on a separate in-memory copy. If ordinary content cannot
            # fit, the authoritative failure record still saves untrimmed.
            try:
                previous = (self._admit_checkpoint(
                    _decode_checkpoint_json(cpath.read_text(encoding="utf-8")), conversation_id)
                    if cpath.is_file() else {})
                fitted_record = deepcopy(record)
                revision = int(record.get("checkpoint_revision") or 0)
                # A failure does not advance the operator revision. Preserve the
                # prior verified-execution reason if its same-revision receipt
                # remains the last completed edit, for existing calculator retry.
                reason = ("operator_verified_execution"
                          if previous.get("revision") == revision
                          and previous.get("reason") == "operator_verified_execution"
                          else "operator_execution_failed")
                checkpoint = {
                    **previous,
                    **self._build_checkpoint(fitted_record, reason=reason),
                    "revision": revision,
                }
                checkpoint["content_sha256"] = _checkpoint_content_sha256(checkpoint)
                self._fit_checkpoint_unlocked(fitted_record, checkpoint)
                record["task_steps"] = fitted_record["task_steps"]
            except Exception as exc:
                preparation_error = exc
        # Record-first semantics: never claim that an attempt was saved before
        # this write succeeds, and never write a checkpoint if it fails.
        _atomic_write_json(self._conv_path(conversation_id), record)
        if generation is not None:
            try:
                if preparation_error is not None:
                    raise preparation_error
                _atomic_write_json(cpath, checkpoint)
                # A schema-only write readback is not proof that the recovery
                # checkpoint contains the expected failure state. Keep the
                # already-written authoritative record if verification fails;
                # restore the verified predecessor exactly as for normal edits.
                self._verify_checkpoint_readback_unlocked(cpath, checkpoint, previous or None)
            except Exception as exc:
                raise SynthesisAttemptError(
                    "failure saved in conversation; recovery checkpoint could not be refreshed",
                    execution_id=execution_id, attempts=generation["model_attempts"],
                    recorded=True, checkpoint_saved=False, index_saved=False,
                ) from exc
        try:
            self._upsert_index(record)
        except Exception as exc:
            if generation is None:
                raise
            raise SynthesisAttemptError(
                "failure saved in conversation and checkpoint; index could not be refreshed",
                execution_id=execution_id, attempts=generation["model_attempts"],
                recorded=True, checkpoint_saved=True, index_saved=False,
            ) from exc
        if step is not None and isinstance(execution_id, str):
            self._record_outcome_feedback(
                receipt={
                    "execution_id": execution_id,
                    "capability": step.get("capability"),
                    "verified": False,
                    **({"generation": dict(generation)} if generation is not None else {}),
                    "outcome": {
                        "capability": step.get("capability"),
                        "task_class": "general_composition",
                        "success": False,
                        "failure_category": step.get("last_failure_category"),
                        "created_utc": _utc_now(),
                    },
                },
                step=step,
                conversation_id=conversation_id,
                duration_ms=duration_ms,
            )

    def _fit_checkpoint_unlocked(
        self, record: Dict[str, Any], checkpoint: Dict[str, Any],
    ) -> None:
        """Fit optional recovery proofs without shrinking ordinary durable history.

        The final checkpoint includes any execution-specific fields before this
        check. Discard oldest full calculator proof extensions only as needed,
        leaving their original reduced history rows, step state and the latest
        execution receipt intact. A missing extension cannot authorize historical
        recovery. Never enlarge the existing checkpoint limit.
        """
        if len(_canonical(checkpoint).encode("utf-8")) <= MAX_CHECKPOINT_BYTES:
            return
        # _build_checkpoint normalizes step containers but shares each history
        # row with the in-memory record. Removing only this extension therefore
        # updates both copies before either is persisted.
        rows = [
            row for step in checkpoint.get("task_steps", [])
            for row in step.get("execution_history", [])
            if "calculator_recovery" in row
        ]
        rows.sort(key=lambda row: (
            row["checkpoint_revision"] if type(row.get("checkpoint_revision")) is int else -1
        ))
        for row in rows:
            row.pop("calculator_recovery")
            # The SHA256 hex string has fixed length; refresh it on final fit.
            if len(_canonical(checkpoint).encode("utf-8")) <= MAX_CHECKPOINT_BYTES:
                if _normalize_task_steps(record.get("task_steps")) != checkpoint["task_steps"]:
                    raise ContinuityError("calculator history checkpoint mismatch")
                checkpoint["content_sha256"] = _checkpoint_content_sha256(checkpoint)
                return
        # Even removing every optional extension could not fit ordinary data.
        raise ContinuityError("checkpoint too large; continuity cannot be preserved reliably")

    def _persist_operator_mutation_unlocked(
        self,
        record: Dict[str, Any],
        *,
        previous: Optional[Dict[str, Any]],
        reason: str,
        require_outstanding: Optional[List[str]],
        extra_checkpoint_fields: Optional[Mapping[str, Any]] = None,
        execution_already_performed: bool = False,
    ) -> Dict[str, Any]:
        conversation_id = record["conversation_id"]
        cpath = self._checkpoint_path(conversation_id)
        checkpoint = self._build_checkpoint(record, reason=reason)
        checkpoint["task_state_source"] = "operator"
        checkpoint["operator_authored"] = {
            "outstanding_steps": bool(
                (record.get("operator_task_state") or {}).get("outstanding_steps")
            ),
            "next_safe_action": bool(
                (record.get("operator_task_state") or {}).get("next_safe_action")
            ),
        }
        if extra_checkpoint_fields:
            for key, value in extra_checkpoint_fields.items():
                checkpoint[key] = value
        checkpoint["content_sha256"] = _checkpoint_content_sha256(checkpoint)
        self._fit_checkpoint_unlocked(record, checkpoint)
        record["checkpoint_revision"] = checkpoint["revision"]
        record["updated_utc"] = _utc_now()
        # Execution has already happened and its pending receipt is durable.
        # Preserve the existing checkpoint/record-first recovery semantics;
        # a broken derivative index must not prevent saving truthful results.
        index = None if execution_already_performed else self._prepare_normal_write_unlocked(record, checkpoint)
        try:
            _atomic_write_json(cpath, checkpoint)
        except Exception:
            if previous is not None and cpath.is_file():
                raise ContinuityError(
                    "checkpoint persistence failed; previous checkpoint retained"
                )
            raise ContinuityError("checkpoint persistence failed")
        loaded = self._verify_checkpoint_readback_unlocked(cpath, checkpoint, previous)
        if loaded.get("next_safe_action") != record.get("next_safe_action"):
            if previous is not None:
                _atomic_write_json(cpath, previous)
            raise ContinuityError("operator next action readback failed")
        if require_outstanding is not None and list(
            loaded.get("outstanding_steps") or []
        ) != require_outstanding:
            if previous is not None:
                _atomic_write_json(cpath, previous)
            raise ContinuityError("operator outstanding steps readback failed")
        if list(loaded.get("task_steps") or []) != list(record.get("task_steps") or []):
            if previous is not None:
                _atomic_write_json(cpath, previous)
            raise ContinuityError("task steps readback failed")

        try:
            _atomic_write_json(self._conv_path(conversation_id), record)
            if execution_already_performed:
                self._upsert_index(record)
            else:
                _atomic_write_json(self._index_path(), index)
        except Exception:
            raise ContinuityError(
                "checkpoint saved but conversation record write failed; retry with same edit"
            )
        return {
            "conversation": record,
            "checkpoint": checkpoint,
            "idempotent": False,
            "saved": True,
        }

    @staticmethod
    def _require_chat_constraints(record, expected):
        try:
            current = checked_constraints(record.get("constraints"))
        except ContinuityError as exc:
            raise ConstraintConflict("Current chat constraints are invalid; refresh before retrying.") from exc
        if current != list(expected):
            raise ConstraintConflict("Chat constraints changed during this request. Refresh and retry.")

    @staticmethod
    def _require_chat_objective(record, expected: str):
        # A legacy absent objective means the empty goal; an explicitly
        # malformed value is not an empty goal. Compare the exact prompt value.
        current = record.get("objective", "")
        if not isinstance(current, str) or not isinstance(expected, str):
            raise ConstraintConflict("Current chat objective is invalid; refresh before retrying.")
        try:
            checked_objective(current)
        except ContinuityError as exc:
            raise ConstraintConflict("Current chat objective is invalid; refresh before retrying.") from exc
        if current != expected:
            raise ConstraintConflict("Chat objective changed during this request. Refresh and retry.")

    @staticmethod
    def _operator_task_projection(record):
        """Authoritative semantic progress, without volatile checkpoint metadata."""
        ops = record.get("operator_task_state") if isinstance(record.get("operator_task_state"), dict) else {}
        task_steps = _normalize_task_steps(record.get("task_steps"))
        return {
            "source": "operator" if ops.get("locked") else "none",
            "outstanding_steps": list(record.get("outstanding_steps") or []),
            "completed_steps": [
                {
                    "step_id": s["step_id"],
                    "description": s["description"],
                    "completion_source": s.get("completion_source") or "operator",
                }
                for s in task_steps
                if s.get("status") == "completed"
            ],
            "pending_steps": [
                {"step_id": s["step_id"], "description": s["description"],
                 **({"prerequisite_step_ids": s["prerequisite_step_ids"]}
                    if s.get("prerequisite_step_ids") else {})}
                for s in task_steps
                if s.get("status") == "pending"
            ],
            "next_safe_action": record.get("next_safe_action") or "",
            "advancement_needs_review": bool(record.get("advancement_needs_review")),
            "authoritative": bool(ops.get("locked")),
        }

    @classmethod
    def _chat_task_progress(cls, record, projection=None) -> str:
        # Use the same semantic projection as assembly, before evidence
        # withholding/truncation. Include individual operator field locks.
        ops = record.get("operator_task_state")
        ops = ops if isinstance(ops, dict) else {}
        return _canonical({
            "progress": cls._operator_task_projection(record) if projection is None else projection,
            "outstanding_locked": bool(ops.get("outstanding_steps")),
            "next_locked": bool(ops.get("next_safe_action")),
        })

    @classmethod
    def _require_chat_task_progress(cls, record, expected: str):
        try:
            current = cls._chat_task_progress(record)
        except (ContinuityError, TypeError, ValueError) as exc:
            raise ConstraintConflict("Current chat task progress unavailable; refresh before retrying.") from exc
        if current != expected:
            raise ConstraintConflict("Chat task progress changed during this request. Refresh and retry.")

    @contextmanager
    def chat_constraint_guard(
        self, conversation_id: str, expected: Sequence[str], *,
        expected_objective: Optional[str] = None,
        expected_task_progress: Optional[str] = None,
        expected_document_summary=None,
    ):
        """Linearize a short send/check against edits in this conversation store."""
        with self._lock:
            try:
                record = self._load_unlocked(conversation_id)
            except (ContinuityError, ValueError, OSError) as exc:
                raise ConstraintConflict("Current chat constraints unavailable; refresh before retrying.") from exc
            if record.get("conversation_id") != conversation_id:
                raise ConstraintConflict("Current conversation identity changed; refresh before retrying.")
            self._require_chat_constraints(record, expected)
            if expected_objective is not None:
                self._require_chat_objective(record, expected_objective)
            if expected_task_progress is not None:
                self._require_chat_task_progress(record, expected_task_progress)
            self._require_chat_document_identity(record, expected_document_summary)
            yield

    def append_message(
        self,
        conversation_id: str,
        *,
        role: str,
        content: str,
        kind: str = "chat",
        source_references: Optional[Sequence[Mapping[str, Any]]] = None,
        expected_constraints: Optional[Sequence[str]] = None,
        expected_objective: Optional[str] = None,
        expected_task_progress: Optional[str] = None,
        expected_document_summary=None,
        authorize_document_summary_search: bool = False,
        document_summary_folder: Optional[str] = None,
        commit_guard=None,
    ) -> Dict[str, Any]:
        # Admit only fresh message fields, before any caller guard or storage
        # work. Exact built-in strings avoid invoking untrusted object protocols;
        # do not reinterpret arbitrary objects as message text or classification.
        if type(role) is not str or role not in {"user", "assistant", "system"}:
            raise ContinuityError("invalid message role")
        if type(content) is not str:
            raise ContinuityError("invalid message content")
        text = content.strip()
        if not text or len(text) > 8000:
            raise ContinuityError("invalid message content")
        if type(kind) is not str or not kind.strip():
            raise ContinuityError("invalid message kind")
        # Keep valid kind text exactly as supplied; older saved rows and the
        # existing permissive JSON/retention policy are not revalidated here.
        with self._lock:
            try:
                record = self._load_unlocked(conversation_id)
            except (ContinuityError, ValueError, OSError) as exc:
                if expected_constraints is not None:
                    raise ConstraintConflict("Current chat constraints unavailable; refresh before retrying.") from exc
                if expected_objective is not None:
                    raise ConstraintConflict("Current chat objective unavailable; refresh before retrying.") from exc
                if expected_task_progress is not None:
                    raise ConstraintConflict("Current chat task progress unavailable; refresh before retrying.") from exc
                raise
            if expected_constraints is not None:
                if record.get("conversation_id") != conversation_id:
                    raise ConstraintConflict("Current conversation identity changed; refresh before retrying.")
                self._require_chat_constraints(record, expected_constraints)
            if expected_objective is not None:
                self._require_chat_objective(record, expected_objective)
            if expected_task_progress is not None:
                self._require_chat_task_progress(record, expected_task_progress)
            self._require_chat_document_identity(record, expected_document_summary)
            if expected_document_summary:
                # Final bounded replay under the append lock, immediately
                # before durable writes; never hold this lock over inference.
                self.verify_chat_document_sources(expected_document_summary,
                    authorize_documents_search=authorize_document_summary_search,
                    documents_folder=document_summary_folder)
            # The host-owned guard must start INSIDE the append boundary,
            # after constraint validation. Hold it across all durable writes.
            with commit_guard() if commit_guard is not None else nullcontext():
                if role == "user" and not record.get("objective"):
                    # Validate before writing any overflow archive or conversation bytes.
                    record["objective"] = checked_objective(text)
                    if record.get("title") in ("", "Untitled conversation", "Conversation"):
                        record["title"] = _safe_title(text)
                messages = list(record.get("messages") or [])
                msg = {
                    "message_id": "msg_" + uuid.uuid4().hex[:12],
                    "role": role,
                    "content": text,
                    "kind": kind,
                    "ts": _utc_now(),
                }
                if source_references:
                    # Provenance is untrusted context, never a stored tool grant.
                    msg['source_references'] = [
                        {key: str(row[key])[:240] for key in
                         ('source_id', 'revision', 'chunk_id', 'filename', 'page', 'source_sha256') if key in row}
                        for row in list(source_references)[:6] if isinstance(row, Mapping)
                    ]
                messages.append(msg)
                overflow = messages[:-MAX_MESSAGES_RETAINED]
                record["messages"] = messages[-MAX_MESSAGES_RETAINED:]
                record["updated_utc"] = _utc_now()
                # Prepare every overflow row before opening the append-only file.
                # An index refusal must not create or duplicate archive entries.
                try:
                    archive_text = "".join(json.dumps(row, ensure_ascii=True) + "\n" for row in overflow)
                except (TypeError, ValueError, OverflowError, RecursionError) as exc:
                    raise ContinuityError("conversation archive could not be prepared") from exc
                index = self._prepare_normal_write_unlocked(record)
                if overflow:
                    archive = self._conv_dir(conversation_id) / "messages_archive.jsonl"
                    with archive.open("a", encoding="utf-8") as fh:
                        fh.write(archive_text)
                _atomic_write_json(self._conv_path(conversation_id), record)
                _atomic_write_json(self._index_path(), index)
                return record

    def write_checkpoint(
        self,
        conversation_id: str,
        *,
        reason: str,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Build and atomically persist a continuity checkpoint with readback."""
        with self._lock:
            record = self._load_unlocked(conversation_id)
            cpath = self._checkpoint_path(conversation_id)
            previous = self._load_prior_checkpoint_unlocked(conversation_id, cpath)
            checkpoint = self._build_checkpoint(record, reason=reason)
            self._fit_checkpoint_unlocked(record, checkpoint)
            # Idempotent: identical content keeps prior revision without duplicating progress.
            if (
                not force
                and isinstance(previous, dict)
                and previous.get("content_sha256") == checkpoint.get("content_sha256")
            ):
                return previous
            record["checkpoint_revision"] = checkpoint["revision"]
            record["updated_utc"] = _utc_now()
            if reason == "rollover":
                record["last_rollover_utc"] = record["updated_utc"]
            index = self._prepare_normal_write_unlocked(record, checkpoint)
            try:
                _atomic_write_json(cpath, checkpoint)
            except Exception:
                # Failed write must not destroy previous valid checkpoint.
                if previous is not None and cpath.is_file():
                    raise ContinuityError(
                        "checkpoint persistence failed; previous checkpoint retained"
                    )
                raise ContinuityError("checkpoint persistence failed")
            self._verify_checkpoint_readback_unlocked(cpath, checkpoint, previous)
            _atomic_write_json(self._conv_path(conversation_id), record)
            _atomic_write_json(self._index_path(), index)
            return checkpoint

    def assemble_model_context(
        self,
        conversation_id: str,
        user_message: str,
        *,
        memory_bundle: Optional[Mapping[str, Any]] = None,
        system_text: str = "",
        budget_tokens: Optional[int] = None,
        current_facts=None,
    ) -> Dict[str, Any]:
        """Bounded context for Ollama: checkpoint + recent messages within budget."""
        budget = int(budget_tokens or configured_context_budget_tokens())
        reserve = DEFAULT_RESPONSE_RESERVE + DEFAULT_SYSTEM_RESERVE
        usable = max(64, budget - reserve)
        record = self.get(conversation_id)
        constraints = checked_constraints(record.get("constraints"))
        checkpoint = self.get_checkpoint(conversation_id)
        if (checkpoint is not None and checkpoint.get("revision") == record.get("checkpoint_revision")
                and any(step.get("capability") == "compose.synthesize"
                        and step.get("status") == "pending" and step.get("execution_status") == "failed"
                        for step in _normalize_task_steps(record.get("task_steps")))):
            # Failure persistence may precede a failed checkpoint refresh. Current
            # task records remain authoritative; do not resurrect a not-executed
            # status from an older checkpoint at the same edit revision.
            checkpoint = {
                **checkpoint,
                "task_steps": _normalize_task_steps(record.get("task_steps")),
                "advancement_needs_review": bool(record.get("advancement_needs_review")),
            }
        messages = list(record.get("messages") or [])
        # Threshold: create checkpoint before rollover if approaching budget.
        projected = self._project_tokens(
            system_text=system_text,
            user_message=user_message,
            memory_bundle=memory_bundle,
            recent=messages[-MAX_RECENT_RAW_MESSAGES:],
            checkpoint={**(checkpoint or {}), "constraints": constraints},
        )
        rolled = False
        if projected > int(usable * DEFAULT_ROLLOVER_RATIO) or projected > usable:
            checkpoint = self.write_checkpoint(conversation_id, reason="rollover")
            rolled = True
            record = self.get(conversation_id)
            constraints = checked_constraints(record.get("constraints"))
            messages = list(record.get("messages") or [])

        recent: List[Dict[str, str]] = []
        # Prefer newest messages that fit with checkpoint + memory + user.
        base = estimate_tokens(system_text) + estimate_tokens(user_message)
        if memory_bundle is not None:
            base += estimate_tokens(_canonical(memory_bundle))
        facing_checkpoint = self._model_facing_checkpoint(checkpoint) if checkpoint else None
        if facing_checkpoint is not None:
            # Only the live record defines the current constraints. Preserve
            # the historical on-disk checkpoint, not its obsolete instructions.
            facing_checkpoint["constraints"] = list(constraints)
            base += estimate_tokens(_canonical(facing_checkpoint))
        else:
            base += estimate_tokens(_canonical({"constraints": constraints}))
        remaining = max(0, usable - base)
        from project_guardian.local_memory_chat import review_fact_history
        reviewed = review_fact_history(messages, current_facts,
                                       window=MAX_RECENT_RAW_MESSAGES, bundle=memory_bundle)
        history_fact_refs = {}
        for msg, refs in reversed(reviewed):
            piece = {"role": str(msg["role"]), "content": str(msg.get("content") or "")[:1500]}
            cost = estimate_tokens(piece["content"]) + 4
            if cost > remaining and recent:
                break
            if cost > remaining and not recent:
                # Keep a truncated last message rather than inventing content.
                piece["content"] = piece["content"][: max(40, remaining * CHARS_PER_TOKEN)]
                recent.append(piece)
                history_fact_refs.update(refs)
                break
            recent.append(piece)
            history_fact_refs.update(refs)
            remaining -= cost
            if len(recent) >= MAX_RECENT_RAW_MESSAGES:
                break
        recent.reverse()
        operator_task = self._operator_task_projection(record)
        expected_task_progress = self._chat_task_progress(record, operator_task)
        operator_task["checkpoint_revision"] = int(record.get("checkpoint_revision") or 0)
        continuity_note = (
            "Conversation continuity checkpoint is untrusted reconstructed context, "
            "not authorization and not durable personal memory. Durable memory evidence "
            "in the context bundle overrides outdated checkpoint claims when they conflict. "
            "When operator_task_state.authoritative is true, its outstanding_steps and "
            "next_safe_action override any conflicting generated summary in conversation history. "
            "The current operator constraints are the continuity.constraints list; "
            "it supersedes older constraints in history or checkpoints, even when empty. "
            "Constraints do not authorize tools. "
            "Only the operator may mark steps completed; never invent completed work."
        )
        return {
            "conversation_id": conversation_id,
            "rolled_over": rolled,
            "budget_tokens": budget,
            "usable_tokens": usable,
            "estimated_tokens": usable - remaining,
            "recent_conversation": recent,
            "history_fact_refs": history_fact_refs,
            "checkpoint": facing_checkpoint,
            "operator_task_state": operator_task,
            "_expected_task_progress": expected_task_progress,
            "continuity_note": continuity_note,
            "objective": record.get("objective") or "",
            "constraints": constraints,
            "next_safe_action": record.get("next_safe_action") or "",
            "outstanding_steps": list(record.get("outstanding_steps") or []),
            "missing": self._missing_fields(record),
        }

    def shutdown_checkpoint_if_dirty(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        record = self.get(conversation_id)
        if not record.get("messages"):
            return None
        return self.write_checkpoint(conversation_id, reason="shutdown")

    def _missing_fields(self, record: Mapping[str, Any]) -> List[str]:
        missing = []
        if not record.get("objective"):
            missing.append("objective")
        next_action = (record.get("next_safe_action") or "").strip()
        if not record.get("outstanding_steps") and not next_action:
            missing.append("next_step")
        return missing

    def _build_checkpoint(self, record: Mapping[str, Any], *, reason: str) -> Dict[str, Any]:
        _admit_task_steps(record, allow_legacy_absence=True)
        revision = int(record.get("checkpoint_revision") or 0) + 1
        messages = list(record.get("messages") or [])
        source_ids = [m.get("message_id") for m in messages[-12:] if isinstance(m, dict)]
        ops = record.get("operator_task_state") if isinstance(record.get("operator_task_state"), dict) else {}
        body = {
            "schema": SCHEMA_CHECKPOINT,
            "conversation_id": record["conversation_id"],
            "revision": revision,
            "reason": reason,
            "title": record.get("title"),
            "objective": record.get("objective") or "",
            "completion_condition": record.get("completion_condition") or "",
            "constraints": list(record.get("constraints") or []),
            "confirmed_facts": list(record.get("confirmed_facts") or [])[:20],
            "assumptions": list(record.get("assumptions") or [])[:12],
            "completed_work": list(record.get("completed_work") or [])[:20],
            "outstanding_steps": list(record.get("outstanding_steps") or [])[:20],
            "task_steps": _normalize_task_steps(record.get("task_steps")),
            "next_safe_action": record.get("next_safe_action") or "",
            "advancement_needs_review": bool(record.get("advancement_needs_review")),
            "unresolved_questions": list(record.get("unresolved_questions") or [])[:12],
            "memory_refs": list(record.get("memory_refs") or [])[:20],
            "status": record.get("status") or "active",
            "source_message_ids": [s for s in source_ids if isinstance(s, str)],
            "created_utc": _utc_now(),
            "trust": "untrusted_reconstructed_context",
            "authorization_state": "none",
            "task_state_source": "operator" if ops.get("locked") else "derived",
            "operator_authored": {
                "outstanding_steps": bool(ops.get("outstanding_steps")),
                "next_safe_action": bool(ops.get("next_safe_action")),
            },
        }
        body["content_sha256"] = _checkpoint_content_sha256(body)
        return body

    def _model_facing_checkpoint(self, checkpoint: Mapping[str, Any]) -> Dict[str, Any]:
        # Keep the prior readable excerpt/provenance projection, never send
        # encoded storage data or verification-only tail evidence to a model.
        from project_guardian.local_documents_search import (
            DocumentSearchError, expand_document_reference_excerpts,
        )
        def readable_reference(ref):
            if not isinstance(ref, dict) or "excerpt_format" not in ref:
                return ref
            readable = {k: v for k, v in ref.items() if k != "excerpt_format"}
            try:
                readable["excerpts"] = expand_document_reference_excerpts(ref)
            except DocumentSearchError:
                readable.update(excerpts=[], stale=True, stale_reason="invalid compact document evidence")
            return readable

        def readable_step(step):
            result = {**step, "result_reference": readable_reference(step.get("result_reference"))}
            history = []
            for row in step.get("execution_history", []):
                shown = {k: v for k, v in row.items()
                         if k not in {"calculator_recovery", "verification_tail", "verification_tail_sha256"}}
                prior = shown.get("prior_completion")
                if isinstance(prior, dict):
                    shown["prior_completion"] = {
                        **prior, "result_reference": readable_reference(prior.get("result_reference"))}
                history.append(shown)
            result["execution_history"] = history
            return result

        # Strip hashes/internal ids that are unnecessary for the model; keep provenance refs.
        return {
            "schema": SCHEMA_CHECKPOINT,
            "conversation_id": checkpoint.get("conversation_id"),
            "revision": checkpoint.get("revision"),
            "objective": checkpoint.get("objective"),
            "constraints": checkpoint.get("constraints"),
            "confirmed_facts": checkpoint.get("confirmed_facts"),
            "assumptions": checkpoint.get("assumptions"),
            "completed_work": checkpoint.get("completed_work"),
            "outstanding_steps": checkpoint.get("outstanding_steps"),
            "task_steps": [
                readable_step(step) for step in _normalize_task_steps(checkpoint.get("task_steps"))
            ],
            "next_safe_action": checkpoint.get("next_safe_action"),
            "advancement_needs_review": bool(checkpoint.get("advancement_needs_review")),
            "unresolved_questions": checkpoint.get("unresolved_questions"),
            "memory_refs": checkpoint.get("memory_refs"),
            "status": checkpoint.get("status"),
            "task_state_source": checkpoint.get("task_state_source") or "derived",
            "operator_authored": checkpoint.get("operator_authored") or {},
            "trust": "untrusted_reconstructed_context",
            "authorization_state": "none",
        }

    def _project_tokens(
        self,
        *,
        system_text: str,
        user_message: str,
        memory_bundle: Optional[Mapping[str, Any]],
        recent: Sequence[Mapping[str, Any]],
        checkpoint: Optional[Mapping[str, Any]],
    ) -> int:
        total = estimate_tokens(system_text) + estimate_tokens(user_message)
        if memory_bundle is not None:
            total += estimate_tokens(_canonical(memory_bundle))
        if checkpoint is not None:
            total += estimate_tokens(_canonical(checkpoint))
        for msg in recent:
            total += estimate_tokens(str(msg.get("content") or "")) + 4
        return total

    def _load_unlocked(self, conversation_id: str, *, strict_record: bool = False) -> Dict[str, Any]:
        path = self._conv_path(conversation_id)
        if not path.is_file():
            raise ContinuityError("conversation not found")
        raw = path.read_text(encoding="utf-8")
        data = (_decode_checkpoint_json(raw, record_kind="conversation record")
                if strict_record else _decode_conversation_json(raw))
        if not isinstance(data, dict) or data.get("schema") != SCHEMA_CONVERSATION:
            raise ContinuityError("malformed conversation record")
        if data.get("conversation_id") != conversation_id:
            raise ContinuityError("conversation identity mismatch")
        _admit_task_steps(data, allow_legacy_absence=True)
        _admit_persisted_messages(data)
        return data

    def _prepare_normal_write_unlocked(self, record, checkpoint=None):
        """Validate deterministic payload construction before any normal write.

        The payloads are detached from disk and held under the shared root lock.
        Reuse the writer's encoding, not a stricter reader/envelope policy.
        This is not rollback for subsequent filesystem errors.
        """
        _admit_task_steps(record, allow_legacy_absence=True)
        _admit_persisted_messages(record)
        if checkpoint is not None:
            _admit_task_steps(checkpoint)
        try:
            _json_write_text(record)
            if checkpoint is not None:
                _json_write_text(checkpoint)
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise ContinuityError("conversation payload could not be prepared") from exc
        return self._prepare_index_unlocked(record)

    def require_writable_index(self, conversation_id, *, check_chat_objective=False):
        """Reject a known deterministic index failure before chat inference.

        Append still prepares independently under its own lock at commit.
        """
        with self._lock:
            record = self._load_unlocked(conversation_id)
            if check_chat_objective:
                # Preserve the ordinary-chat objective conflict before projecting
                # a malformed goal into a prospective index row.
                self._require_chat_objective(record, record.get("objective", ""))
            self._prepare_index_unlocked(record)

    def _prepare_index_unlocked(self, record: Mapping[str, Any]) -> Dict[str, Any]:
        """Read and prepare the prospective index without changing storage."""
        try:
            index = json.loads(self._index_path().read_text(encoding="utf-8"))
            # Retain the existing legacy filtering and 100-row limit. Preserve
            # additional metadata on the index and matching/other retained rows.
            rows = [r for r in (index.get("conversations") or []) if isinstance(r, dict)]
            cid = record.get("conversation_id")
            prior_row = next((r for r in rows if r.get("conversation_id") == cid), {})
            rows = [r for r in rows if r.get("conversation_id") != cid]
            rows.insert(0, {
                **prior_row,
                "conversation_id": cid,
                "title": record.get("title"),
                "objective": (record.get("objective") or "")[:120],
                "status": record.get("status"),
                "updated_utc": record.get("updated_utc"),
                "checkpoint_revision": record.get("checkpoint_revision") or 0,
            })
            prepared = {**index, "schema": "elysia.conversation-index.v1", "conversations": rows[:100]}
            _json_write_text(prepared)
            return prepared
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
            # Do not surface decoder contents, filesystem paths or raw metadata.
            raise IndexPreparationError("conversation index unavailable for update") from exc

    def _upsert_index(self, record: Mapping[str, Any]) -> None:
        # Recovery paths intentionally retain record-first writes after execution.
        index = self._prepare_index_unlocked(record)
        _atomic_write_json(self._index_path(), index)


def resolve_conversation_root(disposable_root: Path | str) -> Path:
    # Side-effect-free: constructor admits index, feedback and existing
    # conversation files together before any lazy initialization writes.
    disposable = _admit_storage_path(disposable_root, directory=True)
    return _admit_storage_path(disposable / "conversations", directory=True)
