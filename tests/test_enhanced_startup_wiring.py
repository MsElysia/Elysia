"""Exercise actual enhanced memory and the existing Guardian/launcher entry blocks."""
import ast
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tests.test_memory_embedding_local_boundary import mv, Index, TEXT, loader, offline

ROOT = Path(__file__).resolve().parents[1]


def method_node(path, name):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)


def execute(nodes, scope):
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])),
                 "<actual startup source>", "exec"), scope)


@pytest.fixture
def startup(tmp_path, monkeypatch):
    from project_guardian import startup_runtime_guard
    from project_guardian.memory import MemoryCore
    monkeypatch.setattr(startup_runtime_guard, "startup_memory_thin_mode_active", lambda *a: False)
    def write(idx, path):
        Path(path).write_text(json.dumps({"dim": idx.d, "rows": idx.rows}))
    def read(path):
        payload = json.loads(Path(path).read_text())
        idx = Index(payload["dim"])
        idx.rows = payload["rows"]
        return idx
    monkeypatch.setattr(mv.faiss, "write_index", write)
    monkeypatch.setattr(mv.faiss, "read_index", read, raising=False)
    calls = loader(monkeypatch, lambda t: np.ones(384))
    config = {"index_path": str(tmp_path / "index"), "metadata_path": str(tmp_path / "metadata")}
    filepath = str(tmp_path / "primary.json")
    logger = logging.getLogger(__name__)
    scope = {"__package__": "project_guardian", "logger": logger, "MemoryCore": MemoryCore}
    constructor = method_node("project_guardian/core.py", "__init__")
    block = next(n for n in ast.walk(constructor) if isinstance(n, ast.If)
                 and isinstance(n.test, ast.Name) and n.test.id == "enable_vector")
    def compose(defer=True):
        owner = SimpleNamespace(timeline=None)
        execute([block], dict(scope, self=owner, enable_vector=True, _defer=defer,
                              memory_filepath=filepath, vector_config=config))
        return owner.memory
    def reopen(**kw):
        return mv.EnhancedMemoryCore(filepath, vector_config=config, **kw)
    def immediate(memory):
        start = method_node("elysia.py", "start")
        block = next(n for n in ast.walk(start) if isinstance(n, ast.If)
                     and "not getattr(self.guardian, '_defer_heavy_startup'" in ast.unparse(n.test))
        execute([block], {"self": SimpleNamespace(guardian=SimpleNamespace(memory=memory,
                       _defer_heavy_startup=False))})
    def deferred(memory):
        namespace = dict(scope)
        execute([method_node("project_guardian/core.py", name) for name in
                 ("start_deferred_initialization", "_check_and_cleanup_memory",
                  "rebuild_vector_memory_if_pending")], namespace)
        owner = SimpleNamespace(memory=memory, _defer_heavy_startup=True,
                    _deferred_init_lock=threading.Lock(), config={"memory_cleanup_threshold": 0},
                    deferred_init_running=False, deferred_init_complete=False,
                    deferred_init_failed=False,
                    _ensure_resource_monitor_started_after_deferred=lambda: None)
        owner._check_and_cleanup_memory = lambda: namespace["_check_and_cleanup_memory"](owner)
        owner.rebuild_vector_memory_if_pending = lambda: namespace["rebuild_vector_memory_if_pending"](owner)
        namespace["start_deferred_initialization"](owner)
        return owner
    return SimpleNamespace(compose=compose, reopen=reopen, immediate=immediate,
                           deferred=deferred, calls=calls, config=config, filepath=filepath)


