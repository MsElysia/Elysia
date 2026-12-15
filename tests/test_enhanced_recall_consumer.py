"""Exercise actual primary and vector classes, persisted synthetic FAISS, and the actual consumer."""
import ast
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_memory_embedding_local_boundary import mv, TEXT, offline
from tests.test_vector_generation_publication import persisted_faiss


def capability_hints(memory):
    # Run the exact consumer without starting unrelated Guardian subsystems.
    path = Path(__file__).resolve().parents[1] / "project_guardian" / "core.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GuardianCore")
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_memory_capability_hints")
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    scope = {"logger": logging.getLogger(__name__)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, method], type_ignores=[])),
                 str(path), "exec"), scope)
    return scope["_memory_capability_hints"](SimpleNamespace(memory=memory), "lighthouse")


@pytest.fixture
def reopened(tmp_path, persisted_faiss):
    config = {"vector_dim": 8, "index_path": str(tmp_path / "index"),
              "metadata_path": str(tmp_path / "metadata")}
    def open_memory():
        return mv.EnhancedMemoryCore(str(tmp_path / "primary.json"), vector_config=config)
    memory = open_memory()
    memory.json_memory.remember(TEXT, category="fact", priority=0.9,
                                metadata={"nested": {"source": "current"}})
    assert memory.vector_memory.rebuild_from_memories(memory.json_memory.dump_all())["vector_rebuild_success"]
    memory = open_memory()
    assert memory.vector_memory._compatible_space()
    return memory, open_memory


def test_healthy_reopened_recall_reaches_actual_consumer(reopened):
    memory, _ = reopened
    primary = memory.json_memory.dump_all()[0]
    result = memory.search_memories("lighthouse", limit=2)[0]
    assert result["search_method"] == "semantic"
    assert result["thought"] == result["text"] == primary["thought"] == TEXT
    assert result["time"] == result["timestamp"] == primary["time"]
    assert result["id"] == 0 and result["similarity"] == 1.0 and result["distance"] == 0.0
    assert capability_hints(memory) == [TEXT]
    result["metadata"]["nested"]["source"] = "mutated"
    assert memory.json_memory.dump_all()[0]["metadata"]["nested"]["source"] == "current"
    assert memory.vector_memory.metadata[0]["metadata"]["nested"]["source"] == "current"
    memory.vector_memory.degraded = True
    fallback = memory.search_memories("lighthouse")[0]
    assert fallback["search_method"] == "keyword" and fallback["thought"] == TEXT
    assert capability_hints(memory) == [TEXT]
    fallback["metadata"]["nested"]["source"] = "mutated"
    explicit = memory.search_memories("lighthouse", use_semantic=False)[0]
    assert explicit["metadata"]["nested"]["source"] == "current"
    explicit["metadata"]["nested"]["source"] = "mutated"
    assert memory.json_memory.dump_all()[0]["metadata"]["nested"]["source"] == "current"


@pytest.mark.parametrize("replace", [False, True])
def test_reopened_deleted_or_replaced_primary_refuses_old_vector(reopened, replace):
    memory, open_memory = reopened
    memory.json_memory.forget()
    if replace:
        memory.json_memory.remember(TEXT, category="fact", priority=0.9,
                                    metadata={"nested": {"source": "new"}})
    memory = open_memory()
    assert memory.vector_memory._compatible_space()
    result = memory.search_memories("lighthouse")
    if replace:
        assert result[0]["search_method"] == "keyword"
        assert result[0]["metadata"]["nested"]["source"] == "new"
        assert capability_hints(memory) == [TEXT]
    else:
        assert result == []
        assert capability_hints(memory) == []
