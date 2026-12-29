"""Durable host-verified composition outcome feedback (not personal memory).

Stores bounded execution outcomes for evidence-based capability ranking.
Model claims, documents, and conversation text cannot manufacture entries.
Authorization is never granted or inherited from this store.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import threading
from pathlib import Path
from weakref import WeakValueDictionary
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple


SCHEMA = "elysia.composition-outcome-feedback.v1"
DEFAULT_MIN_ATTEMPTS = 10
DEFAULT_MIN_TASK_INSTANCES = 3
# Cap correlated retries within one task instance so one conversation cannot dominate.
DEFAULT_MAX_OBSERVATIONS_PER_INSTANCE = 2
MAX_ENTRIES = 2000
_EXEC_ID_RE = re.compile(r"^exec_[a-f0-9]{16}$")
_CAP_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,79}$")

# Capability → output types it can satisfy (general, not profession-specific).
CAPABILITY_OUTPUT_TYPES: Dict[str, frozenset] = {
    "local.documents.search": frozenset({"document_excerpts"}),
    "calculator.labor": frozenset({"usd_amount"}),
    "compose.extract_fields": frozenset({"structured_fields"}),
    "compose.extract_records": frozenset({"structured_records"}),
    "compose.aggregate_usd": frozenset({"usd_aggregate"}),
    "compose.synthesize": frozenset({"grounded_draft", "grounded_summary"}),
    "estimate.assemble": frozenset({"usd_aggregate"}),
    "estimate.draft": frozenset({"grounded_draft"}),
}

CAPABILITY_DEFAULT_INPUT: Dict[str, str] = {
    "local.documents.search": "free_text",
    "calculator.labor": "numeric",
    "compose.extract_fields": "labeled_text",
    "compose.extract_records": "markdown_table",
    "compose.aggregate_usd": "numeric",
    "compose.synthesize": "free_text",
    "estimate.assemble": "numeric",
    "estimate.draft": "free_text",
}

CAPABILITY_VERIFICATION: Dict[str, str] = {
    "local.documents.search": "evidence_criteria",
    "calculator.labor": "deterministic_recompute",
    "compose.extract_fields": "source_span",
    "compose.extract_records": "source_span",
    "compose.aggregate_usd": "deterministic_recompute",
    "compose.synthesize": "grounded_amounts",
    "estimate.assemble": "deterministic_recompute",
    "estimate.draft": "grounded_amounts",
}

# Normalized failure classes for operator-facing diagnostics.
FAILURE_CLASS_UNAVAILABLE = "unavailable_dependency"
FAILURE_CLASS_UNAUTHORIZED = "unauthorized_request"
FAILURE_CLASS_INVALID_INPUT = "invalid_input"
FAILURE_CLASS_UNSUCCESSFUL = "unsuccessful_execution"
FAILURE_CLASS_INSUFFICIENT_EVIDENCE = "insufficient_evidence"
FAILURE_CLASS_ENVIRONMENT = "environment_outage"


class OutcomeFeedbackError(ValueError):
    pass


def _synthesis_generation(value: Any, *, success: bool) -> Optional[Dict[str, Any]]:
    """Validate bounded host provenance; never store model text or raw errors."""
    if value is None:
        return None
    if (not isinstance(value, Mapping)
            or set(value) != {"source", "model_attempts", "model_failures"}):
        raise OutcomeFeedbackError("invalid generation metadata")
    source = value.get("source")
    attempts = value.get("model_attempts")
    failures = value.get("model_failures")
    if (not isinstance(source, str) or source not in {"local_model", "host_fallback"}
            or type(attempts) is not int or not 0 <= attempts <= 2
            or not isinstance(failures, list)
            or any(not isinstance(f, str) or f not in {"generation_failed", "output_rejected"}
                   for f in failures)):
        raise OutcomeFeedbackError("invalid generation metadata")
    expected_failures = attempts - 1 if source == "local_model" and success else attempts
    if (len(failures) != expected_failures
            or (source == "host_fallback" and attempts != 2)
            or (source == "local_model" and success and attempts == 0)):
        raise OutcomeFeedbackError("inconsistent generation metadata")
    return {"source": source, "model_attempts": attempts, "model_failures": list(failures)}


def _synthesis_credit(
    generation: Optional[Mapping[str, Any]], *, success: bool, eligible: bool,
) -> Tuple[Optional[bool], bool]:
    """Derive model credit from validated host evidence, never from output alone."""
    if generation is None:
        return None, False
    model_success = success and generation["source"] == "local_model"
    # A rejected reply is evidence even if the other call failed. No reply
    # (including failure before the first call) says nothing about quality.
    observed = model_success or "output_rejected" in generation["model_failures"]
    return model_success, eligible and observed


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def resolve_outcome_feedback_root(disposable_root: Path | str) -> Path:
    root = Path(disposable_root)
    return root / "data" / "composition_outcome_feedback"


def _admit_outcome_destination(path: Path) -> Path:
    from project_guardian.contained_startup import (
        ContainedStartupError, admit_runtime_storage_path,
    )
    try:
        path = admit_runtime_storage_path(path, directory=False)
        for suffix in (".bak", ".tmp"):
            admit_runtime_storage_path(path.with_suffix(path.suffix + suffix), directory=False)
        return path
    except ContainedStartupError as exc:
        raise OutcomeFeedbackError("Unsafe or unavailable outcome storage path") from exc


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path = _admit_outcome_destination(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_suffix(path.suffix + ".bak")
    tmp = path.with_suffix(path.suffix + ".tmp")
    data = json.dumps(payload, indent=2, ensure_ascii=True) + "\n"
    previous: Optional[str] = None
    if path.is_file():
        try:
            previous = path.read_text(encoding="utf-8")
            backup.write_text(previous, encoding="utf-8")
        except OSError:
            previous = None
    try:
        tmp.write_text(data, encoding="utf-8")
        os.replace(str(tmp), str(path))
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict) or loaded.get("schema") != payload.get("schema"):
            raise OutcomeFeedbackError("outcome store readback failed")
    except Exception:
        # Restore prior content if present so a bad write cannot wipe history.
        if previous is not None:
            try:
                path.write_text(previous, encoding="utf-8")
            except OSError:
                if backup.is_file():
                    try:
                        os.replace(str(backup), str(path))
                    except OSError:
                        pass
        raise


_FAILURE_CATEGORY_CLASSES = {
    "evidence_criteria_unmet": FAILURE_CLASS_INSUFFICIENT_EVIDENCE,
    "tool_ok_insufficient_evidence": FAILURE_CLASS_INSUFFICIENT_EVIDENCE,
    "missing_information": FAILURE_CLASS_INSUFFICIENT_EVIDENCE,
    "ambiguous_information": FAILURE_CLASS_INSUFFICIENT_EVIDENCE,
    "conflicting_evidence": FAILURE_CLASS_INSUFFICIENT_EVIDENCE,
    "invalid_arguments": FAILURE_CLASS_INVALID_INPUT,
    "incorrect_result": FAILURE_CLASS_UNSUCCESSFUL,
    "tool_exception": FAILURE_CLASS_UNSUCCESSFUL,
    "recoverable_failure": FAILURE_CLASS_UNSUCCESSFUL,
    "terminal_failure": FAILURE_CLASS_UNSUCCESSFUL,
    "unauthorized": FAILURE_CLASS_UNAUTHORIZED,
    "authorization_required": FAILURE_CLASS_UNAUTHORIZED,
    "policy_denied": FAILURE_CLASS_UNAUTHORIZED,
    "unavailable_capability": FAILURE_CLASS_UNAVAILABLE,
    "upstream_stale": FAILURE_CLASS_ENVIRONMENT,
    "stale_upstream": FAILURE_CLASS_ENVIRONMENT,
}


def normalize_failure_class(failure_category: Optional[str]) -> Optional[str]:
    if not failure_category:
        return None
    key = str(failure_category).strip().lower()
    return _FAILURE_CATEGORY_CLASSES.get(key, FAILURE_CLASS_UNSUCCESSFUL)


def _entry_id(
    receipt_id: str,
    capability: str,
    task_class: str,
    success: bool,
    comparison_key: str = "",
) -> str:
    raw = (
        f"{receipt_id}|{capability}|{task_class}|{comparison_key}|"
        f"{int(bool(success))}"
    )
    return "out_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _writer_string_bounds_intact(entry: Mapping[str, Any]) -> bool:
    """Admit only possible writer lengths, without repairing retained rows.

    These character limits mirror ingest_receipt and build_strategy_context.
    Missing, None, empty and non-string legacy values are not length violations;
    each scoring path retains its existing independent structural checks.
    """
    for field, limit in (("task_class", 80), ("failure_category", 80),
                         ("recovery", 80), ("task_instance_id", 40)):
        value = entry.get(field)
        if isinstance(value, str) and len(value) > limit:
            return False
    ctx = entry.get("strategy_context")
    if isinstance(ctx, Mapping):
        for field, limit in (("required_output_type", 40), ("input_structure", 40),
                             ("verification_mode", 40), ("completion_condition", 200)):
            value = ctx.get(field)
            if isinstance(value, str) and len(value) > limit:
                return False
    return True


def _ordinary_feedback_consistent(entry: Mapping[str, Any]) -> bool:
    """Exclude explicit writer contradictions, without requiring legacy fields.

    The writer permits verified failures and success with a classified category.
    It normalizes the original category before truncating its stored text.
    Do not impose the strict comparable/synthesis admission contract here.
    """
    success = entry.get("success")
    credit = entry.get("counts_toward_reliability")
    if ("success" in entry and type(success) is not bool
            or "counts_toward_reliability" in entry and type(credit) is not bool):
        return False
    if "verification_status" in entry:
        status = entry["verification_status"]
        if status not in ("verified", "failed") or (success is True and status != "verified"):
            return False
    ctx = entry.get("strategy_context")
    if isinstance(ctx, Mapping) and "completion_condition_met" in ctx:
        met = ctx["completion_condition_met"]
        if (met is not None and type(met) is not bool) or (success is True and met is False):
            return False

    possible_classes = None
    if "failure_category" in entry:
        category = entry["failure_category"]
        if category is not None and not isinstance(category, str):
            return False
        possible_classes = {normalize_failure_class(category)}
        if isinstance(category, str) and len(category) == 80:
            # At the writer's character cap the original suffix is unknown.
            # It may make a known category custom, or finish a partially
            # visible known category after leading whitespace. A trailing
            # whitespace-only suffix can retain the exact normalized class.
            possible_classes.add(FAILURE_CLASS_UNSUCCESSFUL)
            prefix = category.lstrip().lower()
            possible_classes.update(
                cls for name, cls in _FAILURE_CATEGORY_CLASSES.items()
                if name.startswith(prefix)
            )
    if "failure_class" in entry:
        failure_class = entry["failure_class"]
        if failure_class is not None and (
            not isinstance(failure_class, str)
            or failure_class not in _FAILURE_CATEGORY_CLASSES.values()
        ):
            return False
        if possible_classes is not None and failure_class not in possible_classes:
            return False
        possible_classes = {failure_class}
    if "counts_toward_reliability" in entry and possible_classes is not None:
        # With an explicit class, compare to that classification. If it is
        # absent, compare only the two explicit category/credit fields and
        # admit any possible original classification; never fill in a field.
        excluded = {
            FAILURE_CLASS_UNAUTHORIZED, FAILURE_CLASS_UNAVAILABLE, FAILURE_CLASS_ENVIRONMENT,
        }
        if not any((cls not in excluded) is credit for cls in possible_classes):
            return False
    return True


def _ordinary_observation_identity_keys(entry: Mapping[str, Any]) -> Tuple[Tuple[str, ...], ...]:
    """Keys for detecting repeated retained rows, not general row admission.

    The writer distinguishes receipt/capability/task/context entries. A
    globally unique receipt is a stricter synthesis/explanation requirement;
    applying it here would discard legitimately scoped ordinary outcomes.
    Match the stored entry ID as well as the writer's scope independently, so
    a damaged alias or conflicting success cannot make a second observation.
    If neither identity is usable, compare only exact retained JSON rows.
    A unique incomplete legacy row keeps its existing diagnostic credit.
    """
    keys = []
    entry_id = entry.get("entry_id")
    if isinstance(entry_id, str) and entry_id:
        keys.append(("entry", entry_id))
    rid, cap, tc = (entry.get(field) for field in ("receipt_id", "capability", "task_class"))
    ck = entry.get("comparison_key", "")
    if (all(isinstance(value, str) and value for value in (rid, cap, tc))
            and isinstance(ck, str)):
        keys.append(("scope", rid, cap, tc, ck))
    if not keys:
        # Rows come from the JSON store. Canonicalize object member order
        # (also nested objects), without coercing types or repairing fields.
        # This digest identifies copies for scoring only, not receipt proof.
        # Do not expose row contents in diagnostics or persist a new ID.
        canonical_row = json.dumps(entry, sort_keys=True, ensure_ascii=True,
                                   separators=(",", ":"))
        keys.append(("keyless-row", hashlib.sha256(canonical_row.encode("ascii")).hexdigest()))
    return tuple(keys)


def _retained_outcome_identities_intact(entries: Any) -> bool:
    """Check only the evidence needed to establish absence of a receipt ID."""
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            return False
        rid, cap, tc = (entry.get(key) for key in
                        ("receipt_id", "capability", "task_class"))
        success = entry.get("success")
        ck = entry.get("comparison_key", "")
        if (not isinstance(rid, str) or not _EXEC_ID_RE.fullmatch(rid)
                or not isinstance(cap, str) or not _CAP_RE.fullmatch(cap)
                or not isinstance(tc, str) or not tc
                or type(success) is not bool or not isinstance(ck, str)):
            return False
        try:
            if entry.get("entry_id") != _entry_id(rid, cap, tc, success, comparison_key=ck):
                return False
        except UnicodeError:
            return False
    return True


def _threshold_from_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def build_strategy_context(
    capability: Optional[str],
    *,
    step: Optional[Mapping[str, Any]] = None,
    explicit: Optional[Mapping[str, Any]] = None,
    conversation: Optional[Mapping[str, Any]] = None,
    completion_condition_met: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build comparable-strategy context from host-known fields only."""
    cap = str(capability or "")
    exp = explicit if isinstance(explicit, Mapping) else {}
    step = step if isinstance(step, Mapping) else {}
    conv = conversation if isinstance(conversation, Mapping) else {}

    required_output = exp.get("required_output_type")
    if not isinstance(required_output, str) or not required_output.strip():
        outs = CAPABILITY_OUTPUT_TYPES.get(cap)
        required_output = sorted(outs)[0] if outs else None
    else:
        required_output = required_output.strip()[:40]

    input_structure = exp.get("input_structure")
    if not isinstance(input_structure, str) or not input_structure.strip():
        args = step.get("arguments") if isinstance(step.get("arguments"), dict) else {}
        # Infer from bound arguments when present.
        if isinstance(args.get("schema"), dict) and (
            args.get("schema", {}).get("record_key_field")
            or "extract_records" in cap
        ):
            input_structure = "markdown_table"
        elif "extract_fields" in cap:
            input_structure = "labeled_text"
        else:
            input_structure = CAPABILITY_DEFAULT_INPUT.get(cap)
    else:
        input_structure = input_structure.strip()[:40]

    verification_mode = exp.get("verification_mode")
    if not isinstance(verification_mode, str) or not verification_mode.strip():
        verification_mode = CAPABILITY_VERIFICATION.get(cap)
    else:
        verification_mode = verification_mode.strip()[:40]

    task_class = exp.get("task_class")
    if not isinstance(task_class, str) or not task_class.strip():
        task_class = _infer_task_class(cap, step)
    else:
        task_class = task_class.strip()[:80]

    completion = exp.get("completion_condition")
    if not isinstance(completion, str) or not completion.strip():
        completion = str(conv.get("completion_condition") or "").strip()[:200] or None
    else:
        completion = completion.strip()[:200]

    ctx = {
        "task_class": task_class,
        "required_output_type": required_output,
        "input_structure": input_structure,
        "verification_mode": verification_mode,
        "completion_condition": completion,
        "completion_condition_met": completion_condition_met,
        "capability_applicability": sorted(CAPABILITY_OUTPUT_TYPES.get(cap) or []),
    }
    ctx["comparison_key"] = comparison_key_for(ctx)
    ctx["context_complete"] = bool(
        ctx["required_output_type"]
        and ctx["input_structure"]
        and ctx["verification_mode"]
        and ctx["task_class"]
    )
    return ctx


