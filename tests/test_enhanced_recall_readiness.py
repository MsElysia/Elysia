"""Exercise the actual enhanced recall methods with controlled boundaries.

The primary double reads disposable JSON; this is not a primary persistence,
FAISS, model or Guardian startup acceptance suite.
"""
import ast
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def engine(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = root / "project_guardian" / "memory_vector.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EnhancedMemoryCore")
    names = {"load_if_needed", "_keyword_recall", "semantic_search", "search_memories"}
    cls.body = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in names]
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    scope = {"logger": logging.getLogger(__name__)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, cls], type_ignores=[])), str(source), "exec"), scope)
    rows = [
        {"time": "2026-01-01", "thought": "lantern current", "category": "fact", "priority": 0.9, "metadata": {"source": "current"}},
        {"time": "2026-01-02", "thought": "lantern other", "category": "note", "priority": 0.8, "metadata": {}},
    ]
    path = tmp_path / "primary.json"
    path.write_text(json.dumps(rows), encoding="utf-8")

    class Primary:
        def load_if_needed(self):
            pass

        def dump_all(self):
            return json.loads(path.read_text(encoding="utf-8"))

        def get_memory_state(self, load_if_needed=False):
            try:
                return {"memory_count_authoritative": True, "memory_count": len(self.dump_all())}
            except (OSError, ValueError):
                return {"memory_count_authoritative": False, "memory_count": None}

        def search_memories(self, query, limit):
            return [r for r in reversed(self.dump_all()) if query.lower() in r["thought"].lower()][:limit]

    class Vector:
        def __init__(self):
            self._metadata_io_lock = threading.RLock()
            self.degraded = False
            self.rebuild_pending = False
            self.compatible = True
            self.embedding_status = {"available": True}
            self.calls = 0
            self.rows = []
            self.fail_load = False
            self.fail_search = False

        def load_if_needed(self):
            if self.fail_load:
                raise OSError("synthetic vector load failure")

        def _compatible_space(self):
            return self.compatible

        def search(self, query, limit, threshold, category):
            self.calls += 1
            if self.fail_search:
                raise RuntimeError("synthetic vector search failure")
            return [dict(r) for r in self.rows]

    obj = scope["EnhancedMemoryCore"]()
    obj.embeddings_deferred = False
    obj.json_memory = Primary()
    obj.vector_memory = Vector()
    return SimpleNamespace(obj=obj, rows=rows, path=path, vm=obj.vector_memory)


def vector_row(record):
    return {"timestamp": record["time"], "text": record["thought"], "category": record["category"],
            "priority": record["priority"], "metadata": record["metadata"], "similarity": 1.0, "distance": 0.0}


@pytest.mark.parametrize("mode", ["absent", "degraded", "pending", "unverified", "unavailable", "empty", "load_error", "search_error"])
def test_fallback_filters_before_limit(engine, mode):
    if mode == "absent":
        engine.obj.vector_memory = None
    elif mode == "degraded":
        engine.vm.degraded = True
    elif mode == "pending":
        engine.vm.rebuild_pending = True
    elif mode == "unverified":
        engine.vm.compatible = False
    elif mode == "unavailable":
        engine.vm.embedding_status["available"] = False
        engine.vm.rows = [vector_row(engine.rows[0])]
    elif mode == "load_error":
        engine.vm.fail_load = True
    elif mode == "search_error":
        engine.vm.fail_search = True
    before = engine.path.read_bytes()
    result = engine.obj.semantic_search("LANTERN", limit=1, category="fact")
    assert result == [dict(engine.rows[0], search_method="keyword")]
    assert "similarity" not in result[0]
    assert engine.path.read_bytes() == before
    if mode in {"degraded", "pending", "unverified", "load_error"}:
        assert engine.vm.calls == 0


@pytest.mark.parametrize("field,value", [("text", "retired lantern"), ("timestamp", "old timestamp"), ("category", "retired"), ("priority", 0.1), ("metadata", {"source": "retired"})])
def test_stale_or_unbound_vector_row_never_escapes(engine, field, value):
    row = vector_row(engine.rows[0])
    row[field] = value
    engine.vm.rows = [row]
    assert engine.obj.semantic_search("lantern", limit=1, category="fact") == [dict(engine.rows[0], search_method="keyword")]


def test_exact_current_vector_row_retains_semantic_result(engine):
    row = vector_row(engine.rows[0])
    engine.vm.rows = [row]
    result = engine.obj.semantic_search("unrelated", category="fact")
    assert result == [dict(row, thought=engine.rows[0]["thought"],
                           time=engine.rows[0]["time"], search_method="semantic")]
    result[0]["metadata"]["source"] = "changed"
    assert row["metadata"]["source"] == "current"


def test_mixed_valid_and_stale_rows_use_only_keyword(engine):
    good = vector_row(engine.rows[0])
    engine.vm.rows = [good, dict(good, text="retired lantern")]
    assert engine.obj.semantic_search("lantern", category="fact") == [
        dict(engine.rows[0], search_method="keyword")]


def test_unreadable_primary_refuses_even_valid_vector(engine):
    engine.vm.rows = [vector_row(engine.rows[0])]
    engine.path.write_text("{broken", encoding="utf-8")
    assert engine.obj.semantic_search("lantern") == []
    assert engine.obj.search_memories("lantern", use_semantic=False) == []
    assert engine.vm.calls == 0


def test_default_and_explicit_keyword_and_nonpositive_limits(engine):
    engine.vm.fail_load = True
    assert engine.obj.search_memories("lantern", limit=1) == [dict(engine.rows[1], search_method="keyword")]
    assert engine.obj.search_memories("lantern", limit=1, use_semantic=False) == [engine.rows[1]]
    assert engine.obj.semantic_search("lantern", limit=0) == []
    assert engine.obj.search_memories("lantern", limit=-1, use_semantic=False) == []
    assert engine.vm.calls == 0


def test_deferred_recall_does_not_load_vector(engine):
    engine.obj.embeddings_deferred = True
    engine.vm.fail_load = True
    engine.obj.load_if_needed()
    result = engine.obj.semantic_search("lantern")
    assert result and all(row["search_method"] == "keyword" for row in result)
    assert engine.vm.calls == 0
