"""Enhanced memory must publish derived entries only after a primary commit."""
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if 'project_guardian' not in sys.modules:
    package = types.ModuleType('project_guardian')
    package.__path__ = [str(ROOT / 'project_guardian')]
    sys.modules['project_guardian'] = package

from project_guardian import memory as primary, memory_noise, startup_runtime_guard
from project_guardian.memory_vector import EnhancedMemoryCore
from project_guardian.memory_snapshot import MemorySnapshot
from project_guardian.elysia_loop_core import TimelineMemory

TEXT = 'Synthetic observation with a durable source and provenance'
META = {'source': 'synthetic.txt', 'nested': {'ids': [1, 2], 'text': 'café'}}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(startup_runtime_guard, 'should_skip_nonessential_remember', lambda *a: False)
    monkeypatch.setattr(memory_noise, 'routine_autonomy_remember_suppressed', lambda *a: False)
    path = tmp_path / 'primary.json'
    timeline = TimelineMemory(str(tmp_path / 'history.db'))
    core = EnhancedMemoryCore(str(path), enable_vector=False, timeline_memory=timeline)
    calls = []

    def add(**entry):
        assert json.loads(path.read_text(encoding='utf-8'))[-1]['thought'] == entry['text']
        calls.append(entry)
        return len(calls) - 1

    core.vector_memory = types.SimpleNamespace(add_memory=add)
    return core, path, timeline, calls


def test_provenance_reopen_snapshot_and_single_secondary(store, tmp_path):
    core, path, timeline, calls = store
    assert core.remember(TEXT, 'fact', 0.9, META) is None
    reopened = EnhancedMemoryCore(str(path), enable_vector=False)
    records = reopened.dump_all()
    assert len(records) == 1 and records[0]['metadata'] == META
    assert records == core.dump_all()
    assert calls == [{'text': TEXT, 'category': 'fact', 'priority': 0.9, 'metadata': META,
                      'primary_time': records[0]['time']}]
    assert timeline.query_events(event_type='memory_fact')[0]['payload']['metadata'] == META
    snapshots = MemorySnapshot(str(tmp_path / 'snapshots'))
    snapshot = snapshots.create_snapshot(records)
    assert snapshot and snapshots.load_snapshot(snapshot)['memories'] == records


def test_vector_disabled_and_public_primary_return_compatible(store):
    core, path, _, calls = store
    core.vector_memory = None
    assert core.remember(TEXT, metadata=META) is None
    assert core.json_memory.remember(TEXT + ' two', metadata=META) is None
    assert [m['metadata'] for m in core.dump_all()] == [META, META]
    assert not calls


@pytest.mark.parametrize('gate', ['wrapper_startup', 'primary_startup', 'routine', 'noise', 'pressure'])
def test_suppression_never_publishes_secondary(store, monkeypatch, tmp_path, gate):
    core, path, timeline, calls = store
    core.remember(TEXT, priority=0.9)
    calls.clear()
    before = path.read_bytes()
    history = timeline.query_events()
    thought, priority = TEXT + ' skipped', 0.4
    if gate == 'wrapper_startup':
        monkeypatch.setattr(startup_runtime_guard, 'should_skip_nonessential_remember', lambda *a: True)
    elif gate == 'primary_startup':
        outcomes = iter([False, True])
        monkeypatch.setattr(startup_runtime_guard, 'should_skip_nonessential_remember', lambda *a: next(outcomes))
    elif gate == 'routine':
        monkeypatch.setattr(memory_noise, 'routine_autonomy_remember_suppressed', lambda *a: True)
    elif gate == 'noise':
        thought = 'ping'
    else:
        config = tmp_path / 'config'
        config.mkdir()
        (config / 'memory_pressure.json').write_text(json.dumps({
            'low_value_write_reject_when_count_above': 1,
            'low_value_write_reject_priority_below': 0.25,
        }))
        monkeypatch.setattr(primary, '__file__', str(tmp_path / 'project_guardian' / 'memory.py'))
        priority = 0.1
    # Do not assert inside the spy on a skipped call; record any forbidden attempt.
    core.vector_memory.add_memory = lambda **entry: calls.append(entry)
    assert core.remember(thought, priority=priority, metadata=META) is None
    assert path.read_bytes() == before and timeline.query_events() == history
    assert core.dump_all() == json.loads(before)
    assert not calls


@pytest.mark.parametrize('failure', ['replace', 'false_save', 'none_save', 'stale'])
def test_primary_failure_never_publishes_secondary(store, monkeypatch, failure):
    core, path, timeline, calls = store
    core.remember(TEXT, priority=0.9)
    calls.clear()
    core.json_memory.max_memories = 1
    if failure == 'stale':
        peer = primary.MemoryCore(str(path), enable_timeline_logging=False)
        peer.remember(TEXT + ' peer', priority=0.9)
    before = path.read_bytes()
    local = list(core.dump_all())
    history = timeline.query_events()
    with monkeypatch.context() as scoped:
        if failure == 'replace':
            real_replace = primary.os.replace
            def fail(src, dest):
                if Path(dest) == path:
                    raise OSError('synthetic precommit fault')
                return real_replace(src, dest)
            scoped.setattr(primary.os, 'replace', fail)
        elif failure in ('false_save', 'none_save'):
            scoped.setattr(core.json_memory, '_save', lambda: False if failure == 'false_save' else None)
        core.vector_memory.add_memory = lambda **entry: calls.append(entry)
        with pytest.raises(RuntimeError):
            core.remember(TEXT + ' failed', priority=0.9, metadata=META)
    assert path.read_bytes() == before and core.dump_all() == local
    assert timeline.query_events() == history and not calls
    if failure == 'stale':
        assert core.json_memory.persistence_blocked
    else:
        core.remember(TEXT + ' retry', priority=0.9, metadata=META)
        assert len(calls) == 1 and core.dump_all()[0]['metadata'] == META


def test_heartbeat_and_capacity_success_still_publish(store):
    core, path, timeline, calls = store
    core.json_memory.max_memories = 1
    core.remember(TEXT, priority=0.9)
    core.remember('[Heartbeat] synthetic high priority observation', priority=0.9, metadata=META)
    assert len(calls) == 2 and len(core.dump_all()) == 1
    assert core.dump_all()[0]['metadata'] == META
    assert len(timeline.query_events()) == 2


@pytest.mark.parametrize('raises', [False, True])
def test_secondary_failure_does_not_undo_primary(store, raises):
    core, path, timeline, calls = store
    def fail(**entry):
        calls.append(entry)
        if raises:
            raise OSError('synthetic optional vector fault')
        return None
    core.vector_memory.add_memory = fail
    assert core.remember(TEXT, metadata=META, priority=0.9) is None
    assert len(calls) == 1
    assert json.loads(path.read_text(encoding='utf-8'))[0]['metadata'] == META
    assert len(timeline.query_events()) == 1
