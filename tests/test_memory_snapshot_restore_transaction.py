"""Transactional snapshot restore on disposable, JSON-only MemoryCore stores."""
import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if 'project_guardian' not in sys.modules:
    package = types.ModuleType('project_guardian')
    package.__path__ = [str(_ROOT / 'project_guardian')]
    sys.modules['project_guardian'] = package

from project_guardian import memory as memory_module
from project_guardian.memory import MemoryCore
from project_guardian.memory_snapshot import MemorySnapshot


OLD = [{'thought': 'Fictional original record', 'time': '2025-01-01T00:00:00',
        'category': 'fact', 'priority': 0.8, 'metadata': {'id': 'old'}}]
NEW = [{'thought': 'x', 'time': '2024-01-01T00:00:00', 'category': 'fact',
        'priority': 0.1, 'metadata': {'nested': [1, {'source': 'synthetic'}]},
        'extra': {'original_id': 7}},
       {'thought': 'Fictional legacy observation', 'timestamp': '2023-01-01T00:00:00'}]


def setup(tmp_path, records=NEW, *, limit=None, legacy=False, raw=None, lazy=False):
    path = tmp_path / 'primary.json'
    path.write_bytes(raw if raw is not None else json.dumps(OLD).encode('utf-8'))
    target = MemoryCore(str(path), enable_timeline_logging=False,
                        enable_vector_search=False, max_memories=limit, lazy_load=lazy)
    mgr = MemorySnapshot(str(tmp_path / 'snapshots'), backup_shards=1)
    snapshot = mgr.snapshot_dir / 'snapshot_test.json'
    payload = {'memories': records}
    if not legacy:
        payload['memory_count'] = len(records)
    snapshot.write_text(json.dumps(payload), encoding='utf-8')
    return path, target, mgr, snapshot


def reopen(path):
    return MemoryCore(str(path), enable_timeline_logging=False, enable_vector_search=False)


@pytest.mark.parametrize('records,legacy,lazy', [(NEW, False, False), ([], False, False),
                                                (NEW, True, True), ([{'thought': 'legacy'}], True, False)])
def test_exact_restore_roundtrip(tmp_path, monkeypatch, records, legacy, lazy):
    path, target, mgr, snapshot = setup(tmp_path, records, legacy=legacy, lazy=lazy)
    previous = path.read_bytes()
    snapshot_bytes = snapshot.read_bytes()
    replaces = []
    original_replace = memory_module.os.replace
    def track(source, destination):
        if Path(destination) == path:
            replaces.append(True)
            assert path.read_bytes() == previous
            assert target.memory_log == OLD
        return original_replace(source, destination)
    monkeypatch.setattr(memory_module.os, 'replace', track)
    assert mgr.restore_from_snapshot(str(snapshot), target) is True
    assert replaces == [True]
    assert target.dump_all() == records == reopen(path).dump_all()
    assert json.loads(path.read_bytes()) == records
    assert target._primary_digest == hashlib.sha256(path.read_bytes()).digest()
    assert snapshot.read_bytes() == snapshot_bytes
    assert not list(tmp_path.glob('.guardian_memory_*.tmp'))


@pytest.mark.parametrize('bad', [None, 3, {'metadata': {}}, {'thought': 3},
                                 {'thought': 'x', 'metadata': []}, {'thought': 'x', 'time': 3},
                                 {'thought': 'x', 'priority': float('nan')}])
def test_malformed_tail_rejected_before_mutation(tmp_path, bad):
    path, target, mgr, snapshot = setup(tmp_path, [NEW[0], bad])
    before = path.read_bytes()
    digest = target._primary_digest
    assert mgr.restore_from_snapshot(str(snapshot), target) is False
    assert path.read_bytes() == before and target.dump_all() == OLD
    assert target._primary_digest == digest and not target.persistence_blocked
    assert reopen(path).dump_all() == OLD