@pytest.mark.parametrize("defer", [True, False])
def test_real_startup_composition_and_incremental_recall(startup, defer):
    memory = startup.compose(defer)
    assert isinstance(memory, mv.EnhancedMemoryCore)
    vm = memory.vector_memory
    assert memory.embeddings_deferred and not vm.loaded
    assert vm.vector_dim == 384 and vm.embedding_model == "all-MiniLM-L6-v2"
    memory.remember(TEXT, priority=0.9)
    memory.load_if_needed()
    assert memory.search_memories("lighthouse")[0]["search_method"] == "keyword"
    assert memory.get_memory_state(True)["vector_recall_status"] == "startup_deferred"
    assert not vm.loaded and not startup.calls and not Path(vm.index_path).exists()
    before = Path(startup.filepath).read_bytes()
    if defer:
        owner = startup.deferred(memory)
        assert owner.deferred_init_complete and not owner.deferred_init_failed
    else:
        startup.immediate(memory)
    assert not memory.embeddings_deferred and vm.loaded and not startup.calls
    assert Path(startup.filepath).read_bytes() == before
    memory.enable_embeddings()
    second = TEXT + " Confirmed today."
    memory.remember(second, priority=0.9)
    assert vm.index.ntotal == 1
    result = memory.search_memories("lighthouse")
    assert result[0]["thought"] == second and result[0]["search_method"] == "semantic"
    assert startup.calls == [{"local_files_only": True, "trust_remote_code": False}]
    reopened = startup.reopen()
    assert reopened.get_memory_count() == 2
    assert reopened.search_memories("lighthouse")[0]["search_method"] == "semantic"


def test_legacy_dimension_is_not_migrated(startup):
    idx, meta = map(Path, (startup.config["index_path"], startup.config["metadata_path"]))
    idx.write_text(json.dumps({"dim": 1536, "rows": [[0.] * 1536]}))
    meta.write_text(json.dumps([{"text": TEXT}]))
    before = idx.read_bytes(), meta.read_bytes()
    memory = startup.compose()
    memory.remember(TEXT, priority=0.9)
    assert startup.deferred(memory).deferred_init_complete
    assert memory.vector_memory.rebuild_pending
    assert memory.search_memories("lighthouse")[0]["search_method"] == "keyword"
    memory.remember(TEXT + " second", priority=0.9)
    assert (idx.read_bytes(), meta.read_bytes()) == before
    assert not Path(str(meta) + ".generation.json").exists()
    assert not startup.calls


def test_failed_primary_startup_stays_deferred(startup):
    Path(startup.filepath).write_text("{broken")
    memory = startup.compose()
    owner = startup.deferred(memory)
    assert owner.deferred_init_failed and not owner.deferred_init_complete
    assert memory.embeddings_deferred and not memory.vector_memory.loaded
    assert not startup.calls and Path(startup.filepath).read_text() == "{broken"


def test_missing_faiss_keeps_primary_usable(startup, monkeypatch):
    monkeypatch.setattr(mv, "FAISS_AVAILABLE", False)
    memory = startup.compose()
    assert memory.vector_memory is None
    memory.remember(TEXT, priority=0.9)
    assert startup.deferred(memory).deferred_init_complete
    assert not memory.embeddings_deferred
    assert memory.search_memories("lighthouse")[0]["search_method"] == "keyword"
    assert startup.reopen().get_memory_count() == 1
    assert not startup.calls


