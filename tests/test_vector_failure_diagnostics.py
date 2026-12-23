"""Vector diagnostic privacy through actual disposable memory and recovery paths."""
import ast
import builtins
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_memory_embedding_local_boundary import mv, vector, TEXT, offline
from tests.test_vector_generation_publication import (
    NEW, persisted_faiss, state, assert_fenced,
)
from tests.test_guardian_pending_rebuild_authority import recovery

MARKER = "SYNTH_VECTOR_PRIVATE_"
PAYLOAD = MARKER + "text " + MARKER + "query " + MARKER + "id " + MARKER + "path"


class PrivateFault(OSError):
    def __init__(self):
        super().__init__(PAYLOAD)
        self.formatted = []

    def __str__(self):
        self.formatted.append("str")
        return PAYLOAD

    def __repr__(self):
        self.formatted.append("repr")
        return PAYLOAD

    def fail(self, *args, **kwargs):
        raise self


def clean(caplog, capsys, fault=None, *diagnostics):
    """Exercise formatted sinks as well as raw exception formatting side effects."""
    stdout, stderr = capsys.readouterr()
    surfaces = caplog.text + stdout + stderr + json.dumps(diagnostics)
    exposed = MARKER in surfaces
    formatted = fault.formatted if fault is not None else []
    assert not exposed and not formatted, (exposed, formatted)
    assert not any(r.exc_info or r.stack_info for r in caplog.records
                   if r.name in {"project_guardian.memory_vector",
                                 "project_guardian.memory_cleanup",
                                 "project_guardian.core"})


def status(memory):
    # Execute the exact status projection, without importing/starting Guardian.
    path = Path(__file__).resolve().parents[1] / "project_guardian" / "core.py"
    cls = next(n for n in ast.parse(path.read_text(encoding="utf-8")).body
               if isinstance(n, ast.ClassDef) and n.name == "GuardianCore")
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                  and n.name == "get_startup_operational_state")
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    scope = {"__package__": "project_guardian", "time": time}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, method], type_ignores=[])),
                 str(path), "exec"), scope)
    return scope[method.name](SimpleNamespace(memory=memory, config={"memory_filepath": "configured-primary"},
                                              get_planner_runtime_status=lambda: {}))


@pytest.mark.parametrize("lazy", [False, True])
@pytest.mark.parametrize("target", ["index", "metadata"])
@pytest.mark.parametrize("mode", ["unreadable", "corrupt"])
def test_load_failure_preserves_bytes(tmp_path, monkeypatch, caplog, capsys, lazy, target, mode):
    v = vector(tmp_path)
    assert v.add_memory(TEXT, priority=0.9) == 0
    fault = PrivateFault()
    if mode == "corrupt":
        Path(getattr(v, target + "_path")).write_text("{broken")
    before = state(v)
    real_open = builtins.open

    def selective_open(path, mode="r", *args, **kwargs):
        if os.fspath(path) == v.metadata_path and mode == "r":
            fault.fail()
        return real_open(path, mode, *args, **kwargs)

    caplog.set_level("DEBUG", logger=mv.__name__)
    caplog.clear()
    with monkeypatch.context() as patch:
        if mode == "unreadable":
            if target == "index":
                patch.setattr(mv.faiss, "read_index", fault.fail)
            else:
                patch.setattr(mv, "open", selective_open, raising=False)
        failed = mv.VectorMemory(8, v.index_path, v.metadata_path, lazy=lazy)
        failed.load_if_needed()
    assert failed.last_rebuild_result == "failed"
    assert failed.last_rebuild_reason == (
        "faiss_index_corrupt_or_unreadable" if target == "index" else "metadata_corrupt_or_unreadable")
    assert failed.last_rebuild_error
    assert failed.degraded and failed.rebuild_pending and not failed._generation_verified
    assert_fenced(failed)
    assert state(failed) == before
    clean(caplog, capsys, fault, failed.last_rebuild_error, failed.get_stats())
    assert failed.rebuild_from_memories([{"thought": NEW}])["vector_rebuild_success"]
    reopened = vector(tmp_path)
    assert reopened._compatible_space() and reopened.search(NEW)[0]["text"] == NEW


def test_success_diagnostics_no_path_or_id(tmp_path, caplog, capsys):
    caplog.set_level("DEBUG", logger=mv.__name__)
    directory = tmp_path / (MARKER + "vector-directory")
    v = vector(directory)
    assert v.add_memory(TEXT, priority=0.9) == 0
    v._save_index()
    reopened = vector(directory)
    assert reopened.get_by_id(0)["text"] == TEXT
    assert reopened.search(TEXT)[0]["text"] == TEXT
    assert "Loaded existing FAISS index" in caplog.text
    assert "Saved FAISS index" in caplog.text
    assert "to vector store" in caplog.text
    assert "Added memory 0" not in caplog.text
    clean(caplog, capsys)
    reopened.clear()
    assert vector(directory)._compatible_space() and vector(directory).index.ntotal == 0


