# project_guardian/restricted_runtime_adapter.py
# Authenticated in-process API for the existing restricted runtime.
# Persists fact evidence through MemoryCore. Does not open a socket,
# start a second backend, or call model providers.

from __future__ import annotations

import hashlib
import hmac
import os
import re
import threading
import uuid
from dataclasses import dataclass
from contextlib import contextmanager
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from project_guardian.memory import MemoryCore
from project_guardian.memory_paths import MEMORY_FILEPATH_KEY

API_PREFIX = "/api/restricted/v1"
FACT_CATEGORY = "restricted_fact"
FACT_KIND = "restricted_fact"
FACT_PRIORITY = 0.95
SEMANTIC_LINKS_FIELD = "approved_semantic_links_v1"
_MAX_SEMANTIC_LINKS = 8
_MAX_SEMANTIC_ALIASES = 8
_SEMANTIC_CONCEPT_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
_SEMANTIC_ALIAS_RE = re.compile(r"^[a-z0-9]+(?: [a-z0-9]+){0,3}$")
MEMORY_MODULE = "project_guardian.memory.MemoryCore"

_FACT_ID_RE = re.compile(r"^fact_[a-f0-9]{16}$")
_IDENTITY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_STATEMENT_MIN = 12
_STATEMENT_MAX = 2000
_RETRIEVE_MIN_SCORE = 0.5

# Content words only. Retrieval is local overlap, not an embedding model.
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "belong",
        "belongs",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "her",
        "his",
        "how",
        "in",
        "is",
        "it",
        "its",
        "named",
        "of",
        "on",
        "or",
        "our",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "whose",
        "why",
        "with",
    }
)

# These operations stay refused after a valid identity check.
# The adapter never activates autonomy, submits unrestricted tasks,
# or writes credentials, including when a principal lists them.
HARD_DENY_ROUTES = frozenset(
    {
        ("POST", f"{API_PREFIX}/autonomy/activate"),
        ("POST", f"{API_PREFIX}/tasks/unrestricted"),
        ("POST", f"{API_PREFIX}/credentials"),
        ("PUT", f"{API_PREFIX}/credentials"),
        ("PATCH", f"{API_PREFIX}/credentials"),
    }
)

OPERATOR_FACT_PERMISSIONS = frozenset(
    {
        "facts.save",
        "facts.retrieve",
        "facts.correct",
        "facts.history",
        "runtime.inspect",
    }
)


@dataclass(frozen=True)
class LocalPrincipal:
    """Known local caller. The token is compared in-process and never stored."""

    identity: str
    token: str
    permissions: frozenset


@dataclass(frozen=True)
class AdapterResponse:
    status: int
    body: Dict[str, Any]


def memory_store_identity(memory: MemoryCore) -> Dict[str, str]:
    """Identity of the durable store. Callers must keep this path and module."""
    return {
        "module": MEMORY_MODULE,
        "filepath": os.path.abspath(memory.filepath),
        "canonical_config_key": MEMORY_FILEPATH_KEY,
        "resolver": "project_guardian.memory_paths.resolve_memory_paths",
    }


def _token_matches(presented: str, expected: str) -> bool:
    presented_digest = hashlib.sha256(presented.encode("utf-8")).digest()
    expected_digest = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(presented_digest, expected_digest)


def _header_map(headers: Optional[Mapping[str, str]]) -> Dict[str, str]:
    mapped: Dict[str, str] = {}
    for key, value in (headers or {}).items():
        if key is None:
            continue
        mapped[str(key).strip().lower()] = "" if value is None else str(value)
    return mapped