def test_explicit_dimensions_and_standalone_behavior(startup):
    startup.config.update(vector_dim=8, embedding_model="explicit-label")
    memory = startup.reopen()
    assert not memory.embeddings_deferred and memory.vector_memory.loaded
    assert memory.vector_memory.vector_dim == 8
    assert memory.vector_memory.embedding_model == "explicit-label"


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("faiss_available", [False, True])
def test_automatic_health_and_pressure_cleanup_preserve_history(
        startup, monkeypatch, enabled, faiss_available):
    from project_guardian.runtime_health import create_guardian_health_checks, HealthStatus
    from project_guardian.monitoring import SystemMonitor, CLEANUP_REASON_SYSTEM_MEMORY_PRESSURE
    monkeypatch.setattr(mv, "FAISS_AVAILABLE", faiss_available)
    index = Path(startup.config["index_path"])
    metadata = Path(startup.config["metadata_path"])
    receipt = Path(str(metadata) + ".generation.json")
    index.write_text(json.dumps({"dim": 384, "rows": [[9.] * 384]}))
    metadata.write_text(json.dumps([{"text": "legacy row"}]))
    memory = startup.compose()
    memory.remember(TEXT, priority=0.9)
    memory.remember(TEXT + " second", priority=0.9)
    if enabled:
        startup.immediate(memory)
    paths = [Path(startup.filepath), index, metadata, receipt]
    def disk():
        return [p.read_bytes() if p.exists() else None for p in paths]
    before = disk()
    owner = SimpleNamespace(memory=memory, config={"memory_cleanup_threshold": 1})
    result = create_guardian_health_checks(owner)["memory_count"]()
    assert result.status == HealthStatus.WARNING
    assert result.details["no_op_reason"] == "explicit_cleanup_required"
    assert result.details["action_taken"] is False
    monitor = SystemMonitor(memory, owner)
    for reason in ("memory_count_threshold", CLEANUP_REASON_SYSTEM_MEMORY_PRESSURE):
        result = monitor._perform_cleanup(1, reason=reason, system_memory_percent=0.99)
        assert result["outcome"] == "skipped_explicit_cleanup_required"
        assert not result["attempted"] and not result["action_taken"]
        assert result["memory_before"] == result["memory_after"] == 2
        assert result["vector_rebuild_status"] == "not_attempted"
    assert disk() == before and not startup.calls
    if not enabled and faiss_available:
        assert not memory.vector_memory.loaded


@pytest.mark.parametrize("with_monitor", [False, True])
def test_heartbeat_never_unwraps_enhanced_for_automatic_trim(startup, monkeypatch, with_monitor):
    import sys
    from project_guardian import monitoring
    memory = startup.compose()
    memory.remember(TEXT, priority=0.9)
    memory.remember(TEXT + " second", priority=0.9)
    before = Path(startup.filepath).read_bytes()
    # Isolate cleanup behavior from the unrelated heartbeat pulse write.
    monkeypatch.setattr(memory, "remember", lambda *a, **k: None)
    owner = SimpleNamespace(memory=memory, config={})
    monitor = monitoring.SystemMonitor(memory, owner) if with_monitor else None
    heartbeat = monitoring.Heartbeat(memory, system_monitor=monitor)
    if monitor:
        monkeypatch.setattr(monitor, "_queue_or_write_memory", lambda *a, **k: None)
    heartbeat._high_water = 1
    heartbeat._low_water = 0
    heartbeat.running = True
    monkeypatch.setattr(heartbeat, "_update_health_metrics", lambda: None)
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(
        virtual_memory=lambda: SimpleNamespace(percent=1)))
    monkeypatch.setattr(monitoring.time, "sleep", lambda *a: setattr(heartbeat, "running", False))
    heartbeat._beat()
    assert not heartbeat._cleanup_active
    assert Path(startup.filepath).read_bytes() == before
    assert memory.get_memory_count() == 2 and not startup.calls
    assert not memory.vector_memory.loaded


def test_shared_cleanup_policy_preserves_basic_and_explicit_enhanced(startup):
    from project_guardian.memory import MemoryCore
    from project_guardian.memory_cleanup import automatic_consolidation_allowed
    from project_guardian.runtime_health import create_guardian_health_checks
    basic = MemoryCore(startup.filepath)
    assert automatic_consolidation_allowed(basic)
    basic.remember(TEXT, priority=0.9)
    basic.remember(TEXT + " second", priority=0.9)
    owner = SimpleNamespace(memory=basic, config={"memory_cleanup_threshold": 1})
    create_guardian_health_checks(owner)["memory_count"]()
    assert basic.get_memory_count() == 1
    enhanced = startup.reopen()
    assert not automatic_consolidation_allowed(enhanced)
    enhanced.remember(TEXT + " third", priority=0.9)
    result = enhanced.consolidate(max_memories=1)
    assert result["final_count"] == 1
    assert enhanced.get_memory_count() == 1