@pytest.mark.parametrize("operation", ["save_index", "save_metadata", "add", "search", "rebuild"])
def test_handled_vector_failure(tmp_path, monkeypatch, caplog, capsys, operation):
    v = vector(tmp_path)
    assert v.add_memory(TEXT, priority=0.9) == 0
    before = state(v)
    fault = PrivateFault()
    caplog.set_level("DEBUG", logger=mv.__name__)
    caplog.clear()
    result = None
    with monkeypatch.context() as patch:
        if operation == "save_index":
            patch.setattr(v, "_atomic_write_faiss", fault.fail)
            v._save_index()
        elif operation == "save_metadata":
            patch.setattr(v, "_atomic_write_json", fault.fail)
            v._save_metadata()
            assert sum("Failed to save metadata" in r.message for r in caplog.records) == 3
        elif operation == "add":
            patch.setattr(v.index, "add", fault.fail)
            assert v.add_memory(NEW, priority=0.9) is None
        elif operation == "search":
            patch.setattr(v.index, "search", fault.fail)
            assert v.search(TEXT) == []
        else:
            patch.setattr(v, "_atomic_write_faiss", fault.fail)
            result = v.rebuild_from_memories([{"thought": NEW}])
            assert result["vector_rebuild_status"] == "failed"
            assert result["vector_rebuild_success"] is False
            assert result["metadata_before"] == result["metadata_after"] == 1
            assert result["faiss_before"] == result["faiss_after"] == 1
            assert result["error"] and result["error"] == v.last_rebuild_error
            assert v.last_rebuild_reason == "persist failed"
    assert state(v) == before
    if operation in ("add", "rebuild"):
        assert v.degraded and v.rebuild_pending and not v._generation_verified
        assert_fenced(v)
    else:
        assert v._compatible_space()
    clean(caplog, capsys, fault, result, v.last_rebuild_error)
    assert v.rebuild_from_memories([{"thought": NEW}])["vector_rebuild_success"]
    assert vector(tmp_path).search(NEW)[0]["text"] == NEW


@pytest.mark.parametrize("mode", ["persist", "exception", "metric"])
def test_guardian_recovery_result_and_status(recovery, monkeypatch, caplog, capsys, mode):
    memory = recovery.memory
    v = memory.vector_memory
    v.rebuild_pending = True
    before = state(v)
    primary_before = recovery.path.read_bytes()
    fault = PrivateFault()
    with monkeypatch.context() as patch:
        if mode == "persist":
            patch.setattr(v, "_atomic_write_faiss", fault.fail)
        elif mode == "exception":
            patch.setattr(v, "rebuild_from_memories", fault.fail)
        else:
            patch.setattr(v, "rebuild_from_memories", lambda *a: {
                "vector_rebuild_status": "failed", "vector_rebuild_success": False, "error": PAYLOAD})
        result = recovery.run(memory)
    assert result["attempted"] and not result["success"] and not result["skipped"]
    assert result["reason"] == ("exception" if mode == "exception" else "failed")
    assert result["error"] and result["memory_count"] == 1
    projected = status(memory)
    assert projected["last_vector_rebuild_result"] == "failed"
    assert projected["last_vector_rebuild_error"] == result["error"]
    assert projected["vector_rebuild_pending"] and projected["resolved_memory_filepath"] == "configured-primary"
    assert recovery.path.read_bytes() == primary_before and state(v) == before
    clean(caplog, capsys, fault, result, projected)
    assert v.rebuild_from_memories(memory.memory_log)["vector_rebuild_success"]
    assert recovery.reopen().vector_memory._compatible_space()


