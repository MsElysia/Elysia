"""Canonical snapshot envelope guard; only fictional disposable stores."""
import hashlib
import json
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(_ROOT / "project_guardian")]
    package.__package__ = "project_guardian"
    sys.modules["project_guardian"] = package

from project_guardian.memory_snapshot import MemorySnapshot


def _snapshot(tmp_path, payload):
    mgr = MemorySnapshot(str(tmp_path / "snapshots"), backup_shards=1)
    path = mgr.snapshot_dir / "snapshot_test.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return mgr, path


@pytest.mark.parametrize("payload", [
    [], "invalid", 1, False, {}, {"memory_count": 0},
    {"memories": None}, {"memories": {}}, {"memories": "invalid"},
    *[{"memories": [], "memory_count": count}
      for count in (4, -1, False, True, 0.0, "0", None, [], {})],
    {"memories": [{"thought": "fictional"}], "memory_count": 0},
])
def test_invalid_envelope_is_rejected(tmp_path, payload):
    mgr, path = _snapshot(tmp_path, payload)
    original = path.read_bytes()
    assert mgr.load_snapshot(str(path)) is None
    assert path.read_bytes() == original


@pytest.mark.parametrize("payload", [
    {"memories": [], "memory_count": 0},
    {"memories": []},
    {"memories": [{"thought": "fictional", "metadata": {"row": 3}}]},
    {"memories": [{"thought": "fictional"}], "memory_count": 1,
     "metadata": {"source": "synthetic.csv"}},
])
def test_valid_or_legacy_envelope_is_preserved(tmp_path, payload):
    mgr, path = _snapshot(tmp_path, payload)
    assert mgr.load_snapshot(str(path)) == payload


def _core(path):
    from project_guardian.memory import MemoryCore
    return MemoryCore(str(path), enable_timeline_logging=False,
                      enable_vector_search=False)


@pytest.mark.parametrize("fenced", [False, True], ids=["healthy", "fenced"])
def test_invalid_restore_never_attempts_memory_mutation(tmp_path, fenced):
    primary = tmp_path / "guardian_memory.json"
    records = [{"thought": "Fictional lighthouse observation", "category": "fact",
                "priority": 0.8, "timestamp": "2026-01-01T00:00:00",
                "metadata": {"source": "synthetic.csv", "row": n}}
               for n in range(1, 5)]
    original = (b'[{"thought":' if fenced else
                json.dumps(records, indent=2).encode("utf-8"))
    primary.write_bytes(original)
    target = _core(primary)
    assert target.persistence_blocked is fenced
    expected_digest = None if fenced else hashlib.sha256(original).digest()
    assert target._primary_digest == expected_digest
    expected_records = [] if fenced else records
    assert target.memory_log == expected_records
    mgr, snapshot = _snapshot(tmp_path, {"memory_count": 4, "memories": []})
    snapshot_bytes = snapshot.read_bytes()
    with patch.object(target, "forget", wraps=target.forget) as forget, \
         patch.object(target, "remember", wraps=target.remember) as remember, \
         patch.object(target, "_save", wraps=target._save) as save:
        result = mgr.restore_from_snapshot(str(snapshot), target)
    # Capture the actual outcomes before asserting so RED is diagnosable.
    actual = (result, forget.call_count, remember.call_count, save.call_count,
              primary.read_bytes() if primary.exists() else None)
    assert actual == (False, 0, 0, 0, original)
    assert snapshot.read_bytes() == snapshot_bytes
    assert target.memory_log == expected_records
    assert target._primary_digest == expected_digest
    assert target.persistence_blocked is fenced
    reopened = _core(primary)
    assert reopened.persistence_blocked is fenced
    assert reopened.memory_log == expected_records
    assert reopened._primary_digest == expected_digest
    assert primary.read_bytes() == original


@pytest.mark.parametrize('concurrent', [False, True])
def test_same_second_snapshots_preserve_both(tmp_path, monkeypatch, concurrent):
    from datetime import datetime
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from project_guardian import memory_snapshot as module

    class Frozen(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 1, 2, 3, 4, 5)

    monkeypatch.setattr(module, 'datetime', Frozen)
    managers = [MemorySnapshot(str(tmp_path), backup_shards=1) for _ in range(2)]
    rows = [[{'thought': 'fictional A'}], [{'thought': 'fictional B'}]]
    barrier = Barrier(2)
    def create(i):
        if concurrent:
            barrier.wait(timeout=5)
        return managers[i].create_snapshot(rows[i])
    if concurrent:
        with ThreadPoolExecutor(max_workers=2) as pool:
            paths = list(pool.map(create, range(2)))
    else:
        paths = [create(i) for i in range(2)]
    assert all(paths) and len(set(paths)) == 2
    for path, expected in zip(paths, rows):
        assert managers[0].load_snapshot(path)['memories'] == expected
        assert (tmp_path / 'shard_1' / Path(path).name).read_bytes() == Path(path).read_bytes()
    assert len(managers[0].list_snapshots()) == 2
    assert managers[0].get_latest_snapshot() in paths


def test_snapshot_publication_failure_preserves_existing(tmp_path, monkeypatch):
    from project_guardian import memory_snapshot as module
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    existing = mgr.create_snapshot([{'thought': 'fictional original'}])
    assert existing
    before = {p: p.read_bytes() for p in tmp_path.rglob('*.json')}
    real_link = module.os.link
    def fail_primary(source, destination):
        if Path(destination).parent == tmp_path:
            raise OSError('synthetic publication error')
        return real_link(source, destination)
    monkeypatch.setattr(module.os, 'link', fail_primary)
    assert mgr.create_snapshot([{'thought': 'fictional retry'}]) == ''
    assert {p: p.read_bytes() for p in tmp_path.rglob('*.json')} == before
    assert set(p for p in tmp_path.rglob('*') if p.is_file()) == set(before)