def test_over_capacity_refuses_without_silent_loss(tmp_path):
    path, target, mgr, snapshot = setup(tmp_path, limit=1)
    before = path.read_bytes()
    assert mgr.restore_from_snapshot(str(snapshot), target) is False
    assert path.read_bytes() == before and target.dump_all() == OLD


def test_precommit_failure_preserves_previous_primary(tmp_path, monkeypatch):
    path, target, mgr, snapshot = setup(tmp_path)
    before = path.read_bytes()
    digest = target._primary_digest
    real_replace = memory_module.os.replace
    def fail(source, destination):
        if Path(destination) == path:
            raise OSError('synthetic disk fault before replace')
        return real_replace(source, destination)
    with monkeypatch.context() as scoped:
        scoped.setattr(memory_module.os, 'replace', fail)
        assert mgr.restore_from_snapshot(str(snapshot), target) is False
    assert path.read_bytes() == before and target.dump_all() == OLD
    assert target._primary_digest == digest and not target.persistence_blocked
    assert not list(tmp_path.glob('.guardian_memory_*.tmp'))
    assert mgr.restore_from_snapshot(str(snapshot), target) is True
    assert reopen(path).dump_all() == NEW


def test_unconfirmed_save_never_succeeds(tmp_path, monkeypatch):
    path, target, mgr, snapshot = setup(tmp_path)
    before = path.read_bytes()
    monkeypatch.setattr(target, '_save', lambda **kwargs: False)
    assert mgr.restore_from_snapshot(str(snapshot), target) is False
    assert path.read_bytes() == before and target.dump_all() == OLD


def test_postreplace_readback_fault_fences_unconfirmed_commit(tmp_path, monkeypatch):
    path, target, mgr, snapshot = setup(tmp_path)
    replaced = []
    real_replace = memory_module.os.replace
    real_digest = target._current_primary_digest
    def replace(source, destination):
        result = real_replace(source, destination)
        if Path(destination) == path:
            replaced.append(True)
        return result
    def unreadable():
        if replaced:
            raise OSError('synthetic readback failure after publication')
        return real_digest()
    monkeypatch.setattr(memory_module.os, 'replace', replace)
    monkeypatch.setattr(target, '_current_primary_digest', unreadable)
    assert mgr.restore_from_snapshot(str(snapshot), target) is False
    assert replaced == [True]
    assert target.persistence_blocked
    assert target.dump_all() == OLD
    assert reopen(path).dump_all() == NEW


def test_stale_target_preserves_peer_generation(tmp_path):
    path, stale, mgr, snapshot = setup(tmp_path)
    peer = reopen(path)
    peer.remember('Synthetic peer record must remain durable', priority=0.9)
    before = path.read_bytes()
    assert mgr.restore_from_snapshot(str(snapshot), stale) is False
    assert path.read_bytes() == before and stale.dump_all() == OLD
    assert stale.persistence_blocked


def test_fenced_target_preserves_unreadable_primary(tmp_path):
    raw = b'{synthetic broken history'
    path, target, mgr, snapshot = setup(tmp_path, raw=raw)
    assert target.persistence_blocked
    assert mgr.restore_from_snapshot(str(snapshot), target) is False
    assert path.read_bytes() == raw and target.persistence_blocked


@pytest.mark.parametrize('mode', ['unknown_timeline', 'vector', 'configured_vector'])
def test_unsupported_secondary_state_refused_without_calls(tmp_path, mode):
    path, target, mgr, snapshot = setup(tmp_path)
    before = path.read_bytes()
    def forbidden(*args, **kwargs):
        pytest.fail('secondary state must not be mutated')
    if mode == 'unknown_timeline':
        target.timeline = types.SimpleNamespace(log_event=forbidden)
        target.enable_timeline_logging = True
    elif mode == 'vector':
        target.vector_search = types.SimpleNamespace(add_memory=forbidden)
    else:
        target._vector_search_enabled = True
    assert mgr.restore_from_snapshot(str(snapshot), target) is False
    assert path.read_bytes() == before and target.dump_all() == OLD
