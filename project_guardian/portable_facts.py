"""Owner-requested, local-only JSON interchange of current restricted facts.

The dashboard authenticates and confirms the export before calling this module.
This is a plaintext snapshot, not a backup. Checksums detect accidental changes,
not authorship. The file confers no approval or identity proof. There is no import path.
"""
from __future__ import annotations

import hashlib

from . import restricted_runtime_adapter as runtime
from .local_memory_chat import canonical

SCHEMA = "elysia.current-facts.v1"
MAX_FACTS = 5000
MAX_BYTES = 4 * 1024 * 1024
_LABEL_FIELDS = ("concept", "project_id", "aliases")


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_identity(source, revision, statement, operation):
    if (type(source) is not str or not runtime._FACT_ID_RE.fullmatch(source)
            or type(revision) is not int or not 1 <= revision < 2**53
            or type(statement) is not str or runtime._clean_statement(statement) != statement
            or operation != ("save" if revision == 1 else "correct")):
        raise ValueError


def _check_history(entries, rows):
    # The adapter may skip malformed events or coerce revisions for legacy
    # readers. Never silently export a superseded statement in that case.
    latest = {}
    approvals = {}
    for entry in entries:
        meta = entry.get("metadata")
        fact = type(meta) is dict and meta.get("kind") == runtime.FACT_KIND
        if not fact and entry.get("category") != runtime.FACT_CATEGORY:
            # Losing both classification markers must not silently hide a
            # recognizable restricted correction and expose an older revision.
            thought = entry.get("thought")
            if ((type(meta) is dict and "fact_id" in meta
                 and ("revision" in meta or "operation" in meta))
                    or (type(thought) is str and thought.startswith("Restricted fact fact_"))):
                raise ValueError
            continue
        if not fact or entry.get("category") != runtime.FACT_CATEGORY:
            raise ValueError
        source, revision, statement = meta["fact_id"], meta["revision"], meta["statement"]
        _check_identity(source, revision, statement, meta["operation"])
        if (entry.get("thought") != f"Restricted fact {source} revision {revision}: {statement}"
                or type(meta.get("actor")) is not str or not runtime._IDENTITY_RE.fullmatch(meta["actor"])):
            raise ValueError
        # A capped store may have evicted the oldest revisions.
        previous = meta["previous_statement"]
        if ((revision == 1 and previous is not None)
                or (revision > 1 and runtime._clean_statement(previous) != previous)
                or (source in latest and latest[source] != (revision - 1, previous))):
            raise ValueError
        # Validate all recorded decisions (including proposals), not just those
        # the ordinary reader admits. A corrupt label must not vanish silently.
        if runtime.SEMANTIC_LINKS_FIELD in meta:
            links = meta[runtime.SEMANTIC_LINKS_FIELD]
            if (type(links) is not list or len(links) > runtime._MAX_SEMANTIC_LINKS
                    or any(type(item) is not dict for item in links)):
                raise ValueError
            expected = runtime._prepare_semantic_links(
                [{key: item[key] for key in ("concept", "aliases", "state", "project_id")}
                 for item in links], fact_id=source, revision=revision,
                statement=statement, actor=meta["actor"])
            if (links != expected or any(type(item.get("revision")) is not int
                    or type(item.get("confidence")) is not float for item in links)):
                raise ValueError
            approvals[source] = [item for item in expected if item["state"] == "selected_existing"]
        else:
            approvals[source] = []
        latest[source] = (revision, statement)
    if len(rows) != len(latest) or any(
            (latest.get(r["fact_id"]) != (r["revision"], r["statement"])
             or approvals[r["fact_id"]] != r.get(runtime.SEMANTIC_LINKS_FIELD, [])) for r in rows):
        raise ValueError


def _labels(links):
    return [{key: link[key] for key in _LABEL_FIELDS} for link in links]


def export_current_facts(adapter: runtime.RestrictedRuntimeAdapter) -> str:
    """Return a complete point-in-time export or fail without partial results."""
    try:
        with adapter.verified_fact_snapshot_guard(include_entries=True, strict_json=True) as (rows, entries):
            if len(rows) > MAX_FACTS:
                raise ValueError
        # Both lists are detached from the writer. No lock during validation or encoding.
        _check_history(entries, rows)
        facts = []
        size = 0
        for row in sorted(rows, key=lambda r: r["fact_id"]):
            # Only associations admitted by the adapter for this revision.
            fact = {key: row[key] for key in ("fact_id", "revision", "operation", "statement")}
            fact["source_sha256"] = _digest(row["statement"])
            fact["labels"] = _labels(row.get(runtime.SEMANTIC_LINKS_FIELD, []))
            size += len(canonical(fact))
            if size > MAX_BYTES:
                raise ValueError
            facts.append(fact)
        # canonical() emits ASCII, so its character length is its byte length.
        packet = canonical({"schema": SCHEMA, "facts": facts, "facts_sha256": _digest(canonical(facts))})
        if len(packet) > MAX_BYTES:
            raise ValueError
        return packet
    except Exception:
        raise ValueError("Current facts unavailable, inconsistent or too large to export.") from None


