"""Exact incremental primary binding using real stores and offline persisted FAISS."""
import threading

import pytest

from tests.test_memory_embedding_local_boundary import mv, TEXT, offline
from tests.test_vector_generation_publication import persisted_faiss
from tests.test_enhanced_recall_consumer import capability_hints


@pytest.fixture
def store(tmp_path, persisted_faiss, monkeypatch):
    from project_guardian import memory_noise
    monkeypatch.setattr(memory_noise, "routine_autonomy_remember_suppressed", lambda *a: False)
    cfg = {"vector_dim": 8, "index_path": str(tmp_path / "index"),
           "metadata_path": str(tmp_path / "metadata")}
    def reopen():
        return mv.EnhancedMemoryCore(str(tmp_path / "primary.json"), vector_config=cfg)
    return reopen(), reopen


def test_incremental_reopen_reaches_consumer_without_rebuild(store):
    memory, reopen = store
    supplied = {"nested": {"source": "first"}}
    assert memory.remember(TEXT, "fact", 0.9, supplied) is None
    supplied["nested"]["source"] = "caller changed"
    memory.remember(TEXT, "fact", 0.9, {"nested": {"source": "second"}})
    primary = memory.json_memory.dump_all()
    assert len(primary) == 2
    assert primary[0]["metadata"]["nested"]["source"] == "first"
    memory = reopen()
    assert memory.vector_memory._compatible_space()
    assert [(r["timestamp"], r["metadata"]) for r in memory.vector_memory.metadata] == [
        (r["time"], r["metadata"]) for r in primary]
    rows = memory.search_memories("lighthouse", limit=2)
    assert len(rows) == 2 and all(r["search_method"] == "semantic" for r in rows)
    assert capability_hints(memory) == [TEXT, TEXT]
    rows[0]["metadata"]["nested"]["source"] = "result changed"
    assert memory.json_memory.dump_all()[0]["metadata"]["nested"]["source"] == "first"
    assert memory.vector_memory.metadata[0]["metadata"]["nested"]["source"] == "first"


def test_receipt_detached_and_boolean_contract(store):
    memory, _ = store
    primary = memory.json_memory
    receipt = primary._remember_with_receipt(TEXT, "fact", 0.9, {"nested": [1]})
    assert receipt == primary.dump_all()[0]
    receipt["metadata"]["nested"].append(2)
    assert primary.dump_all()[0]["metadata"]["nested"] == [1]
    assert primary._remember_with_outcome(TEXT + " second", "fact", 0.9, {}) is True
    assert primary.remember(TEXT + " third", priority=0.9) is None


def test_interleaved_commit_and_eviction_cannot_misbind(store, monkeypatch):
    memory, reopen = store
    memory.json_memory.max_memories = 1
    entered, release = threading.Event(), threading.Event()
    actual_add = memory.vector_memory.add_memory
    errors = []
    def delayed_add(**kwargs):
        if kwargs["metadata"]["source"] == "first":
            entered.set()
            assert release.wait(5)
        return actual_add(**kwargs)
    monkeypatch.setattr(memory.vector_memory, "add_memory", delayed_add)
    def first():
        try:
            memory.remember(TEXT, "fact", 0.9, {"source": "first"})
        except BaseException as exc:
            errors.append(exc)
    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert entered.wait(5)
        first_record = memory.json_memory.dump_all()[0].copy()
        memory.remember(TEXT, "fact", 0.9, {"source": "second"})
        second_record = memory.json_memory.dump_all()[0].copy()
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive() and not errors
    memory = reopen()
    derived = {r["metadata"]["source"]: r for r in memory.vector_memory.metadata}
    assert derived["first"]["timestamp"] == first_record["time"]
    assert derived["second"]["timestamp"] == second_record["time"]
    assert len(memory.json_memory.dump_all()) == 1
    rows = memory.search_memories("lighthouse", limit=2)
    assert len(rows) == 1 and rows[0]["search_method"] == "keyword"
    assert rows[0]["metadata"]["source"] == "second"


def test_failed_or_suppressed_commit_never_adds_and_optional_failure_preserves_primary(store, monkeypatch):
    from project_guardian import startup_runtime_guard
    memory, reopen = store
    primary = memory.json_memory
    vector = memory.vector_memory
    with monkeypatch.context() as patch:
        patch.setattr(startup_runtime_guard, "should_skip_nonessential_remember", lambda *a: True)
        assert memory.remember(TEXT, priority=0.9) is None
        assert primary._remember_with_outcome(TEXT, "fact", 0.9, {}) is False
    with monkeypatch.context() as patch:
        patch.setattr(primary, "_save", lambda: False)
        with pytest.raises(RuntimeError):
            memory.remember(TEXT, priority=0.9)
    assert primary.dump_all() == [] and vector.metadata == []
    def fail(**kwargs):
        raise OSError("synthetic optional fault")
    monkeypatch.setattr(vector, "add_memory", fail)
    assert memory.remember(TEXT, priority=0.9) is None
    assert reopen().json_memory.dump_all()[0]["thought"] == TEXT
    assert reopen().search_memories("lighthouse")[0]["search_method"] == "keyword"
