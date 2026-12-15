"""Guardian pending recovery must not mistake unavailable history for empty history."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_memory_embedding_local_boundary import mv, TEXT, offline
from tests.test_vector_generation_publication import persisted_faiss, state


@pytest.fixture
def recovery(tmp_path, persisted_faiss, monkeypatch):
    from project_guardian import startup_runtime_guard
    monkeypatch.setattr(startup_runtime_guard, "startup_memory_thin_mode_active", lambda *a: False)
    config = {"vector_dim": 8, "index_path": str(tmp_path / "index"),
              "metadata_path": str(tmp_path / "metadata")}
    path = tmp_path / "primary.json"

    def reopen():
        return mv.EnhancedMemoryCore(str(path), vector_config=config)

    source = Path(__file__).resolve().parents[1] / "project_guardian" / "core.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GuardianCore")
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                  and n.name == "rebuild_vector_memory_if_pending")
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    scope = {"__package__": "project_guardian"}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, method], type_ignores=[])),
                 str(source), "exec"), scope)

    def run(memory, **flags):
        return scope[method.name](SimpleNamespace(memory=memory, **flags))

    memory = reopen()
    memory.remember(TEXT, "fact", 0.9, {"source": "current"})
    assert memory.vector_memory._compatible_space()
    return SimpleNamespace(memory=memory, reopen=reopen, run=run, path=path)


@pytest.mark.parametrize("mode", ["corrupt_primary", "legacy", "corrupt_index",
                                 "corrupt_metadata", "missing_receipt", "changed_primary"])
def test_unavailable_or_unverified_preserves_original_bytes(recovery, mode):
    memory = recovery.memory
    vm = memory.vector_memory
    if mode == "corrupt_primary":
        recovery.path.write_text("{broken")
    elif mode == "legacy":
        Path(vm.metadata_path).write_text(json.dumps([{"text": TEXT}]))
        Path(vm.generation_path).unlink()
    elif mode == "corrupt_index":
        Path(vm.index_path).write_text("{broken")
    elif mode == "corrupt_metadata":
        Path(vm.metadata_path).write_text("{broken")
    elif mode == "missing_receipt":
        Path(vm.generation_path).unlink()
    elif mode == "changed_primary":
        recovery.path.write_text("[]")
    before = state(vm)
    if mode != "changed_primary":
        memory = recovery.reopen()
    memory.vector_memory.rebuild_pending = True
    result = recovery.run(memory)
    assert not result["success"] and not result["attempted"]
    assert state(memory.vector_memory) == before


@pytest.mark.parametrize("mode", ["no_index", "deferred", "startup_guard", "too_many", "not_applicable"])
def test_skip_or_no_false_success(recovery, mode, monkeypatch):
    from project_guardian import startup_runtime_guard
    memory = recovery.memory
    vm = memory.vector_memory
    vm.rebuild_pending = True
    before = state(vm)
    flags = {}
    if mode == "no_index":
        vm.index = None
    elif mode == "deferred":
        flags["deferred_init_running"] = True
    elif mode == "startup_guard":
        monkeypatch.setattr(startup_runtime_guard, "defer_sentence_transformers_for_embed", lambda: True)
    elif mode == "too_many":
        monkeypatch.setattr(mv, "VECTOR_REBUILD_SAFE_MAX", 0)
    else:
        monkeypatch.setattr(vm, "rebuild_from_memories", lambda *a: {
            "vector_rebuild_status": "not_applicable", "vector_rebuild_success": True})
    result = recovery.run(memory, **flags)
    assert not result["success"]
    if mode == "not_applicable":
        assert result["attempted"] and result["reason"] == "not_applicable"
    else:
        assert result["skipped"] and not result["attempted"]
    assert state(vm) == before


@pytest.mark.parametrize("empty", [False, True])
def test_verified_bounded_recovery_reopens(recovery, empty):
    memory = recovery.memory
    if empty:
        memory.json_memory.forget()
    memory.vector_memory.rebuild_pending = True
    result = recovery.run(memory)
    assert result["attempted"] and result["success"] and result["reason"] == "rebuilt"
    assert result["memory_count"] == (0 if empty else 1)
    reopened = recovery.reopen()
    assert reopened.vector_memory._compatible_space()
    assert reopened.vector_memory.index.ntotal == (0 if empty else 1)


def test_optional_embedding_failure_preserves_previous_generation(recovery, monkeypatch):
    memory = recovery.memory
    vm = memory.vector_memory
    vm.rebuild_pending = True
    before = state(vm)
    monkeypatch.setattr(vm, "generate_embedding", lambda *a: None)
    result = recovery.run(memory)
    assert result["attempted"] and not result["success"]
    assert state(vm) == before


@pytest.mark.parametrize("target", ["index", "metadata"])
def test_empty_receipt_does_not_certify_decoder_failure(recovery, monkeypatch, target):
    import builtins
    import os

    vm = recovery.memory.vector_memory
    vm.clear()
    assert vm._compatible_space() and vm.index.ntotal == 0
    before = state(vm)

    def fail(*args, **kwargs):
        raise OSError("synthetic decoder failure")

    real_open = builtins.open

    def selective_open(path, mode="r", *args, **kwargs):
        if os.fspath(path) == vm.metadata_path and mode == "r":
            fail()
        return real_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        if target == "index":
            patch.setattr(mv.faiss, "read_index", fail)
        else:
            # Allow binary hashing of the exact same bytes but fail JSON loading.
            patch.setattr(mv, "open", selective_open, raising=False)
        reopened = recovery.reopen()

    failed = reopened.vector_memory
    assert failed.degraded and failed.rebuild_pending
    assert not failed._generation_verified
    assert not failed._compatible_space()
    assert not failed._automatic_rebuild_generation_eligible()
    assert failed.search(TEXT) == []
    assert failed.get_by_id(0) is None
    assert failed.add_memory(TEXT, priority=0.9) is None
    result = recovery.run(reopened)
    assert not result["attempted"] and not result["success"]
    assert state(failed) == before

    # Deliberate repair, unlike automatic startup recovery, remains possible.
    assert failed.rebuild_from_memories(reopened.memory_log)["vector_rebuild_success"]
    repaired = recovery.reopen().vector_memory
    assert repaired._compatible_space() and repaired.index.ntotal == 1


def test_healthy_empty_receipt_remains_eligible(recovery):
    vm = recovery.memory.vector_memory
    vm.clear()
    reopened = recovery.reopen()
    vm = reopened.vector_memory
    assert vm._compatible_space() and vm.index.ntotal == 0
    assert vm._automatic_rebuild_generation_eligible()
    vm.rebuild_pending = True
    outcome = recovery.run(reopened)
    assert outcome["attempted"] and outcome["success"]
    assert recovery.reopen().vector_memory.index.ntotal == 1
