"""Document-search bound task execution, verification, and completion auth."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(_ROOT / "project_guardian")]
    package.__package__ = "project_guardian"
    sys.modules["project_guardian"] = package

from project_guardian.conversation_continuity import (
    ContinuityError,
    ConversationStore,
    StaleTaskEditError,
    resolve_conversation_root,
)
from project_guardian.local_documents_search import folder_fingerprint


@pytest.fixture()
def store(tmp_path: Path) -> ConversationStore:
    return ConversationStore(resolve_conversation_root(tmp_path))


@pytest.fixture()
def estimates(tmp_path: Path) -> Path:
    folder = tmp_path / "construction-estimates"
    folder.mkdir()
    (folder / "paint-estimate-duration.md").write_text(
        "# Painting estimate\n\n"
        "Brand: Duration exterior paint\n"
        "Material cost: USD 482.50\n",
        encoding="utf-8",
    )
    (folder / "notes.txt").write_text("Primer notes only.\n", encoding="utf-8")
    return folder


def _seed_docs_bound(store: ConversationStore, estimates: Path) -> tuple[str, str, int]:
    conv = store.create(
        objective="Prepare a painting estimate",
        constraints=["Stay fictional"],
    )
    cid = conv["conversation_id"]
    saved = store.commit_operator_task_state(
        cid,
        expected_revision=0,
        outstanding_steps=[
            "Find material costs from previous estimates",
            "Calculate labor requirements",
            "Draft estimate summary",
        ],
        next_safe_action="Find material costs from previous estimates",
    )
    step_id = saved["conversation"]["task_steps"][0]["step_id"]
    bound = store.bind_operator_step(
        cid,
        step_id=step_id,
        expected_revision=1,
        capability="local.documents.search",
        arguments={
            "query": "Duration exterior paint",
            "min_matches": 1,
            "required_substring": "482.50",
            "expected_relative_path": "paint-estimate-duration.md",
            "folder_label": estimates.name,
            "folder_fingerprint": folder_fingerprint(str(estimates)),
        },
    )
    return cid, step_id, int(bound["conversation"]["checkpoint_revision"])


def test_bind_rejects_stored_folder_path(store: ConversationStore):
    conv = store.create(objective="x")
    cid = conv["conversation_id"]
    saved = store.commit_operator_task_state(
        cid,
        expected_revision=0,
        outstanding_steps=["Find costs"],
        next_safe_action="Find costs",
    )
    step_id = saved["conversation"]["task_steps"][0]["step_id"]
    with pytest.raises(ContinuityError, match="cannot be stored"):
        store.bind_operator_step(
            cid,
            step_id=step_id,
            expected_revision=1,
            capability="local.documents.search",
            arguments={"query": "Duration", "folder": "C:/somewhere"},
        )


def test_unauthorized_docs_execute_rejected(store: ConversationStore, estimates: Path):
    cid, step_id, rev = _seed_docs_bound(store, estimates)
    with pytest.raises(ContinuityError, match="document search not authorized"):
        store.execute_verified_bound_step(
            cid,
            step_id=step_id,
            expected_revision=rev,
            authorize_documents_search=False,
            authorize_record_completion=True,
            documents_folder=str(estimates),
        )
    with pytest.raises(ContinuityError, match="recording completion not authorized"):
        store.execute_verified_bound_step(
            cid,
            step_id=step_id,
            expected_revision=rev,
            authorize_documents_search=True,
            authorize_record_completion=False,
            documents_folder=str(estimates),
        )
    assert store.get(cid)["task_steps"][0]["status"] == "pending"


def test_authorized_docs_execute_verifies_and_advances(
    store: ConversationStore, estimates: Path, tmp_path: Path
):
    cid, step_id, rev = _seed_docs_bound(store, estimates)
    result = store.execute_verified_bound_step(
        cid,
        step_id=step_id,
        expected_revision=rev,
        authorize_documents_search=True,
        authorize_record_completion=True,
        documents_folder=str(estimates),
        execution_id="exec_" + "a" * 16,
    )
    assert result["saved"] and result["verified"] and result["advanced"]
    assert result["receipt"]["capability"] == "local.documents.search"
    assert result["receipt"]["match_count"] >= 1
    assert str(estimates) not in json.dumps(result["receipt"])
    assert "482.50" not in json.dumps(result["receipt"])
    assert result["conversation"]["next_safe_action"] == "Calculate labor requirements"
    step = next(s for s in result["conversation"]["task_steps"] if s["step_id"] == step_id)
    assert step["status"] == "completed"
    assert step["result_reference"]["top_relative_path"] == "paint-estimate-duration.md"

    again = ConversationStore(resolve_conversation_root(tmp_path))
    loaded = again.get(cid)
    assert loaded["next_safe_action"] == "Calculate labor requirements"
    assert loaded["task_steps"][0]["status"] == "completed"


def test_zero_match_does_not_complete(store: ConversationStore, estimates: Path):
    conv = store.create(objective="Prepare a painting estimate")
    cid = conv["conversation_id"]
    saved = store.commit_operator_task_state(
        cid,
        expected_revision=0,
        outstanding_steps=["Find material costs from previous estimates", "Next"],
        next_safe_action="Find material costs from previous estimates",
    )
    step_id = saved["conversation"]["task_steps"][0]["step_id"]
    bound = store.bind_operator_step(
        cid,
        step_id=step_id,
        expected_revision=1,
        capability="local.documents.search",
        arguments={"query": "nonexistent-widget-xyz", "min_matches": 1},
    )
    rev = int(bound["conversation"]["checkpoint_revision"])
    with pytest.raises(ContinuityError, match="evidence criteria unmet"):
        store.execute_verified_bound_step(
            cid,
            step_id=step_id,
            expected_revision=rev,
            authorize_documents_search=True,
            authorize_record_completion=True,
            documents_folder=str(estimates),
        )
    assert store.get(cid)["task_steps"][0]["status"] == "pending"
    assert store.get(cid)["next_safe_action"] == "Find material costs from previous estimates"


def test_source_change_invalidates_verification(
    store: ConversationStore, estimates: Path, monkeypatch
):
    cid, step_id, rev = _seed_docs_bound(store, estimates)

    from project_guardian import local_documents_search as docs

    real_search = docs.search_local_documents

    def search_then_mutate(folder, query, **kwargs):
        result = real_search(folder, query, **kwargs)
        target = Path(folder) / "paint-estimate-duration.md"
        target.write_text("CHANGED CONTENTS NO COST\n", encoding="utf-8")
        return result

    monkeypatch.setattr(docs, "search_local_documents", search_then_mutate)
    with pytest.raises(ContinuityError, match="source changed|verification failed"):
        store.execute_verified_bound_step(
            cid,
            step_id=step_id,
            expected_revision=rev,
            authorize_documents_search=True,
            authorize_record_completion=True,
            documents_folder=str(estimates),
        )
    assert store.get(cid)["task_steps"][0]["status"] == "pending"


def test_docs_duplicate_and_stale(store: ConversationStore, estimates: Path):
    cid, step_id, rev = _seed_docs_bound(store, estimates)
    eid = "exec_" + "b" * 16
    a = store.execute_verified_bound_step(
        cid,
        step_id=step_id,
        expected_revision=rev,
        authorize_documents_search=True,
        authorize_record_completion=True,
        documents_folder=str(estimates),
        execution_id=eid,
    )
    b = store.execute_verified_bound_step(
        cid,
        step_id=step_id,
        expected_revision=rev,
        authorize_documents_search=True,
        authorize_record_completion=True,
        documents_folder=str(estimates),
        execution_id=eid,
    )
    assert a["checkpoint"]["revision"] == rev + 1
    assert b["idempotent"] is True
    with pytest.raises(StaleTaskEditError):
        store.execute_verified_bound_step(
            cid,
            step_id=step_id,
            expected_revision=rev,
            authorize_documents_search=True,
            authorize_record_completion=True,
            documents_folder=str(estimates),
            execution_id="exec_" + "c" * 16,
        )


def test_docs_interrupted_persist(store: ConversationStore, estimates: Path, monkeypatch):
    cid, step_id, rev = _seed_docs_bound(store, estimates)
    good = store.get_checkpoint(cid)
    import project_guardian.conversation_continuity as mod

    real = mod._atomic_write_json

    def boom(path, payload):
        if str(path).endswith(".pending.json"):
            return real(path, payload)
        raise OSError("simulated interrupt")

    monkeypatch.setattr(mod, "_atomic_write_json", boom)
    with pytest.raises(ContinuityError, match="not durably recorded"):
        store.execute_verified_bound_step(
            cid,
            step_id=step_id,
            expected_revision=rev,
            authorize_documents_search=True,
            authorize_record_completion=True,
            documents_folder=str(estimates),
            execution_id="exec_" + "d" * 16,
        )
    loaded = json.loads(store._checkpoint_path(cid).read_text(encoding="utf-8"))
    assert loaded["content_sha256"] == good["content_sha256"]
    assert store.get(cid)["task_steps"][0]["status"] == "pending"


@pytest.mark.parametrize("mode,execution_status,category", [
    ("search_error", "failed", "tool_exception"),
    ("missing_digest", "succeeded", "incorrect_result"),
    ("stale_source", "succeeded", "incorrect_result"),
    ("criteria_unmet", "succeeded", "evidence_criteria_unmet"),
])
def test_document_failure_survives_reopen_and_authorized_retry(
    store, estimates, tmp_path, monkeypatch, mode, execution_status, category
):
    from project_guardian import local_documents_search as docs

    cid, step_id, rev = _seed_docs_bound(store, estimates)
    checkpoint = store.get_checkpoint(cid)
    original_search = docs.search_local_documents
    source = estimates / "paint-estimate-duration.md"
    original_bytes = source.read_bytes()
    calls = []

    def bad_search(folder, query, **kwargs):
        calls.append(True)
        if mode == "search_error":
            raise docs.DocumentSearchError("synthetic search failure")
        result = original_search(folder, query, **kwargs)
        if mode == "missing_digest":
            del result["matches"][0]["source_sha256"]
        elif mode == "stale_source":
            source.write_bytes(original_bytes + b"\nChanged after capture\n")
        else:
            result["matches"] = []
        return result

    arguments = dict(
        step_id=step_id, expected_revision=rev,
        documents_folder=str(estimates), authorize_record_completion=True,
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(docs, "search_local_documents", bad_search)
        with pytest.raises(ContinuityError, match="document search failed|verification failed|criteria unmet"):
            store.execute_verified_bound_step(cid, authorize_documents_search=True, **arguments)
        assert calls == [True]

        reopened = ConversationStore(resolve_conversation_root(tmp_path))
        record = reopened.get(cid)
        step = next(s for s in record["task_steps"] if s["step_id"] == step_id)
        assert step["status"] == "pending"
        assert step["execution_status"] == execution_status
        assert step["verification_status"] == "failed"
        assert step["last_failure_category"] == category
        assert not step.get("result_reference")
        assert record["checkpoint_revision"] == rev
        assert record["next_safe_action"] == "Find material costs from previous estimates"
        assert reopened.get_checkpoint(cid) == checkpoint
        evaluated = reopened.evaluate_bound_step(cid, step_id=step_id)
        assert evaluated["evaluation"]["met"] is False
        assert evaluated["evaluation"]["failure_category"] == category
        assert evaluated["evaluation"]["replanning_recommended"] is True
        assert evaluated["authorization_granted"] is False
        assert evaluated["authorization_inherited"] is False

        # Reopening and a previous authorization must not grant another search.
        with pytest.raises(ContinuityError, match="document search not authorized"):
            reopened.execute_verified_bound_step(cid, authorize_documents_search=False, **arguments)
        assert calls == [True]
        assert reopened.get(cid) == record

    source.write_bytes(original_bytes)
    result = reopened.execute_verified_bound_step(
        cid, authorize_documents_search=True, **arguments
    )
    assert result["saved"] and result["verified"] and result["advanced"]
    assert result["checkpoint"]["revision"] == rev + 1
    assert result["conversation"]["next_safe_action"] == "Calculate labor requirements"
    again = ConversationStore(resolve_conversation_root(tmp_path))
    assert again.get(cid)["task_steps"][0]["status"] == "completed"


def test_document_failure_persistence_error_refuses_advancement(
    store, estimates, tmp_path, monkeypatch
):
    from project_guardian import conversation_continuity as continuity
    from project_guardian import local_documents_search as docs

    cid, step_id, rev = _seed_docs_bound(store, estimates)
    record = store.get(cid)
    checkpoint = store.get_checkpoint(cid)
    original_write = continuity._atomic_write_json

    def search_error(*args, **kwargs):
        raise docs.DocumentSearchError("synthetic search failure")

    def fail_conversation_write(path, payload):
        if path == store._conv_path(cid):
            raise OSError("synthetic failure-record persistence error")
        return original_write(path, payload)

    with monkeypatch.context() as scoped:
        scoped.setattr(docs, "search_local_documents", search_error)
        scoped.setattr(continuity, "_atomic_write_json", fail_conversation_write)
        # The existing failure-persistence helper propagates write errors.
        with pytest.raises(OSError, match="failure-record persistence error"):
            store.execute_verified_bound_step(
                cid, step_id=step_id, expected_revision=rev,
                authorize_documents_search=True, authorize_record_completion=True,
                documents_folder=str(estimates),
            )

    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    assert reopened.get(cid) == record
    assert reopened.get_checkpoint(cid) == checkpoint


@pytest.mark.parametrize("mutation", ["wrong_line", "forged_kind", "joined", "unrelated_query", "missing_kind", "wrong_count"])
def test_task_refuses_forged_search_rows_after_producer_verification(store, estimates, tmp_path, monkeypatch, mutation):
    import hashlib
    from project_guardian import local_documents_search as docs

    target = estimates / "paint-estimate-duration.md"
    target.write_text("Duration exterior paint 482.50\n" + "x" * 500 + "\nUnrelated 482.50", encoding="utf-8")
    cid, step_id, rev = _seed_docs_bound(store, estimates)
    real_search = docs.search_local_documents
    def search_then_forge(folder, query, **kwargs):
        result = real_search(folder, "Unrelated" if mutation == "unrelated_query" else query, **kwargs)
        hit = result["matches"][0]
        if mutation == "wrong_line":
            hit["line"] = 3
        elif mutation == "forged_kind":
            hit["match_kind"] = "not_real"
        elif mutation == "missing_kind":
            hit.pop("match_kind")
        elif mutation == "wrong_count":
            result["match_count"] += 1
        elif mutation == "joined":
            hit["excerpt"] = "Duration exterior paint 482.50\nUnrelated 482.50"
            hit["excerpt_sha256"] = hashlib.sha256(hit["excerpt"].encode()).hexdigest()
        return result
    monkeypatch.setattr(docs, "search_local_documents", search_then_forge)
    with pytest.raises(ContinuityError, match="verification failed"):
        store.execute_verified_bound_step(cid, step_id=step_id, expected_revision=rev,
            authorize_documents_search=True, authorize_record_completion=True, documents_folder=str(estimates))
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    record = reopened.get(cid)
    assert record["checkpoint_revision"] == rev
    assert record["task_steps"][0]["status"] == "pending"
    assert not record["task_steps"][0].get("result_reference")


@pytest.mark.parametrize("count", [2, 9])
@pytest.mark.parametrize("mutation", ["unchanged", "wrong_line", "wrong_excerpt"])
def test_reopened_plan_evidence_requires_exact_rows(store, tmp_path, count, mutation):
    import hashlib
    from project_guardian import local_documents_search as docs
    from project_guardian.conversation_continuity import _compact_document_digest

    directory = tmp_path / "docs"
    directory.mkdir()
    source = directory / "fixture.txt"
    source.write_text("\n".join(f"price: VALUE {i:02d} " + "x" * 500 for i in range(count)), encoding="utf-8")
    (directory / "review.txt").write_text("review task", encoding="utf-8")
    goal = "Read prices then review"
    cid = store.create(objective=goal)["conversation_id"]
    plan = store.commit_operator_task_state(cid, expected_revision=0,
        plan_context={"objective": goal, "constraints": []},
        validated_steps=[{"capability": "local.documents.search", "expected_outcome": "Read prices"},
                         {"capability": "local.documents.search", "expected_outcome": "Review", "depends_on": [0]}])
    first, child = [s["step_id"] for s in plan["conversation"]["task_steps"]]
    for step, query in ((first, "price"), (child, "review task")):
        store.bind_operator_step(cid, step_id=step, expected_revision=store.get(cid)["checkpoint_revision"],
                                 capability="local.documents.search", arguments={"query": query})
    grants = {"authorize_documents_search": True, "authorize_record_completion": True,
              "documents_folder": str(directory)}
    result = store.execute_verified_bound_step(cid, step_id=first,
        expected_revision=store.get(cid)["checkpoint_revision"], **grants)
    assert result["verified"]
    record = store.get(cid)
    if mutation != "unchanged":
        step = record["task_steps"][0]
        ref = step["result_reference"]
        excerpts = docs.expand_document_reference_excerpts(ref)
        row = excerpts[0]
        if mutation == "wrong_line":
            row["line"] = 2
        else:
            row["excerpt"] = excerpts[1]["excerpt"]
            row["excerpt_sha256"] = hashlib.sha256(row["excerpt"].encode()).hexdigest()
        if count > 6:
            ref["excerpts"][0] = docs.compact_document_excerpt({k: row[k] for k in
                ("relative_path", "line", "excerpt", "excerpt_sha256", "source_sha256")})
            proof = step["execution_history"][-1]["verification_tail"]
            paths = docs.expand_document_tail_paths(proof[0])
            proof[2] = _compact_document_digest([ref["folder_fingerprint"], ref["folder_label"],
                                                  ref["excerpts"], paths, proof[1]])
        else:
            ref["excerpts"][0] = row
        store._conv_path(cid).write_text(json.dumps(record), encoding="utf-8")
    before = store._conv_path(cid).read_bytes()
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    checker = reopened._current_evidence_checker(reopened.get(cid)["task_steps"],
        authorize_documents_search=True, documents_folder=str(directory))
    assert checker(first) is (mutation == "unchanged")
    evaluated = reopened.evaluate_bound_step(cid, step_id=first, authorize_documents_search=True,
                                              documents_folder=str(directory))["evaluation"]
    assert evaluated["receipt_verified"] is (mutation == "unchanged")
    denied = reopened.evaluate_bound_step(cid, step_id=first)["evaluation"]
    assert not denied["receipt_verified"]
    wrong = tmp_path / "wrong"
    wrong.mkdir()
    assert not reopened.evaluate_bound_step(cid, step_id=first, authorize_documents_search=True,
                                           documents_folder=str(wrong))["evaluation"]["receipt_verified"]
    assert reopened._conv_path(cid).read_bytes() == before
    replay = {"step_id": first, "expected_revision": record["checkpoint_revision"] - 1,
              "execution_id": result["receipt"]["execution_id"], **grants}
    if mutation == "unchanged":
        assert reopened.execute_verified_bound_step(cid, **replay)["idempotent"]
        assert reopened.execute_verified_bound_step(cid, step_id=child,
            expected_revision=record["checkpoint_revision"], **grants)["verified"]
    else:
        with pytest.raises(ContinuityError, match="evidence|prerequisite"):
            reopened.execute_verified_bound_step(cid, **replay)
        with pytest.raises(ContinuityError, match="evidence|prerequisite"):
            reopened.execute_verified_bound_step(cid, step_id=child,
                expected_revision=record["checkpoint_revision"], **grants)
        assert reopened._conv_path(cid).read_bytes() == before


@pytest.mark.parametrize("count", [2, 9])
@pytest.mark.parametrize("binding,mutation", [
    ("both", "transplant"), ("fingerprint", "transplant"),
    ("label", "transplant"), ("legacy", "unchanged"),
    ("both", "unchanged"), ("fingerprint", "unchanged"), ("label", "unchanged"),
    ("both", "wrong_ref"), ("both", "wrong_hit"),
])
def test_reopened_document_binding_scope(store, tmp_path, monkeypatch, count, binding, mutation):
    """A fresh grant does not rebind the original saved task's source identity."""
    import copy
    from project_guardian import local_documents_search as docs
    from project_guardian.conversation_continuity import _compact_document_digest

    a = tmp_path / "A" / "scope"
    b = tmp_path / "B" / ("different" if binding == "label" else "scope")
    for directory, marker in ((a, "ORIGINAL"), (b, "SUBSTITUTE")):
        directory.mkdir(parents=True)
        (directory / "fixture.txt").write_text("\n".join(
            f"price: {marker} {i:02d} " + "x" * 500 for i in range(count)), encoding="utf-8")
        (directory / "review.txt").write_text("review task", encoding="utf-8")
    assert docs.folder_fingerprint(str(a)) != docs.folder_fingerprint(str(b))

    def execute_source(directory, identity_fields):
        goal = "Read prices then review"
        cid = store.create(objective=goal)["conversation_id"]
        plan = store.commit_operator_task_state(cid, expected_revision=0,
            plan_context={"objective": goal, "constraints": []},
            validated_steps=[{"capability": "local.documents.search", "expected_outcome": "Read prices"},
                             {"capability": "local.documents.search", "expected_outcome": "Review", "depends_on": [0]}])
        first, child = [s["step_id"] for s in plan["conversation"]["task_steps"]]
        for step, query in ((first, "price"), (child, "review task")):
            fields = identity_fields if step == first else {}
            store.bind_operator_step(cid, step_id=step, expected_revision=store.get(cid)["checkpoint_revision"],
                capability="local.documents.search", arguments={"query": query, **fields})
        grants = {"authorize_documents_search": True, "authorize_record_completion": True,
                  "documents_folder": str(directory)}
        result = store.execute_verified_bound_step(cid, step_id=first,
            expected_revision=store.get(cid)["checkpoint_revision"], **grants)
        assert result["verified"]
        return cid, first, child, result

    fields = {}
    if binding in ("both", "fingerprint"):
        fields["folder_fingerprint"] = docs.folder_fingerprint(str(a))
    if binding in ("both", "label"):
        fields["folder_label"] = a.name
    cid, first, child, result = execute_source(a, fields)
    original = store.get(cid)
    record = copy.deepcopy(original)
    step = record["task_steps"][0]
    ref = step["result_reference"]
    if mutation == "transplant":
        bid, _, _, _ = execute_source(b, {})
        donor = store.get(bid)["task_steps"][0]
        for key in ("folder_fingerprint", "folder_label", "excerpts"):
            ref[key] = copy.deepcopy(donor["result_reference"][key])
        if count > 6:
            step["execution_history"][-1]["verification_tail"] = copy.deepcopy(
                donor["execution_history"][-1]["verification_tail"])
    elif mutation == "wrong_ref":
        ref["folder_label"] = "incorrect"
        if count > 6:
            proof = step["execution_history"][-1]["verification_tail"]
            proof[2] = _compact_document_digest([ref["folder_fingerprint"], ref["folder_label"],
                ref["excerpts"], docs.expand_document_tail_paths(proof[0]), proof[1]])
    elif mutation == "wrong_hit":
        if count > 6:
            # Compact rows inherit the reference scope: change its fingerprint
            # and recompute the manifest to keep it internally consistent.
            ref["folder_fingerprint"] = docs.folder_fingerprint(str(b))
            proof = step["execution_history"][-1]["verification_tail"]
            proof[2] = _compact_document_digest([ref["folder_fingerprint"], ref["folder_label"],
                ref["excerpts"], docs.expand_document_tail_paths(proof[0]), proof[1]])
        else:
            ref["excerpts"][0]["folder_label"] = "incorrect"

    assert step["arguments"] == original["task_steps"][0]["arguments"]
    store._conv_path(cid).write_text(json.dumps(record), encoding="utf-8")
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    requested = b if mutation == "transplant" else a
    grants = {"authorize_documents_search": True, "authorize_record_completion": True,
              "documents_folder": str(requested)}
    replay = {"step_id": first, "expected_revision": record["checkpoint_revision"] - 1,
              "execution_id": result["receipt"]["execution_id"], **grants}

    def snapshot():
        return {p: p.read_bytes() for p in tmp_path.rglob("*.json")}
    before = snapshot()
    reads, tails = [], []
    read, tail = docs._read_bounded, docs.reconstruct_document_tail
    def spy_read(*args, **kwargs):
        reads.append(args[0])
        return read(*args, **kwargs)
    def spy_tail(*args, **kwargs):
        tails.append(True)
        return tail(*args, **kwargs)
    with monkeypatch.context() as scoped:
        scoped.setattr(docs, "_read_bounded", spy_read)
        scoped.setattr(docs, "reconstruct_document_tail", spy_tail)
        good = mutation == "unchanged"
        current = reopened._current_evidence_checker(reopened.get(cid)["task_steps"],
            authorize_documents_search=True, documents_folder=str(requested))
        assert current(first) is good
        evaluated = reopened.evaluate_bound_step(cid, step_id=first, authorize_documents_search=True,
            documents_folder=str(requested))["evaluation"]
        assert evaluated["receipt_verified"] is good
        projection = reopened.chat_summaries(cid, authorize_documents_search=True, documents_folder=str(requested))
        assert (first not in projection["stale_step_ids"]) is good
        if not good:
            with pytest.raises(ContinuityError, match="evidence|prerequisite"):
                reopened.execute_verified_bound_step(cid, **replay)
            with pytest.raises(ContinuityError, match="evidence|prerequisite"):
                reopened.execute_verified_bound_step(cid, step_id=child,
                    expected_revision=record["checkpoint_revision"], **grants)
            assert reads == [] and tails == []
        else:
            assert reopened.execute_verified_bound_step(cid, **replay)["idempotent"]
        assert snapshot() == before
        reads.clear()
        tails.clear()
        assert not reopened.evaluate_bound_step(cid, step_id=first)["evaluation"]["receipt_verified"]
        assert reads == [] and tails == []
    # Restore the synthetic fixture's original genuine persisted record only;
    # the actual program must never rewrite the corrupt evidence automatically.
    store._conv_path(cid).write_text(json.dumps(original), encoding="utf-8")
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    assert not reopened.evaluate_bound_step(cid, step_id=first, authorize_documents_search=True,
        documents_folder=str(b))["evaluation"]["receipt_verified"]
    assert reopened.evaluate_bound_step(cid, step_id=first, authorize_documents_search=True,
        documents_folder=str(a))["evaluation"]["receipt_verified"]
    assert reopened.execute_verified_bound_step(cid, step_id=child,
        expected_revision=original["checkpoint_revision"], authorize_documents_search=True,
        authorize_record_completion=True, documents_folder=str(a))["verified"]
