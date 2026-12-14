"""Fault injection at every publication boundary using disposable persisted vectors."""
import json
import os
from pathlib import Path

import numpy as np
import pytest

from tests.test_memory_embedding_local_boundary import mv, Index, loader, vector, TEXT, offline

NEW = TEXT + ' revised'


def read_index(path):
    idx = Index(8)
    idx.rows = json.loads(Path(path).read_text())
    return idx


@pytest.fixture(autouse=True)
def persisted_faiss(offline, monkeypatch):
    monkeypatch.setattr(mv.faiss, 'read_index', read_index, raising=False)
    # Actual L2 distances make a false same-count match observable.
    def search(self, query, k):
        distances = np.sum((np.asarray(self.rows) - query[0]) ** 2, axis=1)
        indices = np.argsort(distances)[:k]
        return distances[indices].reshape(1, -1), indices.reshape(1, -1)
    monkeypatch.setattr(Index, 'search', search)
    loader(monkeypatch, lambda text: np.full(8, 2.0 if text == NEW else 1.0))


def seed_legacy(tmp_path):
    Path(tmp_path / 'index').write_text(json.dumps([[1.0] * 8]))
    Path(tmp_path / 'metadata').write_text(json.dumps([{'text': TEXT}]))
    return vector(tmp_path)


def state(v):
    return tuple(Path(p).read_bytes() if Path(p).exists() else None
                 for p in (v.index_path, v.metadata_path, v.metadata_path + '.generation.json'))


def assert_fenced(v):
    assert not v._compatible_space()
    assert v.search(TEXT) == []
    assert v.get_by_id(0) is None
    assert v.add_memory(TEXT, priority=0.9) is None


@pytest.mark.parametrize('lazy', [False, True])
def test_legacy_rebuild_reopens_matching_vectors(tmp_path, lazy):
    v = seed_legacy(tmp_path)
    assert_fenced(v)
    assert v.rebuild_from_memories([{'thought': NEW}])['vector_rebuild_success']
    reopened = mv.VectorMemory(8, v.index_path, v.metadata_path, lazy=lazy)
    reopened.load_if_needed()
    assert reopened._compatible_space()
    assert reopened.search(TEXT) == []
    assert reopened.search(NEW)[0]['distance'] == 0
    assert reopened.get_by_id(0)['text'] == NEW
    assert reopened.get_stats()['vector_generation_verified']


@pytest.mark.parametrize('target,when', [(t, w) for t in ('metadata', 'index', 'receipt')
                                           for w in ('before', 'after')])
@pytest.mark.parametrize('operation', ['legacy_rebuild', 'local_rebuild', 'add', 'clear'])
def test_publication_fault_and_restart(tmp_path, monkeypatch, target, when, operation):
    if operation == 'legacy_rebuild':
        v = seed_legacy(tmp_path)
    else:
        v = vector(tmp_path)
        assert v.add_memory(TEXT, priority=0.9) == 0
    before = state(v)
    destinations = {'metadata': v.metadata_path, 'index': v.index_path,
                    'receipt': v.metadata_path + '.generation.json'}
    real_replace = os.replace
    seen = []
    def replace(source, destination):
        if str(destination) == destinations[target]:
            seen.append(True)
            if when == 'after':
                real_replace(source, destination)
            raise OSError('synthetic publication interruption')
        return real_replace(source, destination)
    with monkeypatch.context() as patch:
        patch.setattr(mv.os, 'replace', replace)
        if operation.endswith('rebuild'):
            assert not v.rebuild_from_memories([{'thought': NEW}])['vector_rebuild_success']
        elif operation == 'add':
            assert v.add_memory(NEW, priority=0.9) is None
        else:
            with pytest.raises(OSError):
                v.clear()
    assert seen == [True]
    assert_fenced(v)
    reopened = vector(tmp_path)
    # Before the first publication the old confirmed pair can still be used.
    if target == 'metadata' and when == 'before' and operation != 'legacy_rebuild':
        assert state(reopened) == before
        assert reopened._compatible_space()
        assert reopened.search(TEXT)[0]['text'] == TEXT
    # An exception after the final atomic receipt replacement is ambiguous
    # to the failed caller, but a fresh reader can verify the complete pair.
    elif target == 'receipt' and when == 'after':
        assert reopened._compatible_space()
        if operation == 'clear':
            assert reopened.search(TEXT) == [] and reopened.metadata == []
        elif operation == 'add':
            assert reopened.search(NEW)[0]['text'] == NEW
        else:
            assert reopened.search(TEXT) == []
            assert reopened.search(NEW)[0]['text'] == NEW
    else:
        assert_fenced(reopened)
    assert not list(tmp_path.glob('*.tmp'))
    assert reopened.rebuild_from_memories([{'thought': NEW}])['vector_rebuild_success']
    repaired = vector(tmp_path)
    assert repaired._compatible_space()
    assert repaired.search(NEW)[0]['text'] == NEW
    assert repaired.search(TEXT) == []