def test_snapshot_retries_primary_and_shard_collisions(tmp_path, monkeypatch):
    from datetime import datetime
    from project_guardian import memory_snapshot as module
    class Frozen(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 1, 2, 3, 4, 5)
    monkeypatch.setattr(module, 'datetime', Frozen)
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    primary = tmp_path / 'snapshot_20260102_030405.json'
    shard = tmp_path / 'shard_1' / 'snapshot_20260102_030405_1.json'
    for path in (primary, shard):
        path.write_text('{"memories": []}', encoding='utf-8')
    before = {p: p.read_bytes() for p in (primary, shard)}
    result = mgr.create_snapshot([{'thought': 'fictional new'}])
    assert Path(result).name == 'snapshot_20260102_030405_2.json'
    assert all(p.read_bytes() == data for p, data in before.items())
    assert not (tmp_path / 'shard_1' / primary.name).exists()
    assert (tmp_path / 'shard_1' / Path(result).name).read_bytes() == Path(result).read_bytes()
    assert not list(tmp_path.rglob('*.tmp'))


def test_snapshot_pair_uses_one_serialization(tmp_path, monkeypatch):
    from project_guardian import memory_snapshot as module
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    rows = [{'thought': 'fictional original'}]
    real_dump = module.json.dump
    calls = []
    def mutate_after_dump(*args, **kwargs):
        real_dump(*args, **kwargs)
        calls.append(True)
        rows[0]['thought'] = 'fictional changed'
    monkeypatch.setattr(module.json, 'dump', mutate_after_dump)
    result = mgr.create_snapshot(rows)
    assert result
    primary = Path(result)
    shard = tmp_path / 'shard_1' / primary.name
    assert primary.read_bytes() == shard.read_bytes()
    assert len(calls) == 1
    for path in (primary, shard):
        data = mgr.load_snapshot(str(path))
        assert data['memory_count'] == 1
        assert data['memories'] == [{'thought': 'fictional original'}]
    assert not list(tmp_path.rglob('*.tmp'))


@pytest.mark.parametrize('fault', ['serialize', 'flush', 'replace'])
def test_daily_failure_preserves_previous_backups(tmp_path, monkeypatch, fault):
    from project_guardian import memory_snapshot as module
    from datetime import datetime
    class Frozen(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 1, 2, 12)
    monkeypatch.setattr(module, 'datetime', Frozen)
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    original = {'memories': [{'thought': 'fictional prior'}], 'memory_count': 1}
    for name in ('daily_20260101.json', 'daily_20260102.json'):
        (tmp_path / name).write_text(json.dumps(original), encoding='utf-8')
    before = {p: p.read_bytes() for p in tmp_path.glob('daily_*.json')}
    def fail(*args, **kwargs):
        assert {p: p.read_bytes() for p in tmp_path.glob('daily_*.json')} == before
        raise OSError('synthetic daily staging/publication failure')
    if fault == 'serialize':
        monkeypatch.setattr(module.json, 'dump', fail)
    elif fault == 'flush':
        monkeypatch.setattr(module.os, 'fsync', fail)
    else:
        monkeypatch.setattr(module.os, 'replace', fail)
    assert mgr.create_daily_snapshot([{'thought': 'fictional next'}]) == ''
    assert {p: p.read_bytes() for p in tmp_path.glob('daily_*.json')} == before
    assert all(mgr.load_snapshot(str(p)) == original for p in before)
    assert not list(tmp_path.glob('*.tmp'))


@pytest.mark.parametrize('day', [2, 3])
def test_daily_success_retires_only_older_dates(tmp_path, monkeypatch, day):
    from project_guardian import memory_snapshot as module
    from datetime import datetime
    class Frozen(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 1, day, 12)
    monkeypatch.setattr(module, 'datetime', Frozen)
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    for date in (1, 2, 4):
        (tmp_path / f'daily_2026010{date}.json').write_text('{"memories": []}', encoding='utf-8')
    newer = tmp_path / 'daily_20260104.json'
    original = newer.read_bytes()
    result = mgr.create_daily_snapshot([{'thought': 'fictional next'}])
    assert Path(result).name == f'daily_2026010{day}.json'
    assert mgr.load_snapshot(result)['memories'] == [{'thought': 'fictional next'}]
    assert newer.read_bytes() == original
    assert set(p.name for p in tmp_path.glob('daily_*.json')) == {Path(result).name, newer.name}
    assert not list(tmp_path.glob('*.tmp'))


def test_daily_retention_failure_reports_committed_backup(tmp_path, monkeypatch, caplog):
    from project_guardian import memory_snapshot as module
    from datetime import datetime
    class Frozen(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 1, 2, 12)
    monkeypatch.setattr(module, 'datetime', Frozen)
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    old = tmp_path / 'daily_20260101.json'
    old.write_text('{"memories": []}', encoding='utf-8')
    before = old.read_bytes()
    unlink = Path.unlink
    def fail_old(path, *args, **kwargs):
        if path == old:
            raise OSError('synthetic retention failure')
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'unlink', fail_old)
    result = mgr.create_daily_snapshot([{'thought': 'fictional next'}])
    assert result and mgr.load_snapshot(result)['memory_count'] == 1
    assert old.read_bytes() == before
    assert 'synthetic retention failure' in caplog.text
    assert not list(tmp_path.glob('*.tmp'))