def _content_tokens(text: str) -> List[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [word for word in words if word not in _STOPWORDS and len(word) > 1]


def fact_query_admission(query: Any) -> Tuple[List[str], Optional[str]]:
    """Pure admission for restricted retrieval; no local-model length/token rule."""
    if not isinstance(query, str) or not query.strip():
        return [], "query must be a non-empty string"
    tokens = _content_tokens(query)
    return (tokens, None) if tokens else ([], "query has no content words")


def _clean_statement(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("statement must be a string")
    statement = value.strip()
    if "\x00" in statement:
        raise ValueError("statement contains a null character")
    if len(statement) < _STATEMENT_MIN:
        raise ValueError(f"statement must be at least {_STATEMENT_MIN} characters")
    if len(statement) > _STATEMENT_MAX:
        raise ValueError(f"statement must be at most {_STATEMENT_MAX} characters")
    return statement


def _normalized_concept(value: Any) -> str:
    if type(value) is not str:
        raise ValueError("semantic concept must be a string")
    concept = value.strip().casefold()
    if concept.startswith("#"):
        concept = concept[1:]
    if not _SEMANTIC_CONCEPT_RE.fullmatch(concept):
        raise ValueError("invalid semantic concept")
    return concept


def _normalized_alias(value: Any) -> str:
    if type(value) is not str:
        raise ValueError("semantic alias must be a string")
    alias = " ".join(re.findall(r"[a-z0-9]+", value.casefold()))
    if (not alias or len(alias) > 56
            or not _SEMANTIC_ALIAS_RE.fullmatch(alias)
            or alias in _STOPWORDS):
        raise ValueError("invalid semantic alias")
    return alias


def _normalized_project(value: Any) -> Optional[str]:
    if value is None:
        return None
    project = _normalized_concept(value)
    # Unlike concept labels, project identities cannot contain empty parts.
    # Existing persisted malformed links are rejected by read-time revalidation.
    if project.startswith("fact_") or not _PROJECT_ID_RE.fullmatch(project):
        raise ValueError("invalid project identity")
    return project


def _prepare_semantic_links(
    source: Any, *, fact_id: str, revision: int, statement: str, actor: str
) -> List[Dict[str, Any]]:
    """Bind explicit authenticated tag decisions to this exact fact event."""
    if type(source) is not list or len(source) > _MAX_SEMANTIC_LINKS:
        raise ValueError("semantic links must be a bounded list")
    if not _FACT_ID_RE.fullmatch(fact_id) or type(revision) is not int or revision < 1:
        raise ValueError("invalid semantic source identity")
    if type(statement) is not str or not actor or not _IDENTITY_RE.fullmatch(actor):
        raise ValueError("invalid semantic approval provenance")
    seen = set()
    result = []
    for raw in source:
        if type(raw) is not dict or set(raw) not in (
            {"concept", "aliases", "state"},
            {"concept", "aliases", "state", "project_id"},
        ):
            raise ValueError("invalid semantic link fields")
        concept = _normalized_concept(raw["concept"])
        state = raw["state"]
        if type(state) is not str or state not in ("selected_existing", "candidate_proposed"):
            raise ValueError("invalid semantic link state")
        aliases = raw["aliases"]
        if (type(aliases) is not list or not 1 <= len(aliases) <= _MAX_SEMANTIC_ALIASES):
            raise ValueError("semantic aliases must be a bounded nonempty list")
        clean_aliases = sorted({_normalized_alias(word) for word in aliases})
        if len(clean_aliases) != len(aliases):
            raise ValueError("duplicate semantic alias")
        project_id = _normalized_project(raw.get("project_id"))
        key = (concept, project_id)
        if key in seen:
            raise ValueError("duplicate semantic concept/project link")
        seen.add(key)
        result.append({
            "concept": concept,
            "aliases": clean_aliases,
            "state": state,
            "project_id": project_id,
            "fact_id": fact_id,
            "revision": revision,
            "source_sha256": hashlib.sha256(statement.encode("utf-8")).hexdigest(),
            "approving_actor": actor,
            "method": "authenticated_operator",
            "rule_version": "restricted-fact-tags-v1",
            "confidence": 1.0,
        })
    return result


def validated_approved_semantic_links(
    source: Any, *, fact_id: str, revision: int, statement: str, actor: str
) -> List[Dict[str, Any]]:
    """Reject malformed/stale/forged associations; never promote candidates."""
    if type(source) is not list or len(source) > _MAX_SEMANTIC_LINKS:
        return []
    required = {
        "concept", "aliases", "state", "project_id", "fact_id", "revision",
        "source_sha256", "approving_actor", "method", "rule_version", "confidence",
    }
    if any(type(item) is not dict or set(item) != required for item in source):
        return []
    if any(
        type(item["revision"]) is not int
        or type(item["confidence"]) is not float
        or type(item["source_sha256"]) is not str
        or type(item["fact_id"]) is not str
        or type(item["approving_actor"]) is not str
        or type(item["method"]) is not str
        or type(item["rule_version"]) is not str
        for item in source
    ):
        return []
    try:
        originals = [
            {key: item[key] for key in ("concept", "aliases", "state", "project_id")}
            for item in source
        ]
        expected = _prepare_semantic_links(
            originals, fact_id=fact_id, revision=revision,
            statement=statement, actor=actor,
        )
    except (ValueError, TypeError):
        return []
    # The persisted exact format and server-minted binding must both agree.
    if source != expected:
        return []
    return [dict(item) for item in source if item["state"] == "selected_existing"]


def _approved_association_keys(links: Sequence[Mapping[str, Any]]) -> frozenset:
    """Compare normalized effective approvals, not ordering or event provenance."""
    return frozenset(
        (link["concept"], link["project_id"], alias)
        for link in links if link["state"] == "selected_existing"
        for alias in link["aliases"]
    )


class RestrictedRuntimeAdapter:
    """
    Local API adapter over one existing MemoryCore.

    ``handle`` is the contract a later dashboard worker calls. It does not
    bind a port. Pass the runtime's MemoryCore, or the same resolved
    ``memory_filepath`` that runtime already uses.
    """

    def __init__(
        self,
        principals: Sequence[LocalPrincipal],
        memory: Optional[MemoryCore] = None,
        memory_filepath: Optional[str] = None,
    ) -> None:
        if memory is None and not memory_filepath:
            raise ValueError("memory or memory_filepath is required")
        if not principals:
            raise ValueError("at least one local principal is required")
        seen = set()
        normalized: Dict[str, LocalPrincipal] = {}
        for principal in principals:
            identity = principal.identity.strip()
            if not _IDENTITY_RE.match(identity):
                raise ValueError(f"invalid principal identity: {principal.identity!r}")
            if not principal.token:
                raise ValueError(f"principal {identity} is missing a token")
            if identity in seen:
                raise ValueError(f"duplicate principal identity: {identity}")
            seen.add(identity)
            normalized[identity] = LocalPrincipal(
                identity=identity,
                token=principal.token,
                permissions=frozenset(principal.permissions),
            )
        self._principals = normalized
        self._lock = threading.Lock()
        if memory is not None:
            self.memory = memory
        else:
            self.memory = MemoryCore(
                filepath=str(memory_filepath),
                timeline_memory=None,
                enable_timeline_logging=False,
                enable_vector_search=False,
            )

    def store_identity(self) -> Dict[str, str]:
        return memory_store_identity(self.memory)

    def current_fact_snapshots(self, *, verify_primary: bool = False) -> List[Dict[str, Any]]:
        """Read-only current rows; verified mode observes detached primary bytes.

        Verified mode does not reload the writer or change its generation
        receipt. Absence/unavailability remain distinct through exceptions.
        """
        with self._lock:
            records = None
            if verify_primary:
                entries, _digest = self.memory.verified_primary_snapshot()
                records = self._fact_records(entries)
            return self._snapshot_fact_rows(records)

    @contextmanager
    def verified_fact_snapshot_guard(self, *, include_entries=False, strict_json=False):
        """Read current fact rows and optionally the same guarded primary entries."""
        guard = (self.memory.verified_primary_guard(strict_json=True)
                 if strict_json else self.memory.verified_primary_guard())
        with self._lock, guard as (entries, _digest):
            rows = self._snapshot_fact_rows(self._fact_records(entries))
            yield (rows, entries) if include_entries else rows

    def _snapshot_fact_rows(self, records):
        return [
            {
                "fact_id": fact["fact_id"],
                "revision": fact["revision"],
                "statement": fact["statement"],
                "operation": fact["operation"],
                "actor": fact["actor"],
                "previous_statement": fact["previous_statement"],
                "current": True,
                **({SEMANTIC_LINKS_FIELD: fact[SEMANTIC_LINKS_FIELD]}
                   if fact.get(SEMANTIC_LINKS_FIELD) else {}),
            }
            for fact in self._current_facts(records)
        ]

    def handle(
        self,
        method: str,
        path: str,
        headers: Optional[Mapping[str, str]] = None,
        body: Optional[Mapping[str, Any]] = None,
    ) -> AdapterResponse:
        verb = (method or "").strip().upper()
        route = (path or "").strip()
        if not verb or not route.startswith(API_PREFIX):
            return _error(404, "not_found", "unknown route")
        if "?" in route or route != route.rstrip("/") or "\\" in route:
            return _error(400, "invalid_request", "path must be a canonical route without a query")
        if body is not None and not isinstance(body, Mapping):
            return _error(400, "invalid_request", "body must be an object")

        principal, auth_error = self._authenticate(_header_map(headers))
        if auth_error is not None:
            return auth_error
        assert principal is not None

        if (verb, route) in HARD_DENY_ROUTES:
            return _error(403, "forbidden", "operation is not available on the restricted runtime")

        payload = dict(body or {})
        if verb == "POST" and route == f"{API_PREFIX}/facts":
            return self._require(principal, "facts.save") or self._save_fact(principal, payload)
        if verb == "POST" and route == f"{API_PREFIX}/facts/retrieve":
            return self._require(principal, "facts.retrieve") or self._retrieve_facts(payload)
        if verb == "GET" and route == f"{API_PREFIX}/memory-store":
            return self._require(principal, "runtime.inspect") or AdapterResponse(
                200, {"ok": True, "memory_store": self.store_identity()}
            )

        correction = _FACT_CORRECTION_RE.match(route)
        if verb == "POST" and correction:
            return self._require(principal, "facts.correct") or self._correct_fact(
                principal, correction.group(1), payload
            )
        history = _FACT_HISTORY_RE.match(route)
        if verb == "GET" and history:
            return self._require(principal, "facts.history") or self._fact_history(history.group(1))
        return _error(404, "not_found", "unknown route")

    def _authenticate(
        self, headers: Mapping[str, str]
    ) -> Tuple[Optional[LocalPrincipal], Optional[AdapterResponse]]:
        identity = headers.get("x-elysia-identity", "").strip()
        presented = headers.get("x-elysia-token", "")
        principal = self._principals.get(identity)
        expected = principal.token if principal is not None else ""
        if principal is None or not _token_matches(presented, expected):
            return None, _error(401, "unauthorized", "identity or token was rejected")
        return principal, None

    def _require(self, principal: LocalPrincipal, permission: str) -> Optional[AdapterResponse]:
        if permission not in principal.permissions:
            return _error(403, "forbidden", f"missing permission {permission}")
        return None

    def _save_fact(self, principal: LocalPrincipal, body: Mapping[str, Any]) -> AdapterResponse:
        try:
            statement = _clean_statement(body.get("statement"))
        except ValueError as exc:
            # Malformed requests never establish operational status (no success record).
            return _error(400, "invalid_request", str(exc))
        fact_id = "fact_" + uuid.uuid4().hex[:16]
        try:
            links = (_prepare_semantic_links(
                body[SEMANTIC_LINKS_FIELD], fact_id=fact_id, revision=1,
                statement=statement, actor=principal.identity,
            ) if SEMANTIC_LINKS_FIELD in body else None)
        except ValueError as exc:
            return _error(400, "invalid_request", str(exc))
        try:
            record = self._append_event(
                fact_id=fact_id,
                revision=1,
                statement=statement,
                operation="save",
                actor=principal.identity,
                previous_statement=None,
                approved_semantic_links=links,
            )
        except RuntimeError:
            if not self.memory.persistence_blocked:
                raise
            _record_memory_write_failure("memory.teach", "persistence_unavailable")
            return _fact_storage_unavailable()
        # Authoritative readback: HTTP/API success alone is not operational proof.
        verified, fail_category = self._verify_teach_persisted(
            fact_id=fact_id, revision=1, statement=statement
        )
        if verified and links is not None and not self._verify_semantic_links_write(fact_id, 1, links):
            verified, fail_category = False, "semantic_links_readback_mismatch"
        if not verified:
            _record_memory_write_failure("memory.teach", fail_category)
            return _error(
                500,
                "persistence_unverified",
                "durable teach write could not be verified by authoritative readback",
            )
        _record_memory_write_success(
            "memory.teach", verification_method="restricted_teach_readback"
        )
        return AdapterResponse(
            201,
            {
                "ok": True,
                "operation": "facts.save",
                "fact": _public_fact(record, current=True),
                "memory_store": self.store_identity(),
                "persistence_verified": True,
            },
        )

    def _correct_fact(
        self, principal: LocalPrincipal, fact_id: str, body: Mapping[str, Any]
    ) -> AdapterResponse:
        if not _FACT_ID_RE.match(fact_id):
            return _error(404, "not_found", "fact not found")
        try:
            statement = _clean_statement(body.get("statement"))
        except ValueError as exc:
            return _error(400, "invalid_request", str(exc))
        # A reviewed dashboard correction carries the fact revision it was
        # approved against. Keep legacy authenticated API requests compatible.
        conditional = "expected_revision" in body
        expected_revision = body.get("expected_revision")
        expected_statement = body.get("expected_statement")
        if (conditional and (type(expected_revision) is not int or expected_revision < 1)
                or "expected_statement" in body and
                (not conditional or not isinstance(expected_statement, str)
                 or len(expected_statement) > _STATEMENT_MAX)):
            return _error(400, "invalid_request", "invalid correction review identity")
        with self._lock:
            records = None
            if conditional:
                records, failure = self._verified_fact_writer_view()
                if failure is not None:
                    return failure
            revisions = self._revisions_for(fact_id, records)
            if self.memory.persistence_blocked:
                return _fact_storage_unavailable()
            if not revisions:
                return _error(404, "not_found", "fact not found")
            current = revisions[-1]
            if conditional:
                # A verified view is an observation, not a renewed writer grant.
                # Append retains the existing interleaved-write digest fence.
                cached = self._revisions_for(fact_id)
                if (not cached or current["revision"] != expected_revision
                        or cached[-1]["revision"] != current["revision"]
                        or cached[-1]["statement"] != current["statement"]
                        or ("expected_statement" in body and expected_statement != current["statement"])):
                    return _error(409, "revision_conflict", "fact changed; retrieve and review the current revision")
            association_only = statement == current["statement"]
            if association_only and (
                not conditional or "expected_statement" not in body
                or SEMANTIC_LINKS_FIELD not in body
            ):
                return _error(400, "invalid_request", "statement is unchanged")
            prior_revision = int(current["revision"])
            prior_statement = current["statement"]
            new_revision = prior_revision + 1
            try:
                links = (_prepare_semantic_links(
                    body[SEMANTIC_LINKS_FIELD], fact_id=fact_id, revision=new_revision,
                    statement=statement, actor=principal.identity,
                ) if SEMANTIC_LINKS_FIELD in body else None)
            except ValueError as exc:
                return _error(400, "invalid_request", str(exc))
            if association_only:
                previous_approvals = _approved_association_keys(current.get(SEMANTIC_LINKS_FIELD, []))
                new_approvals = _approved_association_keys(links or [])
                # Only additive reviewed approvals in this slice. Omission of an
                # existing valid alias/project is not authority to revoke it.
                # Candidates, ordering, normalization and newly minted revision
                # provenance cannot make unchanged approvals a material change.
                if not previous_approvals < new_approvals:
                    return _error(400, "invalid_request",
                                  "same-statement correction requires additional approved associations without removals")
            try:
                record = self._append_event(
                    fact_id=fact_id,
                    revision=new_revision,
                    statement=statement,
                    operation="correct",
                    actor=principal.identity,
                    previous_statement=prior_statement,
                    approved_semantic_links=links,
                    hold_lock=True,
                )
            except RuntimeError:
                if not self.memory.persistence_blocked:
                    raise
                _record_memory_write_failure("memory.correct", "persistence_unavailable")
                return _fact_storage_unavailable()
            if association_only:
                verified, fail_category = self._verify_association_revision_persisted(
                    fact_id=fact_id, prior=current, new_revision=new_revision,
                    actor=principal.identity, links=links,
                )
            else:
                verified, fail_category = self._verify_correct_persisted(
                    fact_id=fact_id,
                    new_revision=new_revision,
                    new_statement=statement,
                    prior_revision=prior_revision,
                    prior_statement=prior_statement,
                )
                if verified and links is not None and not self._verify_semantic_links_write(fact_id, new_revision, links):
                    verified, fail_category = False, "semantic_links_readback_mismatch"
        if not verified:
            _record_memory_write_failure("memory.correct", fail_category)
            return _error(
                500,
                "persistence_unverified",
                "durable correction could not be verified by authoritative readback",
            )
        _record_memory_write_success(
            "memory.correct", verification_method="restricted_correct_readback"
        )
        return AdapterResponse(
            200,
            {
                "ok": True,
                "operation": "facts.correct",
                "fact": _public_fact(record, current=True),
                "memory_store": self.store_identity(),
                "persistence_verified": True,
            },
        )

    def _verify_teach_persisted(
        self, *, fact_id: str, revision: int, statement: str
    ) -> Tuple[bool, str]:
        """Confirm durable current fact matches the committed teach revision."""
        with self._lock:
            if not _log_has_revision(self.memory, fact_id, revision):
                return False, "primary_write_missing"
            current = None
            for fact in self._current_facts():
                if fact["fact_id"] == fact_id:
                    current = fact
                    break
            if current is None:
                return False, "readback_missing"
            if int(current["revision"]) != int(revision):
                return False, "revision_mismatch"
            if current["statement"] != statement:
                return False, "content_mismatch"
        return True, ""

    def _verify_correct_persisted(
        self,
        *,
        fact_id: str,
        new_revision: int,
        new_statement: str,
        prior_revision: int,
        prior_statement: str,
    ) -> Tuple[bool, str]:
        """Confirm corrected revision is current and prior revision remains in history."""
        if not _log_has_revision(self.memory, fact_id, new_revision):
            return False, "primary_write_missing"
        if not _log_has_revision(self.memory, fact_id, prior_revision):
            return False, "history_missing"
        revisions = self._revisions_for(fact_id)
        if len(revisions) < 2:
            return False, "history_incomplete"
        # Ordering: revisions must be nondecreasing and include both prior and new.
        seen_revs = [int(r["revision"]) for r in revisions]
        if seen_revs != sorted(seen_revs):
            return False, "revision_order_invalid"
        if prior_revision not in seen_revs or new_revision not in seen_revs:
            return False, "revision_missing"
        prior = next((r for r in revisions if int(r["revision"]) == prior_revision), None)
        current = revisions[-1]
        if prior is None or prior["statement"] != prior_statement:
            return False, "prior_content_mismatch"
        if int(current["revision"]) != int(new_revision):
            return False, "current_revision_mismatch"
        if current["statement"] != new_statement:
            return False, "content_mismatch"
        if current["statement"] == prior_statement:
            return False, "correction_not_applied"
        return True, ""

    def _verify_association_revision_persisted(
        self, *, fact_id: str, prior: Mapping[str, Any], new_revision: int,
        actor: str, links: List[Dict[str, Any]],
    ) -> Tuple[bool, str]:
        """Prove an association delta from the actual primary, not cached text."""
        try:
            entries, digest = self.memory.verified_primary_snapshot()
            if digest != self.memory._primary_digest:
                return False, "primary_generation_changed"
            revisions = self._revisions_for(fact_id, self._fact_records(entries))
            earlier = [row for row in revisions if row["revision"] == prior["revision"]]
            latest = [row for row in revisions if row["revision"] == new_revision]
            if earlier != [prior] or len(latest) != 1 or revisions[-1] != latest[0]:
                return False, "association_revision_history_mismatch"
            current = latest[0]
            if (current["statement"] != prior["statement"]
                    or current["previous_statement"] != prior["statement"]
                    or current["operation"] != "correct" or current["actor"] != actor):
                return False, "association_revision_content_mismatch"
            expected = validated_approved_semantic_links(
                links, fact_id=fact_id, revision=new_revision,
                statement=prior["statement"], actor=actor,
            )
            if (current.get(SEMANTIC_LINKS_FIELD) != expected
                    or not _approved_association_keys(prior.get(SEMANTIC_LINKS_FIELD, []))
                    < _approved_association_keys(expected)):
                return False, "association_delta_mismatch"
            # Also verify the exact raw payload including any quarantined
            # candidates; the effective projection deliberately omits them.
            raw = [
                entry["metadata"] for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get("metadata"), dict)
                and entry["metadata"].get("kind") == FACT_KIND
                and entry["metadata"].get("fact_id") == fact_id
                and entry["metadata"].get("revision") == new_revision
            ]
            if len(raw) != 1 or raw[0].get(SEMANTIC_LINKS_FIELD) != links:
                return False, "semantic_links_readback_mismatch"
        except Exception:
            return False, "association_readback_unavailable"
        return True, ""

    def _verify_semantic_links_write(
        self, fact_id: str, revision: int, expected: List[Dict[str, Any]]
    ) -> bool:
        """Read back exact optional metadata from the same authoritative store."""
        self.memory.load_if_needed()
        rows = [
            entry.get("metadata")
            for entry in self.memory.memory_log if isinstance(entry, dict)
            and isinstance(entry.get("metadata"), dict)
            and entry["metadata"].get("kind") == FACT_KIND
            and entry["metadata"].get("fact_id") == fact_id
            and entry["metadata"].get("revision") == revision
        ]
        return bool(rows) and rows[-1].get(SEMANTIC_LINKS_FIELD) == expected

    def _verified_fact_writer_view(self):
        """Observe the primary without replacing the loaded writer receipt.

        Dashboard retrieval/history are also correction selection surfaces.
        Do not offer current rows from a detached generation the writer cannot
        safely update. A stale writer requires an explicit session reopen.
        """
        try:
            entries, digest = self.memory.verified_primary_snapshot()
            if digest != self.memory._primary_digest:
                return None, _error(
                    409, "writer_reopen_required",
                    "memory changed outside this session; explicitly reopen/restart the contained dashboard, then retrieve and review again")
            return self._fact_records(entries), None
        except Exception:
            return None, _fact_storage_unavailable()

    def _retrieve_facts(self, body: Mapping[str, Any]) -> AdapterResponse:
        query = body.get("query")
        query_tokens, detail = fact_query_admission(query)
        if detail is not None:
            return _error(400, "invalid_request", detail)
        query_set = set(query_tokens)
        approved_mode = body.get("approved_associations") is True
        matches: List[Dict[str, Any]] = []
        clarify_project = False
        with self._lock:
            records, failure = self._verified_fact_writer_view()
            if failure is not None:
                return failure
            facts = self._current_facts(records)
            explicit_project = None
            if approved_mode:
                from project_guardian.approved_fact_recall import (
                    approved_project_scope, _approved_phrase_matches,
                )
                # _fact_records admitted only current-revision, statement- and
                # actor-bound approvals from this same verified writer view.
                known_projects = {
                    link["project_id"] for fact in facts
                    for link in fact.get(SEMANTIC_LINKS_FIELD, ())
                    if link["project_id"] is not None
                }
                explicit_project, queried, unsupported = approved_project_scope(query, known_projects)
                clarify_project = bool(unsupported or len(queried) > 1)
            eligible_projects = set()
            association_hit = False
            if not clarify_project:
                for fact in facts:
                    approved = fact.get(SEMANTIC_LINKS_FIELD, ()) if approved_mode else ()
                    if explicit_project and not any(
                        link["project_id"] == explicit_project for link in approved
                    ):
                        continue
                    fact_tokens = _content_tokens(fact["statement"])
                    overlap = query_set.intersection(fact_tokens)
                    score = len(overlap) / len(query_set)
                    lexical = bool(overlap) and score >= _RETRIEVE_MIN_SCORE
                    links = [link for link in approved
                             if not explicit_project or link["project_id"] in (None, explicit_project)]
                    matched_links = [link for link in links
                                     if next(_approved_phrase_matches(query, link), None) is not None]
                    if not lexical and not matched_links:
                        continue
                    public = _public_fact(fact, current=True)
                    public["score"] = round(score, 6)
                    public["matched_tokens"] = sorted(overlap)
                    if matched_links:
                        # Association is a reason for recall, not a lexical
                        # score boost, model confidence or factual verification.
                        public["recall_reason"] = "approved_association"
                        association_hit = True
                    eligible_projects.update(
                        link["project_id"] for link in (links if overlap else matched_links)
                        if link["project_id"] is not None
                    )
                    matches.append(public)
                # Preserve unscoped legacy lexical results when no approved
                # phrase participated. Never silently choose a project for a
                # mixed lexical/association or alias-only ambiguous result.
                clarify_project = (not explicit_project and association_hit
                                   and len(eligible_projects) > 1)
        if clarify_project:
            matches = []
        matches.sort(key=lambda item: (-item["score"], item["fact_id"]))
        return AdapterResponse(
            200,
            {
                "ok": True,
                "operation": "facts.retrieve",
                "query": query.strip(),
                "matches": matches,
                **({"clarification": "specify_project"} if clarify_project else {}),
                "memory_store": self.store_identity(),
            },
        )

    def _fact_history(self, fact_id: str) -> AdapterResponse:
        if not _FACT_ID_RE.match(fact_id):
            return _error(404, "not_found", "fact not found")
        with self._lock:
            records, failure = self._verified_fact_writer_view()
            if failure is not None:
                return failure
            revisions = self._revisions_for(fact_id, records)
        if not revisions:
            return _error(404, "not_found", "fact not found")
        latest = revisions[-1]["revision"]
        return AdapterResponse(
            200,
            {
                "ok": True,
                "operation": "facts.history",
                "fact_id": fact_id,
                "revisions": [
                    _public_fact(item, current=item["revision"] == latest) for item in revisions
                ],
                "memory_store": self.store_identity(),
            },
        )

    def _current_facts(self, records=None) -> List[Dict[str, Any]]:
        by_id: Dict[str, Dict[str, Any]] = {}
        for record in self._fact_records() if records is None else records:
            previous = by_id.get(record["fact_id"])
            if previous is None or record["revision"] >= previous["revision"]:
                by_id[record["fact_id"]] = record
        return list(by_id.values())

    def _revisions_for(self, fact_id: str, records=None) -> List[Dict[str, Any]]:
        rows = [record for record in (self._fact_records() if records is None else records)
                if record["fact_id"] == fact_id]
        rows.sort(key=lambda item: (item["revision"], item["time"]))
        return rows

    def _fact_records(self, entries=None) -> List[Dict[str, Any]]:
        if entries is None:
            self.memory.load_if_needed()
            entries = self.memory.memory_log
        records: List[Dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            metadata = entry.get("metadata") or {}
            if not isinstance(metadata, dict) or metadata.get("kind") != FACT_KIND:
                continue
            fact_id = metadata.get("fact_id")
            if not isinstance(fact_id, str) or not _FACT_ID_RE.match(fact_id):
                continue
            try:
                revision = int(metadata.get("revision"))
            except (TypeError, ValueError):
                continue
            statement = metadata.get("statement")
            if not isinstance(statement, str):
                continue
            record = {
                "fact_id": fact_id,
                "revision": revision,
                "statement": statement,
                "operation": metadata.get("operation") or "save",
                "actor": metadata.get("actor") or "",
                "previous_statement": metadata.get("previous_statement"),
                "time": entry.get("time") or "",
            }
            if (SEMANTIC_LINKS_FIELD in metadata
                    and type(metadata.get("revision")) is int
                    and entry.get("thought") == (
                        f"Restricted fact {fact_id} revision {revision}: {statement}"
                    )):
                approved = validated_approved_semantic_links(
                    metadata[SEMANTIC_LINKS_FIELD],
                    fact_id=fact_id, revision=revision,
                    statement=statement, actor=record["actor"],
                )
                if approved:
                    record[SEMANTIC_LINKS_FIELD] = approved
            records.append(record)
        return records

    def _append_event(
        self,
        *,
        fact_id: str,
        revision: int,
        statement: str,
        operation: str,
        actor: str,
        previous_statement: Optional[str],
        approved_semantic_links: Optional[List[Dict[str, Any]]] = None,
        hold_lock: bool = False,
    ) -> Dict[str, Any]:
        metadata = {
            "kind": FACT_KIND,
            "fact_id": fact_id,
            "revision": revision,
            "statement": statement,
            "operation": operation,
            "actor": actor,
            "previous_statement": previous_statement,
        }
        if approved_semantic_links is not None:
            metadata[SEMANTIC_LINKS_FIELD] = approved_semantic_links
        thought = f"Restricted fact {fact_id} revision {revision}: {statement}"
        entry = {
            "fact_id": fact_id,
            "revision": revision,
            "statement": statement,
            "operation": operation,
            "actor": actor,
            "previous_statement": previous_statement,
        }

        def write() -> None:
            before = len(self.memory.memory_log)
            self.memory.remember(
                thought=thought,
                category=FACT_CATEGORY,
                priority=FACT_PRIORITY,
                metadata=metadata,
            )
            if not _log_has_revision(self.memory, fact_id, revision):
                # remember() can drop a write under startup filters. Keep the
                # same MemoryCore file rather than opening another store.
                self.memory.load_if_needed()
                with self.memory._save_file_lock:
                    if len(self.memory.memory_log) == before and not _log_has_revision(
                        self.memory, fact_id, revision
                    ):
                        previous = list(self.memory.memory_log)
                        self.memory.memory_log.append(
                            {
                                "time": _now_iso(),
                                "thought": thought,
                                "category": FACT_CATEGORY,
                                "priority": FACT_PRIORITY,
                                "metadata": metadata,
                            }
                        )
                        try:
                            if self.memory._save() is not True:
                                raise RuntimeError("MemoryCore fallback save not confirmed")
                        except Exception:
                            self.memory.memory_log[:] = previous
                            raise

        if hold_lock:
            write()
        else:
            with self._lock:
                write()
        return entry


_FACT_CORRECTION_RE = re.compile(
    rf"^{re.escape(API_PREFIX)}/facts/(fact_[a-f0-9]{{16}})/corrections$"
)
_FACT_HISTORY_RE = re.compile(
    rf"^{re.escape(API_PREFIX)}/facts/(fact_[a-f0-9]{{16}})/history$"
)


def _log_has_revision(memory: MemoryCore, fact_id: str, revision: int) -> bool:
    for entry in memory.memory_log:
        metadata = entry.get("metadata") if isinstance(entry, dict) else None
        if not isinstance(metadata, dict):
            continue
        if metadata.get("fact_id") == fact_id and metadata.get("revision") == revision:
            return True
    return False


def _record_memory_write_success(capability_id: str, *, verification_method: str) -> None:
    try:
        from project_guardian.capability_awareness import record_capability_success

        record_capability_success(capability_id, verification_method=verification_method)
    except Exception:
        # Evidence is diagnostic only; persistence already succeeded.
        pass


def _record_memory_write_failure(capability_id: str, fail_category: str) -> None:
    try:
        from project_guardian.capability_awareness import record_capability_failure

        # Safe failure category only — never memory contents or credentials.
        reason = fail_category if fail_category else "persistence_unverified"
        record_capability_failure(
            capability_id,
            verification_method="restricted_write_readback",
            reason=reason,
        )
    except Exception:
        pass


def _now_iso() -> str:
    import datetime

    return datetime.datetime.now().isoformat()


def _public_fact(record: Mapping[str, Any], *, current: bool) -> Dict[str, Any]:
    return {
        "fact_id": record["fact_id"],
        "revision": record["revision"],
        "statement": record["statement"],
        "operation": record["operation"],
        "actor": record["actor"],
        "previous_statement": record["previous_statement"],
        "current": current,
    }


def _error(status: int, code: str, detail: str) -> AdapterResponse:
    return AdapterResponse(status, {"ok": False, "error": code, "detail": detail})


def _fact_storage_unavailable() -> AdapterResponse:
    """Use one safe response; internal path and exception details stay local."""
    return _error(
        503, "persistence_unavailable",
        "durable fact evidence unavailable; check memory storage and explicitly reopen/restart before retrieving and reviewing again",
    )