def test_stage_failure_preserves_existing_bytes(tmp_path, monkeypatch):
    v = vector(tmp_path)
    assert v.add_memory(TEXT, priority=0.9) == 0
    before = state(v)
    def fail(*args):
        raise OSError('synthetic staging fault')
    monkeypatch.setattr(v, '_atomic_write_faiss', fail)
    assert not v.rebuild_from_memories([{'thought': NEW}])['vector_rebuild_success']
    assert state(v) == before
    assert_fenced(v)
    assert vector(tmp_path).search(TEXT)[0]['text'] == TEXT
    assert not list(tmp_path.glob('*.tmp'))


@pytest.mark.parametrize('target', ['metadata', 'index', 'receipt'])
def test_same_count_file_tampering_refuses_after_restart(tmp_path, target):
    v = vector(tmp_path)
    assert v.add_memory(TEXT, priority=0.9) == 0
    if target == 'index':
        Path(v.index_path).write_text(json.dumps([[2.0] * 8]))
    elif target == 'metadata':
        modified = json.loads(Path(v.metadata_path).read_text())
        modified[0]['text'] = NEW
        Path(v.metadata_path).write_text(json.dumps(modified))
    else:
        Path(v.metadata_path + '.generation.json').unlink()
    assert_fenced(vector(tmp_path))


def test_fresh_success_add_and_clear_reopen(tmp_path):
    v = vector(tmp_path)
    assert v.add_memory(TEXT, priority=0.9) == 0
    v = vector(tmp_path)
    assert v._compatible_space()
    assert v.add_memory(NEW, priority=0.9) == 1
    v = vector(tmp_path)
    assert v.search(NEW)[0]['text'] == NEW
    v.clear()
    v = vector(tmp_path)
    assert v._compatible_space() and not v.metadata and v.index.ntotal == 0
    assert v.add_memory(NEW, priority=0.9) == 0


def test_same_count_torn_legacy_rebuild_never_certifies_new_label(tmp_path, monkeypatch):
    """Exact independent counterexample: old vector, new label, same row count."""
    v = seed_legacy(tmp_path)
    old_index = Path(v.index_path).read_bytes()
    real_replace = os.replace
    def replace(source, destination):
        if str(destination) == v.index_path:
            raise OSError('synthetic index publication fault')
        return real_replace(source, destination)
    with monkeypatch.context() as patch:
        patch.setattr(mv.os, 'replace', replace)
        result = v.rebuild_from_memories([{'thought': NEW}])
    assert result['vector_rebuild_success'] is False
    assert Path(v.index_path).read_bytes() == old_index
    assert json.loads(Path(v.metadata_path).read_text())[0]['text'] == NEW
    reopened = vector(tmp_path)
    assert reopened.search(TEXT) == []
    assert not reopened._compatible_space()
    assert reopened.rebuild_from_memories([{'thought': NEW}])['vector_rebuild_success']
    assert vector(tmp_path).search(NEW)[0]['distance'] == 0
