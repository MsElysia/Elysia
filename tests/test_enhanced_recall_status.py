"""Focused execution of the actual status methods with controlled boundaries."""
import ast
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def engine():
    source = Path(__file__).resolve().parents[1] / "project_guardian" / "memory_vector.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EnhancedMemoryCore")
    cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in {"get_memory_state", "get_memory_stats"}]
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    scope = {"logger": logging.getLogger(__name__)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, cls], type_ignores=[])), str(source), "exec"), scope)
    obj = scope["EnhancedMemoryCore"]()
    obj.embeddings_deferred = False
    primary = {"memory_count": 7, "memory_count_authoritative": True}
    obj.json_memory = SimpleNamespace(
        get_memory_state=lambda load_if_needed=False: dict(primary),
        get_memory_stats=lambda: {"total_memories": primary["memory_count"], "categories": {"fact": 7}},
    )
    vm = SimpleNamespace(_metadata_io_lock=threading.RLock(), loaded=True, degraded=False,
                         rebuild_pending=False, index=SimpleNamespace(ntotal=2), metadata=[{}, {}],
                         embedding_status={"available": True}, _compatible_space=lambda: True,
                         load_if_needed=lambda: None,
                         get_stats=lambda: {"total_memories": 2, "categories": {"note": 2}, "index_size": 2})
    obj.vector_memory = vm
    return obj, vm, primary


@pytest.mark.parametrize("mode,status,count", [
    ("healthy", "query_verification_required", 2),
    ("degraded", "unverified_generation", None),
    ("pending", "unverified_generation", None),
    ("unverified", "unverified_generation", None),
    ("unloaded", "unloaded", None),
    ("disabled", "disabled", None),
    ("embedding_unavailable", "embedding_unavailable", 2),
    ("primary_unavailable", "primary_unavailable", 2),
])
def test_counts_and_status(engine, mode, status, count):
    obj, vm, primary = engine
    if mode == "degraded":
        vm.degraded = True
    elif mode == "pending":
        vm.rebuild_pending = True
    elif mode == "unverified":
        vm._compatible_space = lambda: False
    elif mode == "unloaded":
        vm.loaded = False
    elif mode == "disabled":
        obj.vector_memory = None
    elif mode == "embedding_unavailable":
        vm.embedding_status["available"] = False
    elif mode == "primary_unavailable":
        primary.update(memory_count=None, memory_count_authoritative=False)
    result = obj.get_memory_stats()
    assert result["total_memories"] == primary["memory_count"]
    assert result["categories"] == {"fact": 7}
    assert result["vector_memory_count"] == count
    assert result["vector_count_authoritative"] is (count is not None)
    assert result["vector_recall_status"] == status
    if count is None:
        assert result["index_size"] is None
    else:
        assert result["vector_categories"] == {"note": 2}


def test_optional_failures_do_not_hide_primary(engine):
    obj, vm, _ = engine
    def fail():
        raise OSError("synthetic vector failure")
    vm.load_if_needed = fail
    vm.get_stats = fail
    state = obj.get_memory_state(load_if_needed=True)
    assert state["memory_count"] == 7
    assert state["vector_recall_status"] == "unavailable"
    assert state["vector_count_authoritative"] is False
    assert obj.get_memory_stats()["total_memories"] == 7


def test_nonforcing_status_does_not_load(engine):
    obj, vm, _ = engine
    calls = []
    vm.load_if_needed = lambda: calls.append(True)
    vm.loaded = False
    obj.get_memory_stats()
    assert calls == []


def test_deferred_status_does_not_force_vector_load(engine):
    obj, vm, _ = engine
    obj.embeddings_deferred = True
    vm.loaded = False
    calls = []
    vm.load_if_needed = lambda: calls.append(True)
    state = obj.get_memory_state(load_if_needed=True)
    assert state["vector_recall_status"] == "startup_deferred"
    assert state["vector_count_authoritative"] is False
    assert state["memory_count"] == 7
    assert not calls
