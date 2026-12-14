"""Offline provider sentinels and controlled FAISS boundary; no model or network use."""
import json
import socket
import sys
import types
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if 'project_guardian' not in sys.modules:
    package = types.ModuleType('project_guardian')
    package.__path__ = [str(ROOT / 'project_guardian')]
    sys.modules['project_guardian'] = package

from project_guardian import memory_vector as mv, memory_vector_search as vs
from project_guardian import memory_noise, startup_runtime_guard, openai_degraded
from project_guardian.memory import MemoryCore

TEXT = 'Synthetic lighthouse survey equipment is stored inside Cedar Pier vault.'


class Index:
    def __init__(self, dim):
        self.rows = []
        self.d = dim

    @property
    def ntotal(self):
        return len(self.rows)

    def add(self, vectors):
        self.rows.extend(vectors.tolist())

    def search(self, query, k):
        return np.zeros((1, k)), np.arange(k).reshape(1, k)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail('actual network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(socket.socket, 'connect_ex', deny)
    monkeypatch.setenv('OPENAI_API_KEY', 'synthetic-not-a-real-credential')
    monkeypatch.setattr(memory_noise, 'is_embedding_entirely_skipped', lambda t: False)
    monkeypatch.setattr(memory_noise, 'is_low_value_memory_text', lambda *a, **k: False)
    monkeypatch.setattr(startup_runtime_guard, 'defer_sentence_transformers_for_embed', lambda: False)
    monkeypatch.setattr(startup_runtime_guard, 'should_defer_vector_add_during_startup', lambda *a: False)
    monkeypatch.setattr(startup_runtime_guard, 'should_skip_nonessential_remember', lambda *a: False)
    monkeypatch.setattr(openai_degraded, 'skip_openai_embeddings', lambda: False)
    monkeypatch.setattr(vs, '_ST_SHARED', None)
    monkeypatch.setattr(vs, 'HAS_FAISS', False)
    monkeypatch.setattr(mv, 'FAISS_AVAILABLE', True)
    monkeypatch.setattr(mv, 'faiss', types.SimpleNamespace(
        IndexFlatL2=Index, write_index=lambda idx, p: Path(p).write_text(json.dumps(idx.rows))), raising=False)


def vector(tmp_path):
    return mv.VectorMemory(vector_dim=8, index_path=str(tmp_path / 'index'),
                           metadata_path=str(tmp_path / 'metadata'))


def loader(monkeypatch, encode):
    calls = []
    def load(*args, **kwargs):
        calls.append(kwargs)
        return types.SimpleNamespace(encode=encode, get_sentence_embedding_dimension=lambda: 8)
    monkeypatch.setattr(mv, 'HAS_SENTENCE_TRANSFORMERS', True)
    monkeypatch.setattr(mv, 'SentenceTransformer', load, raising=False)
    monkeypatch.setattr(vs, 'HAS_SENTENCE_TRANSFORMERS', True)
    monkeypatch.setattr(vs, 'SentenceTransformer', load)
    return calls


@pytest.mark.parametrize('operation', ['generate', 'add', 'search', 'rebuild'])
def test_env_key_cannot_authorize_cloud(tmp_path, monkeypatch, operation):
    attempts = []
    def cloud(**kw):
        attempts.append(kw)
        return types.SimpleNamespace(data=[types.SimpleNamespace(embedding=[1.] * 8)])
    monkeypatch.setattr(mv, 'OPENAI_AVAILABLE', True, raising=False)
    monkeypatch.setattr(mv, 'openai', types.SimpleNamespace(OpenAI=lambda **k:
        types.SimpleNamespace(embeddings=types.SimpleNamespace(create=cloud))), raising=False)
    monkeypatch.setattr(mv, 'HAS_SENTENCE_TRANSFORMERS', False)
    v = vector(tmp_path)
    if operation == 'generate':
        assert v.generate_embedding(TEXT) is None
    elif operation == 'add':
        assert v.add_memory(TEXT, priority=0.9) is None
    elif operation == 'rebuild':
        assert v.rebuild_from_memories([{'thought': TEXT}])['vector_rebuild_success'] is False
    else:
        v.index.add(np.ones((1, 8)))
        v.metadata = [{'text': TEXT, 'embedding_space': 'sentence-transformers/all-MiniLM-L6-v2:exact-dimension:v1'}]
        assert v.search(TEXT) == []
    assert not attempts


@pytest.mark.parametrize('failure', ['missing', 'old_loader', 'encode', 'wrong_dimension', 'nan', 'matrix'])
def test_unavailable_never_falls_back_or_retries_unsafely(tmp_path, monkeypatch, failure):
    calls = []
    def load(*args, **kwargs):
        calls.append(kwargs)
        if failure == 'missing':
            raise OSError('missing cache')
        if failure == 'old_loader':
            raise TypeError('unsupported offline option')
        def encode(t):
            if failure == 'encode':
                raise RuntimeError('encode failure')
            if failure == 'wrong_dimension':
                return np.ones(7)
            if failure == 'matrix':
                return np.ones((1, 8))
            return np.full(8, np.nan)
        return types.SimpleNamespace(encode=encode)
    monkeypatch.setattr(mv, 'HAS_SENTENCE_TRANSFORMERS', True)
    monkeypatch.setattr(mv, 'SentenceTransformer', load, raising=False)
    v = vector(tmp_path)
    assert v.generate_embedding(TEXT) is None
    assert v.add_memory(TEXT, priority=0.9) is None
    assert v.index.ntotal == 0
    assert calls == [{'local_files_only': True, 'trust_remote_code': False}]
    assert v.get_stats()['embedding_status']['available'] is False


def test_valid_local_add_search_and_rebuild(tmp_path, monkeypatch):
    calls = loader(monkeypatch, lambda t: np.ones(8))
    v = vector(tmp_path)
    assert v.add_memory(TEXT, priority=0.9) == 0
    assert v.search(TEXT)[0]['text'] == TEXT
    assert v.rebuild_from_memories([{'thought': TEXT}])['vector_rebuild_success'] is True
    assert v.metadata[0]['embedding_space'] == mv.LOCAL_EMBEDDING_SPACE
    assert calls == [{'local_files_only': True, 'trust_remote_code': False}]


def test_legacy_and_precomputed_refused_without_mutation(tmp_path, monkeypatch):
    loader(monkeypatch, lambda t: np.ones(8))
    v = vector(tmp_path)
    assert v.add_memory(TEXT, embedding=np.ones(8)) is None
    v.index.add(np.ones((1, 8)))
    v.metadata = [{'text': TEXT}]
    v._persist_vector_state()
    before = [Path(p).read_bytes() for p in (v.index_path, v.metadata_path)]
    assert v.add_memory(TEXT + ' second', priority=0.9) is None
    assert v.search(TEXT) == []
    assert [Path(p).read_bytes() for p in (v.index_path, v.metadata_path)] == before
    assert v.rebuild_from_memories([{'thought': TEXT}])['vector_rebuild_success'] is True
    assert v.search(TEXT)[0]['text'] == TEXT


def test_missing_second_embedding_preserves_old_index(tmp_path, monkeypatch):
    loader(monkeypatch, lambda t: np.ones(8))
    v = vector(tmp_path)
    assert v.add_memory(TEXT, priority=0.9) == 0
    before = [Path(p).read_bytes() for p in (v.index_path, v.metadata_path)]
    old_index, old_meta = v.index, v.metadata
    monkeypatch.setattr(v, 'generate_embedding', lambda t: np.ones(8) if t == TEXT else None)
    result = v.rebuild_from_memories([{'thought': TEXT}, {'thought': TEXT + ' second'}])
    assert result['vector_rebuild_success'] is False and v.rebuild_pending
    assert v.index is old_index and v.metadata is old_meta
    assert [Path(p).read_bytes() for p in (v.index_path, v.metadata_path)] == before


def test_optional_loader_and_keyword_fallback(tmp_path, monkeypatch):
    calls = []
    def missing(*a, **kw):
        calls.append(kw)
        raise OSError('cache absent')
    monkeypatch.setattr(vs, 'HAS_SENTENCE_TRANSFORMERS', True)
    monkeypatch.setattr(vs, 'SentenceTransformer', missing)
    m = MemoryCore(str(tmp_path / 'primary.json'), enable_vector_search=True)
    m.remember(TEXT, priority=0.9)
    results = m.search_semantic('lighthouse')
    assert results[0]['thought'] == TEXT and results[0].get('search_method') != 'semantic'
    stats = m.vector_search.get_statistics()
    assert not stats['using_sentence_transformers'] and stats['embedding_degraded']
    assert calls == [{'local_files_only': True, 'trust_remote_code': False}]


def test_optional_semantic_never_mixes_low_value_hash(monkeypatch):
    calls = loader(monkeypatch, lambda t: np.arange(8))
    v = vs.MemoryVectorSearch(use_faiss=False)
    monkeypatch.setattr(memory_noise, 'is_low_value_memory_text', lambda *a, **k: True)
    assert v._get_embedding('short') == list(range(8))
    assert calls == [{'local_files_only': True, 'trust_remote_code': False}]


def test_optional_invalid_vector_not_indexed(monkeypatch):
    loader(monkeypatch, lambda t: np.full(8, np.nan))
    v = vs.MemoryVectorSearch(use_faiss=False)
    with pytest.raises(ValueError):
        v.add_memory('synthetic-id', TEXT)
    assert not v.vectors and not v.embedding_cache