def comparison_key_for(ctx: Mapping[str, Any]) -> str:
    parts = [
        str(ctx.get("task_class") or ""),
        str(ctx.get("required_output_type") or ""),
        str(ctx.get("input_structure") or ""),
        str(ctx.get("verification_mode") or ""),
    ]
    raw = "|".join(parts)
    return "ck_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def capability_satisfies_output(capability: str, required_output_type: Optional[str]) -> bool:
    if not required_output_type:
        return False
    outs = CAPABILITY_OUTPUT_TYPES.get(str(capability or ""))
    if not outs:
        return False
    return required_output_type in outs


def contexts_comparable(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """True only when both contexts describe the same required outcome family."""
    if not a or not b:
        return False
    if not a.get("context_complete") or not b.get("context_complete"):
        return False
    return (
        a.get("required_output_type") == b.get("required_output_type")
        and a.get("input_structure") == b.get("input_structure")
        and a.get("verification_mode") == b.get("verification_mode")
        and a.get("task_class") == b.get("task_class")
    )


def _outcome_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False,
                                     ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _unique_outcome_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise OutcomeFeedbackError("ambiguous outcome evidence")
        result[key] = value
    return result


def _outcome_utc(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() != timezone.utc.utcoffset(stamp):
        raise OutcomeFeedbackError("invalid outcome timestamp")
    return stamp


def _outcome_metadata(raw):
    return {k: v for k, v in raw.items() if k not in ("entries", "updated_utc")}


def _synthesis_credit_digest(receipt, entry, conversation):
    # Exclude only the time of feedback insertion, which may be later on replay.
    return _outcome_digest({"receipt": receipt,
                            "context": {k: conversation.get(k) for k in
                                        ("conversation_id", "objective", "completion_condition",
                                         "constraints", "task_steps")},
                            "entry": {k: v for k, v in entry.items() if k != "created_utc"}})


def _outcome_prefix_digest(path, raw, count):
    return _outcome_digest({"destination": os.path.normcase(str(path)),
                            "metadata": _outcome_metadata(raw),
                            "entries": raw["entries"][:count]})


# All independently constructed stores for an admitted primary share the
# existing writer's process-local critical section. Conversation operations
# acquire their root lock first; feedback methods never acquire it.
_OUTCOME_LOCKS = WeakValueDictionary()
_OUTCOME_LOCKS_GUARD = threading.Lock()


class OutcomeFeedbackStore:
    """Bounded durable outcome store keyed by host execution receipt ids."""

    def __init__(
        self,
        root: Path | str,
        *,
        min_attempts: Optional[int] = None,
        min_task_instances: Optional[int] = None,
        max_observations_per_instance: Optional[int] = None,
        initialize: bool = True,
    ) -> None:
        self.path = _admit_outcome_destination(Path(root) / "store.json")
        self.root = self.path.parent
        if initialize:
            self.root.mkdir(parents=True, exist_ok=True)
        self.min_attempts = max(
            1,
            int(
                min_attempts
                if min_attempts is not None
                else _threshold_from_env("ELYSIA_OUTCOME_MIN_ATTEMPTS", DEFAULT_MIN_ATTEMPTS)
            ),
        )
        self.min_task_instances = max(
            1,
            int(
                min_task_instances
                if min_task_instances is not None
                else _threshold_from_env(
                    "ELYSIA_OUTCOME_MIN_TASK_INSTANCES", DEFAULT_MIN_TASK_INSTANCES
                )
            ),
        )
        self.max_observations_per_instance = max(
            1,
            int(
                max_observations_per_instance
                if max_observations_per_instance is not None
                else DEFAULT_MAX_OBSERVATIONS_PER_INSTANCE
            ),
        )
        with _OUTCOME_LOCKS_GUARD:
            self._lock = _OUTCOME_LOCKS.get(self.path)
            if self._lock is None:
                self._lock = threading.Lock()
                _OUTCOME_LOCKS[self.path] = self._lock
        # A surviving backup means this is not a fresh store. Do not silently
        # replace missing primary evidence with an apparently clean empty store.
        with self._lock:
            if (initialize and not self.path.exists()
                    and not self.path.with_suffix(self.path.suffix + ".bak").exists()):
                self._write_store(self._empty_store())

    def _empty_store(self) -> Dict[str, Any]:
        return {
            "schema": SCHEMA,
            "created_utc": _utc_now(),
            "updated_utc": _utc_now(),
            "min_attempts_for_reliability": self.min_attempts,
            "min_task_instances_for_reliability": self.min_task_instances,
            "entries": [],
            "authorization_note": (
                "Outcome feedback never grants tool authorization or activates capabilities."
            ),
        }

    def _load(self) -> Dict[str, Any]:
        _admit_outcome_destination(self.path)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            # Corrupt primary: try backup, else re-init empty without claiming history.
            backup = self.path.with_suffix(self.path.suffix + ".bak")
            if backup.is_file():
                try:
                    raw = json.loads(backup.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and raw.get("schema") == SCHEMA:
                        # A backup may omit the last committed receipt. Keep
                        # existing recovery behavior, but mark the identity gap.
                        raw["recovery_note"] = "recovered from backup; newer receipt identities may be unavailable"
                        _atomic_write_json(self.path, raw)
                        return raw
                except (OSError, json.JSONDecodeError, OutcomeFeedbackError):
                    pass
            empty = self._empty_store()
            empty["recovery_note"] = f"reinitialized after corrupt store: {exc}"[:200]
            try:
                _atomic_write_json(self.path, empty)
            except Exception:
                pass
            return empty
        if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
            empty = self._empty_store()
            empty["recovery_note"] = "reinitialized after schema mismatch"
            try:
                _atomic_write_json(self.path, empty)
            except Exception:
                pass
            return empty
        entries = raw.get("entries")
        # Check the original evidence before permissive normalization or the
        # ingest path's row filtering / bounded truncation can hide damage.
        # Preserve the existing recovery marker on every subsequent write.
        # Normal feedback still proceeds; only new synthesis absence claims
        # are fail-closed until the missing identity evidence is resolved.
        if not _retained_outcome_identities_intact(entries):
            raw.setdefault("recovery_note", "outcome identity evidence damaged; history may be incomplete")
        if not isinstance(entries, list):
            raw["entries"] = []
        return raw

    def _write_store(self, store: Mapping[str, Any]) -> None:
        payload = dict(store)
        payload["schema"] = SCHEMA
        payload["updated_utc"] = _utc_now()
        _atomic_write_json(self.path, payload)

    def read_receipt_entries(self, execution_id: str, *,
                             expected_entry_id: Optional[str] = None,
                             require_identity_integrity: bool = False) -> list[Dict[str, Any]]:
        """Read matching credit without invoking the mutating corruption recovery.

        A new execution's absence check must not mistake a damaged receipt ID
        for an unused ID. Validate identity fields only, not ranking eligibility.
        Ordinary recovery reads keep their existing matching behavior.
        """
        with self._lock:
            _admit_outcome_destination(self.path)
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if (not isinstance(raw, dict) or raw.get("schema") != SCHEMA
                    or not isinstance(raw.get("entries"), list)
                    or any(not isinstance(entry, dict) for entry in raw["entries"])):
                raise OutcomeFeedbackError("unavailable outcome evidence")
            if require_identity_integrity and (
                    "recovery_note" in raw or not _retained_outcome_identities_intact(raw["entries"])):
                raise OutcomeFeedbackError("unavailable outcome identity evidence")
            return [entry for entry in raw["entries"]
                    if entry.get("receipt_id") == execution_id
                    or (expected_entry_id is not None and entry.get("entry_id") == expected_entry_id)]

    def calculator_credit_status(
        self, *, receipt: Mapping[str, Any], step: Mapping[str, Any],
        checkpoint: Mapping[str, Any], conversation_id: str,
    ) -> str:
        """Read credit for a previously validated calculator receipt, without repairing it.

        Match by receipt ID or its deterministic entry ID so a damaged identity
        cannot be mistaken for missing credit. Use the same comparison and
        entry-ID builders as ingest, rather than treating a success flag as
        evidence of a usable observation.
        """
        cap = "calculator.labor"
        execution_id = receipt["execution_id"]
        ctx = build_strategy_context(cap, step=step, conversation=checkpoint,
                                     completion_condition_met=True)
        tc = ctx["task_class"]
        ck = ctx["comparison_key"]
        entry_id = _entry_id(execution_id, cap, tc, True, comparison_key=ck)
        entries = self.read_receipt_entries(execution_id, expected_entry_id=entry_id)
        if not entries:
            return "pending"
        if len(entries) != 1 or ctx.get("context_complete") is not True:
            return "unavailable"

        return "recorded" if self.calculator_credit_matches(
            entries[0], receipt=receipt, step=step, checkpoint=checkpoint,
            conversation_id=conversation_id) else "unavailable"

    @staticmethod
    def calculator_credit_matches(entry: Mapping[str, Any], *, receipt: Mapping[str, Any],
                                  step: Mapping[str, Any], checkpoint: Mapping[str, Any],
                                  conversation_id: str) -> bool:
        """Compare a single entry with the original validated calculator receipt."""
        cap = "calculator.labor"
        execution_id = receipt["execution_id"]
        ctx = build_strategy_context(cap, step=step, conversation=checkpoint,
                                     completion_condition_met=True)
        tc, ck = ctx["task_class"], ctx["comparison_key"]
        entry_id = _entry_id(execution_id, cap, tc, True, comparison_key=ck)
        if ctx.get("context_complete") is not True:
            return False
        strategy = {key: ctx[key] for key in (
            "required_output_type", "input_structure", "verification_mode",
            "completion_condition", "completion_condition_met", "context_complete",
        )}
        outcome = receipt.get("outcome")
        recovery = outcome.get("recovery") if isinstance(outcome, Mapping) else None
        # The existing calculator ingest supplies this evaluation category on
        # verified success. Keep its existing normalization (including legacy
        # classification); do not change ranking or stored history.
        category = "verified_success"
        expected = {
            "entry_id": entry_id, "receipt_id": execution_id, "capability": cap,
            "task_class": tc, "comparison_key": ck, "strategy_context": strategy,
            "task_instance_id": conversation_id, "success": True,
            "verification_status": "verified", "failure_category": category,
            "failure_class": normalize_failure_class(category),
            "counts_toward_reliability": True,
            "recovery": recovery[:80] if isinstance(recovery, str) else None,
            "provenance": "host_verified_receipt", "host_execution_path": True,
        }
        if any(key not in entry or (entry[key] is not value if isinstance(value, bool)
                                   else entry[key] != value)
               for key, value in expected.items()):
            return False
        stored_ctx = entry["strategy_context"]
        if (stored_ctx["context_complete"] is not True
                or stored_ctx["completion_condition_met"] is not True):
            return False
        if "duration_ms" not in entry or "created_utc" not in entry:
            return False
        duration = entry["duration_ms"]
        if duration is not None and (type(duration) is not int or not 0 <= duration <= 3_600_000):
            return False
        try:
            created = datetime.fromisoformat(entry["created_utc"].replace("Z", "+00:00"))
            if created.tzinfo is None or created.utcoffset() != timezone.utc.utcoffset(created):
                return False
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False
        return True

    def export_store(self) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            return {
                "schema": store.get("schema"),
                "updated_utc": store.get("updated_utc"),
                "entry_count": len(store.get("entries") or []),
                "min_attempts_for_reliability": self.min_attempts,
                "min_task_instances_for_reliability": self.min_task_instances,
                "authorization_note": store.get("authorization_note"),
                "entries": list(store.get("entries") or [])[:MAX_ENTRIES],
                "authorization_granted": False,
            }

    def _build_receipt_entry(
        self,
        receipt: Mapping[str, Any],
        *,
        step: Optional[Mapping[str, Any]] = None,
        evaluation: Optional[Mapping[str, Any]] = None,
        conversation_id: Optional[str] = None,
        duration_ms: Optional[int] = None,
        task_class: Optional[str] = None,
        strategy_context: Optional[Mapping[str, Any]] = None,
        conversation: Optional[Mapping[str, Any]] = None,
        require_host_path: bool = False,
    ) -> Dict[str, Any]:
        """Build the existing host-credit row without writing storage."""
        if not isinstance(receipt, Mapping):
            raise OutcomeFeedbackError("receipt must be an object")
        # Absolute rejection of authority claims in untrusted payloads.
        for banned in (
            "authorization_granted",
            "authorization_inherited",
            "token",
            "password",
            "credential",
            "api_key",
        ):
            if banned in receipt and receipt.get(banned) not in (None, False, "none"):
                raise OutcomeFeedbackError(
                    f"receipt must not carry authority or secret field: {banned}"
                )

        receipt_id = receipt.get("execution_id") or receipt.get("receipt_id")
        if not isinstance(receipt_id, str) or not _EXEC_ID_RE.fullmatch(receipt_id):
            raise OutcomeFeedbackError("host receipt requires valid execution_id")

        # External/API ingest must prove the receipt came from a host execution path.
        if require_host_path and receipt.get("host_execution_path") is not True:
            raise OutcomeFeedbackError(
                "external ingest requires host_execution_path provenance"
            )

        capability = receipt.get("capability")
        if not isinstance(capability, str) and isinstance(step, Mapping):
            capability = step.get("capability")
        if not isinstance(capability, str) or not _CAP_RE.fullmatch(capability):
            raise OutcomeFeedbackError("capability identifier required")

        # Only host-verified success or host-recorded failure may be stored.
        verified = receipt.get("verified") is True
        outcome = receipt.get("outcome") if isinstance(receipt.get("outcome"), dict) else {}
        success_flag = outcome.get("success")
        if success_flag is None:
            success_flag = verified
        # Model cannot assert success without verified=True on the receipt.
        if success_flag is True and verified is not True:
            raise OutcomeFeedbackError(
                "success claims require host verified=True on the receipt"
            )
        if outcome.get("provenance") == "model_claim":
            raise OutcomeFeedbackError("model-generated outcome claims are rejected")
        # Successful task learning requires completion evaluation when a condition exists.
        completion_met = None
        if isinstance(evaluation, Mapping) and "met" in evaluation:
            completion_met = bool(evaluation.get("met"))
        if success_flag is True and completion_met is False:
            raise OutcomeFeedbackError(
                "verified tool success with unmet completion condition cannot count as strategy success"
            )

        failure_category = None
        if isinstance(step, Mapping):
            failure_category = step.get("last_failure_category")
        if failure_category is None and isinstance(evaluation, Mapping):
            failure_category = evaluation.get("category")
        if failure_category is None:
            failure_category = outcome.get("failure_category")
        if not success_flag and not failure_category:
            failure_category = "unsuccessful_execution"

        # Environmental / auth failures should not poison strategy quality scores.
        failure_class = normalize_failure_class(
            str(failure_category) if failure_category else None
        )
        counts_toward_reliability = True
        if failure_class in {
            FAILURE_CLASS_UNAUTHORIZED,
            FAILURE_CLASS_UNAVAILABLE,
            FAILURE_CLASS_ENVIRONMENT,
        }:
            counts_toward_reliability = False

        explicit_ctx = dict(strategy_context) if isinstance(strategy_context, Mapping) else {}
        if task_class and "task_class" not in explicit_ctx:
            explicit_ctx["task_class"] = task_class
        ctx = build_strategy_context(
            capability,
            step=step,
            explicit=explicit_ctx,
            conversation=conversation,
            completion_condition_met=completion_met,
        )
        tc = str(ctx.get("task_class") or "unspecified")[:80]
        ck = str(ctx.get("comparison_key") or "")

        task_instance = None
        if isinstance(conversation_id, str) and conversation_id.strip():
            task_instance = conversation_id.strip()[:40]
        elif isinstance(receipt.get("conversation_id"), str):
            task_instance = str(receipt.get("conversation_id"))[:40]

        dur = duration_ms
        if dur is None and isinstance(receipt.get("duration_ms"), int):
            dur = receipt.get("duration_ms")
        if dur is not None:
            if not isinstance(dur, int) or dur < 0 or dur > 3_600_000:
                raise OutcomeFeedbackError("duration_ms out of bounds")

        # Preserve useful recovered output separately from the strategy that failed.
        output_success = bool(success_flag and verified and completion_met is not False)

        entry = {
            "entry_id": _entry_id(
                receipt_id, capability, tc, output_success, comparison_key=ck
            ),
            "receipt_id": receipt_id,
            "capability": capability,
            "task_class": tc,
            "comparison_key": ck,
            "strategy_context": {
                "required_output_type": ctx.get("required_output_type"),
                "input_structure": ctx.get("input_structure"),
                "verification_mode": ctx.get("verification_mode"),
                "completion_condition": ctx.get("completion_condition"),
                "completion_condition_met": completion_met,
                "context_complete": ctx.get("context_complete"),
            },
            "task_instance_id": task_instance,
            "success": output_success,
            "verification_status": "verified" if verified else "failed",
            "failure_category": str(failure_category)[:80] if failure_category else None,
            "failure_class": failure_class,
            "counts_toward_reliability": counts_toward_reliability,
            "duration_ms": dur,
            "recovery": (
                str(outcome.get("recovery"))[:80]
                if isinstance(outcome.get("recovery"), str)
                else None
            ),
            "provenance": "host_verified_receipt",
            "host_execution_path": True,
            "created_utc": _utc_now(),
        }
        if capability == "compose.synthesize":
            generation = _synthesis_generation(receipt.get("generation"), success=output_success)
            entry["strategy_success"], entry["counts_toward_reliability"] = _synthesis_credit(
                generation, success=output_success, eligible=counts_toward_reliability,
            )
            if generation is not None:
                entry["generation"] = generation

        return entry

    def ingest_receipt(
        self,
        receipt: Mapping[str, Any],
        *,
        step: Optional[Mapping[str, Any]] = None,
        evaluation: Optional[Mapping[str, Any]] = None,
        conversation_id: Optional[str] = None,
        duration_ms: Optional[int] = None,
        task_class: Optional[str] = None,
        strategy_context: Optional[Mapping[str, Any]] = None,
        conversation: Optional[Mapping[str, Any]] = None,
        require_host_path: bool = False,
    ) -> Dict[str, Any]:
        """Ingest a host execution receipt. Rejects fabricated / model-only claims."""
        entry = self._build_receipt_entry(
            receipt, step=step, evaluation=evaluation, conversation_id=conversation_id,
            duration_ms=duration_ms, task_class=task_class, strategy_context=strategy_context,
            conversation=conversation, require_host_path=require_host_path)
        receipt_id, capability = entry["receipt_id"], entry["capability"]

        with self._lock:
            store = self._load()
            entries = [
                e for e in (store.get("entries") or []) if isinstance(e, dict)
            ]
            # Idempotent: same receipt_id + capability + task_class + success.
            for existing in entries:
                if existing.get("entry_id") == entry["entry_id"]:
                    return {
                        "ingested": False,
                        "idempotent": True,
                        "entry": existing,
                        "authorization_granted": False,
                    }
                # Conflicting record for same receipt_id with different success.
                if (
                    existing.get("receipt_id") == receipt_id
                    and existing.get("capability") == capability
                    and existing.get("success") != entry["success"]
                ):
                    raise OutcomeFeedbackError(
                        "conflicting outcome for the same receipt_id"
                    )
            entries.append(entry)
            if len(entries) > MAX_ENTRIES:
                entries = entries[-MAX_ENTRIES:]
            store["entries"] = entries
            self._write_store(store)
            return {
                "ingested": True,
                "idempotent": False,
                "entry": entry,
                "authorization_granted": False,
            }

    def _read_synthesis_credit_store(self, path):
        raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_outcome_pairs)
        # Also reject overflow-to-infinity and nested nonfinite constants.
        _outcome_digest(raw)
        if (type(raw) is not dict or set(raw) != {
                "schema", "created_utc", "updated_utc", "min_attempts_for_reliability",
                "min_task_instances_for_reliability", "entries", "authorization_note"}
                or raw["schema"] != SCHEMA
                or raw["authorization_note"] !=
                    "Outcome feedback never grants tool authorization or activates capabilities."
                or any(type(raw[k]) is not int or raw[k] < 1 for k in
                       ("min_attempts_for_reliability", "min_task_instances_for_reliability"))
                or not _retained_outcome_identities_intact(raw["entries"])
                or len({e["entry_id"] for e in raw["entries"]}) != len(raw["entries"])
                or _outcome_utc(raw["updated_utc"]) < _outcome_utc(raw["created_utc"])):
            raise OutcomeFeedbackError("unavailable outcome evidence")
        # Rows may legitimately have incomplete comparison context, but
        # never silently accept structurally damaged retained identities.
        identities = Counter(key for row in raw["entries"]
                             for key in _ordinary_observation_identity_keys(row))
        receipt_counts = Counter(row["receipt_id"] for row in raw["entries"])
        outcomes = {}
        for row in raw["entries"]:
            key = (row["receipt_id"], row["capability"])
            # The writer permits distinct ordinary scopes, but never conflicting
            # success for one receipt/capability. Synthesis identity is stricter.
            if (any(identities[k] != 1 for k in _ordinary_observation_identity_keys(row))
                    or key in outcomes and outcomes[key] is not row["success"]
                    or row["capability"] == "compose.synthesize"
                    and receipt_counts[row["receipt_id"]] != 1
                    or not self._valid_recovery_observation(row)):
                raise OutcomeFeedbackError("unavailable outcome row evidence")
            outcomes[key] = row["success"]
            if not _outcome_utc(raw["created_utc"]) <= _outcome_utc(row["created_utc"]) <= _outcome_utc(raw["updated_utc"]):
                raise OutcomeFeedbackError("unavailable outcome chronology")
        return raw

    def _build_synthesis_credit_entry(self, receipt, step, conversation, conversation_id):
        cap = "compose.synthesize"
        if (receipt.get("capability") != cap or receipt.get("verified") is not True
                or receipt.get("generation") is None
                or receipt.get("outcome", {}).get("success") is not True):
            raise OutcomeFeedbackError("unavailable synthesis receipt")
        ctx = build_strategy_context(cap, step=step, conversation=conversation,
                                     completion_condition_met=True)
        enriched = {**receipt, "host_execution_path": True,
                    "outcome": {**receipt["outcome"], "task_class": ctx["task_class"]}}
        entry = self._build_receipt_entry(
            enriched, step=step, evaluation={"met": True, "category": "verified_success"},
            conversation_id=conversation_id, conversation=conversation,
            strategy_context=ctx, require_host_path=True)
        if entry["success"] is not True or entry["strategy_context"]["context_complete"] is not True:
            raise OutcomeFeedbackError("unavailable synthesis context")
        return entry

    def capture_synthesis_feedback_proof(self, *, receipt, step, conversation, conversation_id):
        """Capture bounded writer evidence before committing the verified journal.

        No outcome writes or repair. An empty/unavailable original history
        cannot distinguish a foreign database, so it grants no recovery proof.
        """
        try:
            entry = self._build_synthesis_credit_entry(receipt, step, conversation, conversation_id)
            with self._lock:
                path = _admit_outcome_destination(self.path)
                raw = self._read_synthesis_credit_store(path)
                if not raw["entries"] or path.with_suffix(path.suffix + ".tmp").exists():
                    return None
                if any(e["receipt_id"] == entry["receipt_id"] for e in raw["entries"]):
                    return None
                return {"credit_sha256": _synthesis_credit_digest(receipt, entry, conversation),
                        "prefix_count": len(raw["entries"]),
                        "prefix_sha256": _outcome_prefix_digest(path, raw, len(raw["entries"])),
                        "observed_updated_utc": raw["updated_utc"]}
        except Exception:
            # Best-effort feedback must not prevent the authorized draft commit.
            return None

    @staticmethod
    def _synthesis_proof_matches(proof, path, raw, receipt, entry, conversation, *, previous=None):
        try:
            if (type(proof) is not dict or set(proof) != {
                    "credit_sha256", "prefix_count", "prefix_sha256", "observed_updated_utc"}
                    or type(proof["prefix_count"]) is not int
                    or not 0 < proof["prefix_count"] <= len(raw["entries"])
                    or proof["credit_sha256"] != _synthesis_credit_digest(receipt, entry, conversation)
                    or proof["prefix_sha256"] != _outcome_prefix_digest(path, raw, proof["prefix_count"])):
                return False
            count = proof["prefix_count"]
            prefix = raw["entries"][:count]
            observed = _outcome_utc(proof["observed_updated_utc"])
            # Capture occurs after every row in the original prefix was written
            # and before the target credit exists. A future or pre-prefix
            # timestamp is impossible even with a matching credit digest.
            if (not _outcome_utc(raw["created_utc"]) <= observed <= _outcome_utc(raw["updated_utc"])
                    or any(_outcome_utc(row["created_utc"]) > observed
                           or row["receipt_id"] == entry["receipt_id"]
                           or row["entry_id"] == entry["entry_id"] for row in prefix)):
                return False
            # If a full capture snapshot is still available, its writer's
            # observed timestamp must agree exactly, not just be plausible.
            for snapshot in (raw, previous):
                if (snapshot is not None and len(snapshot["entries"]) == count
                        and proof["prefix_sha256"] == _outcome_prefix_digest(path, snapshot, count)
                        and proof["observed_updated_utc"] != snapshot["updated_utc"]):
                    return False
            # Retained target credit must have been created after capture.
            if any((row["receipt_id"] == entry["receipt_id"] or row["entry_id"] == entry["entry_id"])
                   and _outcome_utc(row["created_utc"]) < observed
                   for row in raw["entries"][count:]):
                return False
            return True
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            return False

    def reconcile_committed_synthesis_credit(
        self, *, receipt: Mapping[str, Any], step: Mapping[str, Any],
        conversation: Mapping[str, Any], conversation_id: str,
        journal_present: bool, allow_insert: bool = True, feedback_proof=None,
    ) -> tuple[str, bool]:
        """Recover only an already validated immediate committed synthesis.

        The caller holds the conversation lock. Reuse ingest's exact entry
        builder, but never invoke the ordinary mutating corruption reader or
        evict history when proving that a retained receipt is absent.
        """
        def exact(a, b):
            return json.dumps(a, sort_keys=True, allow_nan=False) == json.dumps(
                b, sort_keys=True, allow_nan=False)

        try:
            entry = self._build_synthesis_credit_entry(receipt, step, conversation, conversation_id)

            def matches(candidate):
                return (type(candidate) is dict
                        and _outcome_utc(receipt["created_utc"]) <= _outcome_utc(candidate["created_utc"])
                        and exact({k: v for k, v in candidate.items() if k != "created_utc"},
                                  {k: v for k, v in entry.items() if k != "created_utc"}))

            def matching(rows):
                return [e for e in rows if e["receipt_id"] == entry["receipt_id"]
                        or e["entry_id"] == entry["entry_id"]]

            with self._lock:
                path = _admit_outcome_destination(self.path)
                tmp = path.with_suffix(path.suffix + ".tmp")
                backup = path.with_suffix(path.suffix + ".bak")
                # The admitted writer uses exact names. A second case spelling
                # must not become an invisible alternative on POSIX or Windows.
                names = {path.name, tmp.name, backup.name}
                folded = {name.casefold() for name in names}
                if any(child.name.casefold() in folded and child.name not in names
                       for child in path.parent.iterdir()):
                    return "unavailable", False
                original = self._read_synthesis_credit_store(path)
                previous = self._read_synthesis_credit_store(backup) if backup.exists() else None
                retained = matching(original["entries"])
                if previous is not None:
                    # The writer retains the immediately previous primary.
                    # A surviving conflicting/foreign backup cannot attest
                    # absence, nor may it be promoted to manufacture identity.
                    if (not exact(_outcome_metadata(previous), _outcome_metadata(original))
                            or _outcome_utc(previous["updated_utc"]) > _outcome_utc(original["updated_utc"])
                            or not (exact(previous["entries"], original["entries"])
                                    or (original["entries"] and exact(
                                        [*previous["entries"], original["entries"][-1]][-MAX_ENTRIES:],
                                        original["entries"])))):
                        return "unavailable", False
                    prior_matches = matching(previous["entries"])
                    if prior_matches and (not retained or len(prior_matches) != 1
                                          or not matches(prior_matches[0])):
                        return "unavailable", False
                if retained:
                    # A replay with a surviving journal must prove the entire
                    # capture, even when the target credit already exists.
                    # Ordinary initial inspection may have no capture proof;
                    # a journal-free replay still verifies exact retained credit.
                    if ((feedback_proof is not None or (journal_present and allow_insert))
                            and not self._synthesis_proof_matches(
                                feedback_proof, path, original, receipt, entry, conversation,
                                previous=previous)):
                        return "unavailable", False
                    return ("recorded" if len(retained) == 1 and matches(retained[0])
                            and not tmp.exists() else "unavailable"), False
                # The original writer has a nonempty prefix. Missing prior
                # backup evidence cannot attest absence; do not recreate it.
                if (not journal_present or previous is None or len(original["entries"]) >= MAX_ENTRIES
                        or not self._synthesis_proof_matches(
                            feedback_proof, path, original, receipt, entry, conversation, previous=previous)):
                    return "unavailable", False
                if tmp.exists():
                    pending = self._read_synthesis_credit_store(tmp)
                    if (previous is None or backup.read_bytes() != path.read_bytes()
                            or len(pending["entries"]) != len(original["entries"]) + 1
                            or not matches(pending["entries"][-1])
                            or not exact(pending["entries"][:-1], original["entries"])
                            or not exact(_outcome_metadata(pending), _outcome_metadata(original))
                            or _outcome_utc(pending["updated_utc"]) < _outcome_utc(original["updated_utc"])):
                        return "unavailable", False
                    payload = pending
                else:
                    payload = {**original, "entries": [*original["entries"], entry],
                               "updated_utc": _utc_now()}
                # Both a resumed temporary write and a new entry must follow
                # the admitted capture and preserve the store's chronology.
                if (not _outcome_utc(feedback_proof["observed_updated_utc"])
                        <= _outcome_utc(payload["entries"][-1]["created_utc"])
                        <= _outcome_utc(payload["updated_utc"])
                        or _outcome_utc(payload["updated_utc"]) < _outcome_utc(original["updated_utc"])):
                    return "unavailable", False
                if not allow_insert:
                    return "pending", False
                original_bytes = path.read_bytes()
                try:
                    _atomic_write_json(path, payload)
                except Exception:
                    return "pending", False
                if (tmp.exists() or not exact(self._read_synthesis_credit_store(path), payload)
                        or not backup.is_file() or backup.read_bytes() != original_bytes):
                    return "unavailable", False
                return "recorded", True
        except Exception:
            return "unavailable", False

    @staticmethod
    def _valid_recovery_observation(entry: Mapping[str, Any]) -> bool:
        """Admit retained writer evidence, including genuine incomplete context.

        This is stronger than diagnostic scoring; a missing identity/field
        cannot prove absence of the committed synthesis receipt. Do not change
        the ordinary or comparable scoring rules.
        """
        try:
            cap, rid, tc = entry["capability"], entry["receipt_id"], entry["task_class"]
            ctx = entry["strategy_context"]
            required = {"entry_id", "receipt_id", "capability", "task_class", "comparison_key",
                        "strategy_context", "task_instance_id", "success", "verification_status",
                        "failure_category", "failure_class", "counts_toward_reliability",
                        "duration_ms", "recovery", "provenance", "host_execution_path", "created_utc"}
            optional = {"generation", "strategy_success"} if cap == "compose.synthesize" else set()
            if (not required <= set(entry) <= required | optional
                    or not _writer_string_bounds_intact(entry)
                    or not isinstance(cap, str) or not _CAP_RE.fullmatch(cap)
                    or not isinstance(rid, str) or not _EXEC_ID_RE.fullmatch(rid)
                    or not isinstance(tc, str) or not tc.strip()
                    or not isinstance(ctx, dict)
                    or set(ctx) != {"required_output_type", "input_structure", "verification_mode",
                                    "completion_condition", "completion_condition_met", "context_complete"}
                    or type(ctx["context_complete"]) is not bool
                    or any(ctx[k] is not None and
                           (not isinstance(ctx[k], str) or not ctx[k].strip()) for k in
                           ("required_output_type", "input_structure", "verification_mode"))
                    or ctx["context_complete"] is not all(bool(ctx[k]) for k in
                           ("required_output_type", "input_structure", "verification_mode"))
                    or (cap in CAPABILITY_OUTPUT_TYPES and not ctx["context_complete"])
                    or ctx["completion_condition"] is not None
                    and (not isinstance(ctx["completion_condition"], str)
                         or not ctx["completion_condition"].strip())
                    or type(entry["success"]) is not bool
                    or type(entry["counts_toward_reliability"]) is not bool
                    or entry["provenance"] != "host_verified_receipt"
                    or entry["host_execution_path"] is not True
                    or (not (not ctx["context_complete"] and entry["task_instance_id"] is None)
                        and (not isinstance(entry["task_instance_id"], str)
                             or not re.fullmatch(r"conv_[a-f0-9]{16}", entry["task_instance_id"])))):
                return False
            ck = comparison_key_for(dict(ctx, task_class=tc))
            if (entry["comparison_key"] != ck
                    or entry["entry_id"] != _entry_id(rid, cap, tc, entry["success"], comparison_key=ck)
                    or (not entry["success"] and not entry["failure_category"])
                    or (entry["duration_ms"] is not None and
                        (type(entry["duration_ms"]) is not int or not 0 <= entry["duration_ms"] <= 3_600_000))
                    or (entry["recovery"] is not None and not isinstance(entry["recovery"], str))):
                return False
            # Synthesis credit overrides ordinary reliability; validate the
            # shared ordinary relationships before deriving the separate credit.
            if cap == "compose.synthesize" and optional.intersection(entry):
                ordinary = {k: v for k, v in entry.items() if k != "counts_toward_reliability"}
                if not _ordinary_feedback_consistent(ordinary):
                    return False
                generation = _synthesis_generation(entry.get("generation"), success=entry["success"])
                if "generation" in entry and generation is None:
                    return False
                eligible = entry["failure_class"] not in {
                    FAILURE_CLASS_UNAUTHORIZED, FAILURE_CLASS_UNAVAILABLE, FAILURE_CLASS_ENVIRONMENT,
                }
                credit, eligible = _synthesis_credit(generation, success=entry["success"], eligible=eligible)
                if ("strategy_success" not in entry or entry["strategy_success"] is not credit
                        or entry["counts_toward_reliability"] is not eligible
                        or (credit and entry["recovery"] is not None)):
                    return False
            elif not _ordinary_feedback_consistent(entry):
                return False
            _outcome_utc(entry["created_utc"])
            return True
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
            return False

    def _independent_observations(
        self, entries: Sequence[Mapping[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Cap correlated retries per task instance; keep most recent observations."""
        by_instance: Dict[str, List[Dict[str, Any]]] = {}
        for e in entries:
            if not isinstance(e, dict):
                continue
            inst = e.get("task_instance_id") or f"anon:{e.get('receipt_id')}"
            by_instance.setdefault(str(inst), []).append(dict(e))
        independent: List[Dict[str, Any]] = []
        for group in by_instance.values():
            group.sort(key=lambda x: str(x.get("created_utc") or ""))
            independent.extend(group[-self.max_observations_per_instance :])
        return independent

    @staticmethod
    def _valid_comparable_observation(entry: Mapping[str, Any]) -> bool:
        """Structural eligibility for read-only explanations, not a receipt repair."""
        try:
            if not _writer_string_bounds_intact(entry):
                return False
            cap, rid, tc = entry["capability"], entry["receipt_id"], entry["task_class"]
            ctx = entry["strategy_context"]
            if (not isinstance(cap, str) or not _CAP_RE.fullmatch(cap)
                    or not isinstance(rid, str) or not _EXEC_ID_RE.fullmatch(rid)
                    or not isinstance(tc, str) or not tc.strip()
                    or not isinstance(ctx, dict) or ctx.get("context_complete") is not True
                    or any(not isinstance(ctx.get(k), str) or not ctx[k].strip()
                           for k in ("required_output_type", "input_structure", "verification_mode"))
                    or not capability_satisfies_output(cap, ctx["required_output_type"])
                    or "completion_condition" not in ctx
                    or (ctx["completion_condition"] is not None and not isinstance(ctx["completion_condition"], str))
                    or "completion_condition_met" not in ctx
                    or (ctx["completion_condition_met"] is not None and type(ctx["completion_condition_met"]) is not bool)
                    or type(entry["success"]) is not bool
                    or entry["provenance"] != "host_verified_receipt"
                    or entry["host_execution_path"] is not True
                    or not isinstance(entry["task_instance_id"], str)
                    or not re.fullmatch(r"conv_[a-f0-9]{16}", entry["task_instance_id"])):
                return False
            ck = comparison_key_for(dict(ctx, task_class=tc))
            if (entry["comparison_key"] != ck
                    or entry["entry_id"] != _entry_id(rid, cap, tc, entry["success"], comparison_key=ck)
                    or entry["verification_status"] not in ("verified", "failed")
                    or (entry["success"] and (entry["verification_status"] != "verified"
                                             or ctx["completion_condition_met"] is False))):
                return False
            category = entry["failure_category"]
            if (category is not None and (not isinstance(category, str) or not category.strip())
                    or (entry["success"] and category not in (None, "verified_success"))
                    or (not entry["success"] and not category)
                    or entry["failure_class"] != normalize_failure_class(category)):
                return False
            eligible = entry["failure_class"] not in {
                FAILURE_CLASS_UNAUTHORIZED, FAILURE_CLASS_UNAVAILABLE, FAILURE_CLASS_ENVIRONMENT,
            }
            if cap == "compose.synthesize" and ("generation" in entry or "strategy_success" in entry):
                generation = _synthesis_generation(entry.get("generation"), success=entry["success"])
                credit, eligible = _synthesis_credit(
                    generation, success=entry["success"], eligible=eligible,
                )
                if ("strategy_success" not in entry or entry["strategy_success"] is not credit
                        or (credit and entry["recovery"] is not None)):
                    return False
            if entry["counts_toward_reliability"] is not eligible:
                return False
            duration, recovery = entry["duration_ms"], entry["recovery"]
            if (duration is not None and (type(duration) is not int or not 0 <= duration <= 3_600_000)
                    or recovery is not None and not isinstance(recovery, str)):
                return False
            created = datetime.fromisoformat(entry["created_utc"].replace("Z", "+00:00"))
            return created.tzinfo is not None and created.utcoffset() == timezone.utc.utcoffset(created)
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
            return False

    def _read_explanation_entries(self) -> tuple[List[Dict[str, Any]], bool]:
        """Read the primary outcome file without invoking mutating store recovery."""
        with self._lock:
            try:
                _admit_outcome_destination(self.path)
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or raw.get("schema") != SCHEMA or not isinstance(raw.get("entries"), list):
                    return [], False
                entries = [e for e in raw["entries"] if isinstance(e, dict)]
                return entries, True
            except (OSError, ValueError, RecursionError):
                return [], False

    def stats_for(
        self,
        capability: str,
        *,
        task_class: Optional[str] = None,
        comparison_key: Optional[str] = None,
        strategy_context: Optional[Mapping[str, Any]] = None,
        read_only_history: bool = False,
        observation_validator: Any = None,
    ) -> Dict[str, Any]:
        ctx = strategy_context if isinstance(strategy_context, Mapping) else None
        ck = comparison_key
        if not ck and ctx:
            ck = ctx.get("comparison_key") or comparison_key_for(ctx)
        excluded_damaged = 0
        history_available = True
        if read_only_history:
            raw, history_available = self._read_explanation_entries()
        else:
            with self._lock:
                raw = [e for e in (self._load().get("entries") or []) if isinstance(e, dict)]
        ordinary_identity_counts = Counter()
        if not read_only_history and capability != "compose.synthesize":
            # Count against every retained row before capability, provenance,
            # context and correlation filtering. Do not pick a winner among
            # conflicting copies, even if only one would normally qualify.
            ordinary_identity_counts.update(
                key for item in raw for key in _ordinary_observation_identity_keys(item)
            )
        if read_only_history or capability == "compose.synthesize":
            receipt_counts: Dict[str, int] = {}
            entry_counts: Dict[str, int] = {}
            for item in raw:
                for field, counts in (("receipt_id", receipt_counts), ("entry_id", entry_counts)):
                    value = item.get(field)
                    if isinstance(value, str):
                        counts[value] = counts.get(value, 0) + 1

            def valid_observation(item: Mapping[str, Any]) -> bool:
                return (self._valid_comparable_observation(item)
                        and receipt_counts.get(item["receipt_id"]) == 1
                        and entry_counts.get(item["entry_id"]) == 1)

        if read_only_history:
            entries = []
            for item in raw:
                if item.get("capability") != capability:
                    continue
                if (not valid_observation(item)
                        or (observation_validator is not None and ck and item.get("comparison_key") == ck
                            and not observation_validator(item))):
                    excluded_damaged += 1
                    continue
                entries.append(item)
        else:
            entries = [
                e for e in raw if e.get("capability") == capability
                and e.get("provenance") == "host_verified_receipt"
            ]
        if ck:
            entries = [e for e in entries if e.get("comparison_key") == ck]
        elif task_class:
            # Without a comparison key, task-class alone is insufficient for measured
            # cross-capability ranking; still allow scoped diagnostics.
            entries = [e for e in entries if e.get("task_class") == task_class]
        quality = []
        recovered_output_count = 0
        unattributed_success_count = 0
        for entry in entries:
            if ordinary_identity_counts and any(
                ordinary_identity_counts[key] > 1 for key in _ordinary_observation_identity_keys(entry)
            ):
                # Scoring only: keep raw diagnostics and durable rows intact.
                continue
            if (not read_only_history and capability != "compose.synthesize"
                    and (not _writer_string_bounds_intact(entry)
                         or not _ordinary_feedback_consistent(entry))):
                # Reject impossible writer lengths/relationships before the
                # correlation cap. Count duplicate identities first and keep
                # raw diagnostics; never rewrite the retained evidence.
                continue
            eligible = entry.get("counts_toward_reliability") is not False
            strategy_success = entry.get("success")
            if capability == "compose.synthesize":
                # Both ranking paths require the same provenance. Old successes
                # remain visible even though their origin cannot be recovered.
                if entry.get("generation") is None or (
                    not read_only_history and not valid_observation(entry)
                ):
                    unattributed_success_count += int(entry.get("success") is True)
                    continue
                strategy_success = entry["success"] and entry["generation"]["source"] == "local_model"
                if entry["success"] and not strategy_success:
                    recovered_output_count += 1
            if eligible:
                # This is a scoring view only. Historical output receipts remain
                # unchanged, including recovered success and unknown provenance.
                quality.append({**entry, "strategy_success": strategy_success})
        quality = self._independent_observations(quality)
        successes = [e for e in quality if e.get("strategy_success") is True]
        failures = [e for e in quality if e.get("strategy_success") is not True]
        instances = {
            e.get("task_instance_id")
            for e in quality
            if isinstance(e.get("task_instance_id"), str) and e.get("task_instance_id")
        }
        durations = [
            int(e["duration_ms"])
            for e in quality
            if isinstance(e.get("duration_ms"), int)
        ]
        sample_size = len(quality)
        context_ok = bool(ck) and (
            not ctx or ctx.get("context_complete") is not False
        )
        evidence_sufficient = bool(
            context_ok
            and sample_size >= self.min_attempts
            and len(instances) >= self.min_task_instances
        )
        return {
            "capability": capability,
            "task_class": (ctx or {}).get("task_class") or task_class or "any",
            "comparison_key": ck,
            "sample_size": sample_size,
            "raw_entry_count": len(entries),
            "recovered_output_count": recovered_output_count,
            "unattributed_success_count": unattributed_success_count,
            "verified_success_count": len(successes),
            "failure_count": len(failures),
            "task_instance_count": len(instances),
            "evidence_sufficient": evidence_sufficient,
            "reliability": ("measured" if evidence_sufficient else "unknown"),
            "observed_success_rate_numerator": (
                len(successes) if evidence_sufficient else None
            ),
            "observed_success_rate_denominator": (
                sample_size if evidence_sufficient else None
            ),
            "mean_duration_ms": (
                int(sum(durations) / len(durations)) if durations else None
            ),
            "failure_class_counts": _count_failure_classes(failures),
            "min_attempts_required": self.min_attempts,
            "min_task_instances_required": self.min_task_instances,
            "max_observations_per_instance": self.max_observations_per_instance,
            **({"history_available": history_available, "excluded_damaged_entries": excluded_damaged}
               if read_only_history else {}),
            "authorization_granted": False,
        }

    def rank_capabilities(
        self,
        candidates: Sequence[Any],
        *,
        available_capabilities: Optional[Sequence[Any]] = None,
        task_class: Optional[str] = None,
        permitted: Optional[Sequence[str]] = None,
        strategy_context: Optional[Mapping[str, Any]] = None,
        read_only_history: bool = False,
        observation_validator: Any = None,
    ) -> List[Dict[str, Any]]:
        """Rank only comparable alternatives for a required outcome family."""
        from project_guardian.capability_composition import (
            capability_selection_metadata,
            list_composable_capabilities,
        )

        def _names(seq: Optional[Sequence[Any]]) -> set:
            names: set = set()
            if not seq:
                return names
            for item in seq:
                if isinstance(item, str):
                    names.add(item)
                elif isinstance(item, Mapping) and isinstance(item.get("capability"), str):
                    names.add(item["capability"])
            return names

        available = _names(available_capabilities) or {
            c["capability"] for c in list_composable_capabilities()
        }
        allowed = _names(permitted) if permitted is not None else None

        req_ctx = None
        if isinstance(strategy_context, Mapping) and strategy_context:
            req_ctx = {
                "task_class": strategy_context.get("task_class") or task_class,
                "required_output_type": strategy_context.get("required_output_type"),
                "input_structure": strategy_context.get("input_structure"),
                "verification_mode": strategy_context.get("verification_mode"),
                "completion_condition": strategy_context.get("completion_condition"),
            }
            req_ctx["comparison_key"] = comparison_key_for(req_ctx)
            req_ctx["context_complete"] = bool(
                req_ctx.get("required_output_type")
                and req_ctx.get("input_structure")
                and req_ctx.get("verification_mode")
                and req_ctx.get("task_class")
            )

        context_complete = bool(req_ctx and req_ctx.get("context_complete"))
        required_output = (req_ctx or {}).get("required_output_type")

        ranked: List[Dict[str, Any]] = []
        skipped_noncomparable: List[str] = []
        for raw in candidates:
            if isinstance(raw, str):
                cap = raw
                extra: Dict[str, Any] = {}
            elif isinstance(raw, Mapping):
                cap = raw.get("capability")
                extra = dict(raw)
            else:
                continue
            if not isinstance(cap, str):
                continue
            if allowed is not None and cap not in allowed:
                continue
            if cap not in available:
                continue
            meta = capability_selection_metadata(cap)
            if not meta.get("available"):
                continue

            # When a required outcome is specified, exclude non-applicable capabilities
            # from historical competition entirely.
            if required_output and not capability_satisfies_output(cap, required_output):
                skipped_noncomparable.append(cap)
                continue

            cap_ctx = build_strategy_context(
                cap,
                explicit={
                    **(req_ctx or {}),
                    "task_class": (req_ctx or {}).get("task_class") or task_class,
                    "required_output_type": required_output
                    or (req_ctx or {}).get("required_output_type"),
                },
            )
            comparable = True
            if context_complete:
                comparable = contexts_comparable(req_ctx or {}, cap_ctx)
            else:
                # Incomplete request context → suitability only.
                comparable = False

            stats = self.stats_for(
                cap,
                task_class=(req_ctx or {}).get("task_class") or task_class,
                comparison_key=cap_ctx.get("comparison_key") if comparable else None,
                strategy_context=cap_ctx if comparable else None,
                read_only_history=read_only_history,
                observation_validator=observation_validator,
            )
            # If contexts aren't comparable, force unknown reliability.
            if not comparable:
                stats = dict(stats)
                stats["evidence_sufficient"] = False
                stats["reliability"] = "unknown"
                stats["observed_success_rate_numerator"] = None
                stats["observed_success_rate_denominator"] = None

            suitability = 0
            if meta.get("prefers_deterministic"):
                suitability += 5
            if meta.get("verification_potential") == "high":
                suitability += 3
            elif meta.get("verification_potential") == "medium":
                suitability += 1

            history_bonus = 0
            rationale_parts = [
                "available and permitted",
                f"suitability_score={suitability}",
            ]
            if not context_complete:
                rationale_parts.append(
                    "strategy context incomplete; reliability unknown"
                )
            elif not comparable:
                rationale_parts.append(
                    "not comparable to requested outcome family; history ignored"
                )
            elif stats["evidence_sufficient"]:
                num = int(stats["observed_success_rate_numerator"] or 0)
                den = int(stats["observed_success_rate_denominator"] or 1)
                history_bonus = (num * 100) // den
                rationale_parts.append(
                    f"measured comparable history {num}/{den} across "
                    f"{stats['task_instance_count']} task instances "
                    f"(key={stats.get('comparison_key')})"
                )
            else:
                rationale_parts.append(
                    "reliability unknown "
                    f"(need {stats['min_attempts_required']} independent attempts across "
                    f"{stats['min_task_instances_required']} task instances; "
                    f"have {stats['sample_size']}/{stats['task_instance_count']})"
                )
                if meta.get("prefers_deterministic"):
                    rationale_parts.append("prefer deterministic until measured")

            if read_only_history:
                if not stats.get("history_available"):
                    rationale_parts.append("stored history unavailable; no observations claimed")
                elif stats.get("excluded_damaged_entries"):
                    rationale_parts.append(
                        f"excluded {stats['excluded_damaged_entries']} damaged/conflicting capability entries"
                    )

            latency_note = "unknown"
            if stats.get("mean_duration_ms") is not None:
                latency_note = f"mean_duration_ms={stats['mean_duration_ms']}"
                if stats["evidence_sufficient"] and comparable:
                    history_bonus += max(
                        0, 20 - min(20, int(stats["mean_duration_ms"]) // 500)
                    )

            total = suitability * 10 + (
                history_bonus if stats["evidence_sufficient"] and comparable else 0
            )
            ranked.append(
                {
                    "capability": cap,
                    "expected_outcome": str(extra.get("expected_outcome") or "")[:400],
                    "notes": str(extra.get("notes") or "")[:200],
                    "depends_on": [
                        d
                        for d in (extra.get("depends_on") or [])
                        if isinstance(d, int) and d >= 0
                    ][:8],
                    "selection": meta,
                    "stats": stats,
                    "strategy_context": {
                        "required_output_type": cap_ctx.get("required_output_type"),
                        "input_structure": cap_ctx.get("input_structure"),
                        "verification_mode": cap_ctx.get("verification_mode"),
                        "task_class": cap_ctx.get("task_class"),
                        "comparison_key": cap_ctx.get("comparison_key"),
                        "context_complete": cap_ctx.get("context_complete"),
                        "comparable_to_request": comparable and context_complete,
                    },
                    "usefulness_score": total,
                    "suitability_score": suitability,
                    "history_bonus": (
                        history_bonus if stats["evidence_sufficient"] and comparable else 0
                    ),
                    "reliability": stats["reliability"],
                    "evidence_sufficient": bool(
                        stats["evidence_sufficient"] and comparable
                    ),
                    "recommendation_basis": (
                        "measured_history"
                        if stats["evidence_sufficient"] and comparable
                        else "current_suitability"
                    ),
                    "rationale": "; ".join(rationale_parts),
                    "latency_note": latency_note,
                    "skipped_noncomparable_capabilities": skipped_noncomparable[:12],
                    "authorization_granted": False,
                }
            )
        ranked.sort(
            key=lambda c: (
                -int(c["usefulness_score"]),
                -int(c["suitability_score"]),
                c["capability"],
            )
        )
        return ranked


def _count_failure_classes(failures: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for e in failures:
        key = str(e.get("failure_class") or "unsuccessful_execution")
        counts[key] = counts.get(key, 0) + 1
    return counts


def _infer_task_class(capability: Optional[str], step: Mapping[str, Any]) -> str:
    cap = str(capability or "")
    desc = str(step.get("description") or "").lower()
    if "extract_records" in cap or "table" in desc or "inventory" in desc:
        return "structured_table_extraction"
    if "extract_fields" in cap:
        return "structured_field_extraction"
    if "documents.search" in cap:
        return "authorized_document_retrieval"
    if "aggregate" in cap or "calculator" in cap:
        return "deterministic_calculation"
    if "synthesize" in cap or "draft" in cap:
        return "grounded_synthesis"
    return "general_composition"


def ingest_host_step_outcome(
    store: OutcomeFeedbackStore,
    *,
    receipt: Mapping[str, Any],
    step: Optional[Mapping[str, Any]] = None,
    conversation_id: Optional[str] = None,
    duration_ms: Optional[int] = None,
    evaluation: Optional[Mapping[str, Any]] = None,
    strategy_context: Optional[Mapping[str, Any]] = None,
    conversation: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Convenience wrapper used by ConversationStore; never raises into callers."""
    try:
        # Mark as originating from the trusted execute path.
        enriched = dict(receipt)
        enriched["host_execution_path"] = True
        return store.ingest_receipt(
            enriched,
            step=step,
            conversation_id=conversation_id,
            duration_ms=duration_ms,
            evaluation=evaluation,
            strategy_context=strategy_context,
            conversation=conversation,
            require_host_path=False,
        )
    except OutcomeFeedbackError as exc:
        return {
            "ingested": False,
            "error": str(exc)[:200],
            "authorization_granted": False,
        }