@pytest.mark.parametrize("mode", ["persist", "exception", "metric"])
def test_cleanup_preserves_primary_commit(recovery, monkeypatch, caplog, capsys, mode):
    memory = recovery.memory
    v = memory.vector_memory
    primary = memory.json_memory
    # Add an old, low-priority record through primary authority.
    primary.memory_log[0]["time"] = (datetime.now() - timedelta(days=100)).isoformat()
    primary.memory_log[0]["priority"] = 0.1
    assert primary._save() is True
    memory.remember(NEW, "fact", 0.9)
    before = state(v)
    fault = PrivateFault()
    with monkeypatch.context() as patch:
        if mode == "persist":
            patch.setattr(v, "_atomic_write_faiss", fault.fail)
        elif mode == "exception":
            patch.setattr(v, "_reconcile_with_memories", fault.fail)
        else:
            patch.setattr(v, "_reconcile_with_memories", lambda *a: {
                "vector_rebuild_status": "failed", "vector_rebuild_success": False, "error": PAYLOAD,
                "metadata_after": 2, "faiss_after": 2})
        result = memory.consolidate(max_memories=1, keep_recent_days=30)
    assert result["persisted"] and result["action"] == "consolidated" and result["removed"] == 1
    assert result["vector_rebuild_status"] == "failed" and result["vector_rebuild_success"] is False
    assert result["error"] and v.degraded and state(v) == before
    assert recovery.reopen().memory_log == memory.memory_log
    assert memory.memory_log[0]["thought"] == NEW
    clean(caplog, capsys, fault, result, v.last_rebuild_error)


@pytest.mark.parametrize("operation", ["add", "search"])
def test_enhanced_primary_fallback(recovery, monkeypatch, caplog, capsys, operation):
    memory = recovery.memory
    v = memory.vector_memory
    before = state(v)
    fault = PrivateFault()
    with monkeypatch.context() as patch:
        if operation == "add":
            patch.setattr(v.index, "add", fault.fail)
            memory.remember(NEW, "fact", 0.9)
            assert len(recovery.reopen().memory_log) == 2
        else:
            patch.setattr(v.index, "search", fault.fail)
        results = memory.search_memories(TEXT)
    assert results and all(r["search_method"] == "keyword" for r in results)
    assert any(r["thought"] == TEXT for r in results)
    assert state(v) == before
    assert memory.get_memory_state()["memory_count_authoritative"]
    clean(caplog, capsys, fault)


def test_explicit_outcome_and_caller_owned_clear_error(recovery, monkeypatch, caplog, capsys):
    v = recovery.memory.vector_memory
    v.record_rebuild_outcome("failed", "operator diagnostic", "explicit detail")
    assert status(recovery.memory)["last_vector_rebuild_error"] == "explicit detail"
    fault = PrivateFault()
    before = state(v)
    monkeypatch.setattr(v, "_atomic_write_faiss", fault.fail)
    with pytest.raises(PrivateFault) as caught:
        v.clear()
    assert caught.value is fault
    assert v.degraded and v.rebuild_pending and not v._generation_verified
    assert state(v) == before
    clean(caplog, capsys, fault)


@pytest.mark.parametrize("operation", ["status", "add", "recall", "statistics"])
def test_enhanced_boundary_fixed_diagnostics(recovery, monkeypatch, caplog, capsys, operation):
    memory = recovery.memory
    v = memory.vector_memory
    # Class names are not fixed diagnostic identifiers either.
    fault = type(MARKER + "FaultType", (PrivateFault,), {})()
    with monkeypatch.context() as patch:
        if operation == "status":
            patch.setattr(v, "_compatible_space", fault.fail)
            st = memory.get_memory_state()
            assert st["vector_recall_status"] == "unavailable"
        elif operation == "add":
            patch.setattr(v, "add_memory", fault.fail)
            memory.remember(NEW, "fact", 0.9)
            assert len(recovery.reopen().memory_log) == 2
        elif operation == "recall":
            patch.setattr(v, "search", fault.fail)
            assert memory.semantic_search(TEXT)[0]["search_method"] == "keyword"
        else:
            patch.setattr(v, "get_stats", fault.fail)
            assert memory.get_memory_stats()["memory_count_authoritative"]
    clean(caplog, capsys, fault)


@pytest.mark.parametrize("caller", ["guardian", "cleanup"])
def test_unrecognized_metric_diagnostics_are_not_forwarded(recovery, monkeypatch, caplog, capsys, caller):
    memory = recovery.memory
    v = memory.vector_memory
    v.rebuild_pending = True
    metrics = {"vector_rebuild_status": PAYLOAD, "vector_rebuild_success": False,
               "error": PAYLOAD, "metadata_after": 1, "faiss_after": 1}
    if caller == "guardian":
        monkeypatch.setattr(v, "rebuild_from_memories", lambda *a: metrics)
        result = recovery.run(memory)
        assert not result["success"]
    else:
        from project_guardian.memory_cleanup import MemoryCleanup
        monkeypatch.setattr(v, "_reconcile_with_memories", lambda *a: metrics)
        result = MemoryCleanup(memory)._reconcile_vector(v, memory.memory_log)
        assert not result["vector_rebuild_success"]
    clean(caplog, capsys, None, result, v.last_rebuild_reason, v.last_rebuild_error)


