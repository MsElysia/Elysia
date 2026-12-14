"""Transactional restore with real historical SQLite timeline, no vector services."""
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
from project_guardian.timeline_memory import TimelineMemory


OLD = [{'thought': 'Current original fictional observation', 'time': '2025-01-01T00:00:00',
        'category': 'fact', 'priority': 0.8, 'metadata': {'id': 'old'}}]
NEW = [{'thought': 'Restored fictional observation', 'time': '2024-01-01T00:00:00',
        'category': 'fact', 'priority': 0.1, 'metadata': {'nested': [1, {'id': 'new'}]},
        'extra': 'preserve'}]
HISTORY = 'Historical-only fictional observation not in the restored generation'
FRESH = 'New fictional observation after successful restore'


def setup(tmp_path, records=NEW, *, limit=None, raw=None, logging=True):
    path = tmp_path / 'primary.json'
    path.write_bytes(raw if raw is not None else json.dumps(OLD).encode('utf-8'))
    timeline = TimelineMemory(str(tmp_path / 'history.db'))
    timeline.log_event('memory_fact', summary=HISTORY, payload={'thought': HISTORY}, module='MemoryCore')
    timeline.record_task_execution('synthetic-task', 'completed', result={'preserve': True})
    target = MemoryCore(str(path), timeline_memory=timeline, enable_timeline_logging=logging,
                        enable_vector_search=False, max_memories=limit)
    mgr = MemorySnapshot(str(tmp_path / 'snapshots'), backup_shards=1)
    snapshot = mgr.create_snapshot(records)
    assert snapshot
    return path, timeline, target, mgr, snapshot


def history_state(timeline):
    return timeline.get_events(), timeline.get_task_history(), timeline.db_path.read_bytes()


@pytest.mark.parametrize('records,logging', [(NEW, True), ([], True), (NEW, False)])
def test_real_timeline_restore_preserves_history_and_current_recall(tmp_path, records, logging):
    path, timeline, target, mgr, snapshot = setup(tmp_path, records, logging=logging)
    history = history_state(timeline)
    snapshot_bytes = Path(snapshot).read_bytes()
    for _ in range(2):
        assert mgr.restore_from_snapshot(snapshot, target) is True
        assert target.dump_all() == records
        assert target.recall_last(10) == records
        assert target.search_memories('Historical-only') == []
        assert history_state(timeline) == history
        assert target._primary_digest == hashlib.sha256(path.read_bytes()).digest()
    assert Path(snapshot).read_bytes() == snapshot_bytes
    reopened_timeline = TimelineMemory(str(timeline.db_path))
    reopened = MemoryCore(str(path), timeline_memory=reopened_timeline,
                          enable_timeline_logging=logging, enable_vector_search=False)
    assert reopened.dump_all() == reopened.recall_last(10) == records
    assert reopened.search_memories('Historical-only') == []
    assert reopened.search_memories('Restored fictional') == records
    # Explicitly historical access sees old events and task evidence, not current facts.
    assert history_state(reopened_timeline)[:2] == history[:2]
    assert reopened_timeline.get_events(event_type='memory_fact')[0]['payload']['thought'] == HISTORY
    reopened.remember(FRESH, category='fact', priority=0.9)
    assert reopened.recall_last(1)[0]['thought'] == FRESH
    events = reopened_timeline.get_events()
    if logging:
        assert len(events) == len(history[0]) + 1
        new_event = events[0]
        payload = new_event['payload']
        if isinstance(payload, str):
            payload = json.loads(payload)
        assert payload['thought'] == FRESH
        assert events[1:] == history[0]
    else:
        assert events == history[0]
    assert reopened_timeline.get_task_history() == history[1]


@pytest.mark.parametrize('mode', ['malformed', 'capacity', 'fenced', 'stale', 'replace', 'false_save', 'readback'])
def test_real_timeline_restore_preserves_transaction_failure_boundaries(tmp_path, monkeypatch, mode):
    records = [NEW[0], None] if mode == 'malformed' else NEW
    path, timeline, target, mgr, snapshot = setup(
        tmp_path, records, limit=0 if mode == 'capacity' else None,
        raw=b'{broken fictional primary' if mode == 'fenced' else None,
    )
    if mode == 'stale':
        peer = MemoryCore(str(path), timeline_memory=timeline, enable_vector_search=False)
        peer.remember('Fictional peer commit remains current', priority=0.9)
    before = path.read_bytes()
    local = list(target.memory_log)
    digest = target._primary_digest
    history = history_state(timeline)
    replaced = []
    real_replace = memory_module.os.replace
    real_digest = target._current_primary_digest

    def replace(source, destination):
        if Path(destination) == path:
            if mode == 'replace':
                raise OSError('synthetic precommit disk fault')
            result = real_replace(source, destination)
            replaced.append(True)
            return result
        return real_replace(source, destination)

    def readback():
        if replaced and mode == 'readback':
            raise OSError('synthetic unconfirmed readback')
        return real_digest()

    with monkeypatch.context() as scoped:
        scoped.setattr(memory_module.os, 'replace', replace)
        scoped.setattr(target, '_current_primary_digest', readback)
        if mode == 'false_save':
            scoped.setattr(target, '_save', lambda **kwargs: False)
        assert mgr.restore_from_snapshot(snapshot, target) is False
    assert target.memory_log == local
    assert target._primary_digest == digest
    assert history_state(timeline) == history
    assert target.persistence_blocked is (mode in {'fenced', 'stale', 'readback'})
    if mode == 'readback':
        assert replaced == [True]
        assert json.loads(path.read_bytes()) == NEW
        target.load()
        assert not target.persistence_blocked
        assert target.dump_all() == NEW
    else:
        assert replaced == [] and path.read_bytes() == before
    assert not list(tmp_path.glob('.guardian_memory_*.tmp'))
    if mode in {'replace', 'false_save'}:
        assert mgr.restore_from_snapshot(snapshot, target) is True
        assert target.dump_all() == NEW
    assert history_state(timeline) == history


@pytest.mark.parametrize('mode', ['configured_vector', 'live_vector', 'unknown_timeline',
                                 'timeline_subclass', 'missing_timeline', 'unsupported_target'])
def test_unsupported_restore_modes_still_refused(tmp_path, mode):
    path, timeline, target, mgr, snapshot = setup(tmp_path)
    before, history = path.read_bytes(), history_state(timeline)
    def forbidden(*args, **kwargs):
        pytest.fail('restore must not call an unsupported backend')
    if mode == 'configured_vector':
        target._vector_search_enabled = True
    elif mode == 'live_vector':
        target.vector_search = types.SimpleNamespace(add_memory=forbidden)
    elif mode == 'unknown_timeline':
        target.timeline = types.SimpleNamespace(log_event=forbidden)
    elif mode == 'timeline_subclass':
        class OtherTimeline(TimelineMemory):
            pass
        target.timeline = OtherTimeline(str(tmp_path / 'other.db'))
    elif mode == 'missing_timeline':
        target.timeline = None
    else:
        target = types.SimpleNamespace(forget=forbidden, remember=forbidden)
    assert mgr.restore_from_snapshot(snapshot, target) is False
    assert path.read_bytes() == before and history_state(timeline) == history