def _cleanup_pair(recovery):
    """Create an old removable primary row and a recent retained row."""
    memory = recovery.memory
    primary = memory.json_memory
    primary.memory_log[0]["time"] = (datetime.now() - timedelta(days=100)).isoformat()
    primary.memory_log[0]["priority"] = 0.1
    assert primary._save() is True
    memory.remember(NEW, "fact", 0.9)
    assert memory.vector_memory._compatible_space()
    return memory, memory.vector_memory


@pytest.mark.parametrize("case", [
    "invalid", "private_status", "exception_status", "missing_status",
    "failed_true", "deferred_true", "rebuilt_false", "not_applicable_false",
    "rebuilt_private_error", "not_applicable_private_error",
])
def test_cleanup_rejects_contradictory_diagnostic_success(recovery, monkeypatch, caplog, capsys, case):
    memory, v = _cleanup_pair(recovery)
    before = state(v)
    fault = PrivateFault()
    metrics = {"vector_rebuild_status": "invalid",
               "vector_rebuild_success": True, "error": PAYLOAD,
               "metadata_after": 2, "faiss_after": 2}
    if case == "private_status":
        metrics["vector_rebuild_status"] = PAYLOAD
    elif case == "exception_status":
        metrics["vector_rebuild_status"] = fault
    elif case == "missing_status":
        del metrics["vector_rebuild_status"]
        metrics["error"] = None
    elif case in ("failed_true", "deferred_true"):
        metrics["vector_rebuild_status"] = case.removesuffix("_true")
    elif case in ("rebuilt_false", "not_applicable_false"):
        metrics.update(vector_rebuild_status=case.removesuffix("_false"),
                       vector_rebuild_success=False, error=None)
    elif case.endswith("_private_error"):
        metrics["vector_rebuild_status"] = case.removesuffix("_private_error")

    monkeypatch.setattr(v, "_reconcile_with_memories", lambda *a: metrics)
    result = memory.consolidate(max_memories=1, keep_recent_days=30)
    assert result["persisted"] and result["removed"] == 1
    assert result["metadata_before"] == result["metadata_after"] == 2
    assert result["faiss_before"] == result["faiss_after"] == 2
    assert state(v) == before
    assert recovery.reopen().memory_log == memory.memory_log
    assert memory.memory_log[0]["thought"] == NEW
    expected = "deferred" if case == "deferred_true" else "failed"
    assert result["vector_rebuild_status"] == expected
    assert result["vector_rebuild_success"] is False
    assert result["error"]
    assert v.degraded
    assert v.rebuild_pending is (expected == "deferred")
    assert v._generation_verified  # Original bytes were not republished.
    assert not memory.get_memory_state()["vector_count_authoritative"]
    assert memory.search_memories(NEW)[0]["search_method"] == "keyword"
    clean(caplog, capsys, fault, result, v.last_rebuild_reason, v.last_rebuild_error)


@pytest.mark.parametrize("mode", ["rebuilt", "not_applicable", "deferred"])
def test_cleanup_legitimate_diagnostic_outcomes(recovery, monkeypatch, caplog, capsys, mode):
    memory, v = _cleanup_pair(recovery)
    before = state(v)
    with monkeypatch.context() as patch:
        if mode == "not_applicable":
            patch.setattr(mv, "FAISS_AVAILABLE", False)
        elif mode == "deferred":
            patch.setattr(mv, "VECTOR_REBUILD_SAFE_MAX", 0)
        result = memory.consolidate(max_memories=1, keep_recent_days=30)
    assert result["persisted"] and result["removed"] == 1
    assert result["vector_rebuild_status"] == mode
    assert result["vector_rebuild_success"] is (mode != "deferred")
    assert recovery.reopen().memory_log == memory.memory_log
    if mode == "rebuilt":
        assert result["error"] is None
        assert result["metadata_before"] == result["faiss_before"] == 2
        assert result["metadata_after"] == result["faiss_after"] == 1
        assert v._compatible_space() and not v.degraded and not v.rebuild_pending
        reopened = recovery.reopen()
        assert reopened.vector_memory._compatible_space()
        assert reopened.semantic_search(NEW)[0]["thought"] == NEW
    else:
        assert state(v) == before
        assert result["metadata_before"] == result["metadata_after"] == 2
        assert result["faiss_before"] == result["faiss_after"] == 2
        if mode == "deferred":
            assert v.degraded and v.rebuild_pending
            assert result["error"] == "kept set exceeded safe rebuild threshold (1>0); rebuild deferred"
        else:
            assert result["error"] is None and not v.degraded and not v.rebuild_pending
    clean(caplog, capsys, None, result, v.last_rebuild_reason, v.last_rebuild_error)
