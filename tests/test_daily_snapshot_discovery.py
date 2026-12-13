"""Daily backup discovery uses calendar dates, not filesystem timestamps."""
import os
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

from project_guardian.memory_snapshot import MemorySnapshot


def _file(root, name, mtime):
    path = root / name
    path.write_text('{"memories": []}', encoding='utf-8')
    os.utime(path, (mtime, mtime))
    return path


@pytest.mark.parametrize('older,newer', [('20260101', '20260102'), ('20251231', '20260101')])
def test_daily_discovery_calendar_order(tmp_path, older, newer):
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    expected = _file(tmp_path, f'daily_{newer}.json', 1700000000)
    _file(tmp_path, f'daily_{older}.json', 1700000100)
    assert mgr.get_latest_daily_snapshot() == str(expected)


def test_daily_discovery_excludes_invalid_entries(tmp_path):
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    expected = _file(tmp_path, 'daily_20240229.json', 1700000000)
    for name in ('daily_20250229.json', 'daily_20261301.json', 'daily_2026011.json',
                 'daily_20260101_extra.json', 'daily_00000101.json', 'daily_20260101.JSON',
                 'daily_20260230.json'):
        _file(tmp_path, name, 1700000200)
    (tmp_path / 'daily_20261231.json').mkdir()
    assert mgr.get_latest_daily_snapshot() == str(expected)


def test_daily_discovery_no_eligible_entries(tmp_path):
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    assert mgr.get_latest_daily_snapshot() is None
    _file(tmp_path, 'daily_invalid.json', 1700000100)
    (tmp_path / 'daily_20260101.json').mkdir()
    assert mgr.get_latest_daily_snapshot() is None


def test_daily_discovery_vanished_entry(tmp_path, monkeypatch):
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    expected = _file(tmp_path, 'daily_20260101.json', 1700000000)
    vanished = _file(tmp_path, 'daily_20260102.json', 1700000100)
    original = Path.glob
    def glob(path, pattern):
        entries = list(original(path, pattern))
        if path == tmp_path and pattern == 'daily_*.json':
            vanished.unlink()
        return iter(entries)
    monkeypatch.setattr(Path, 'glob', glob)
    assert mgr.get_latest_daily_snapshot() == str(expected)


def test_regular_discovery_still_uses_mtime(tmp_path):
    mgr = MemorySnapshot(str(tmp_path), backup_shards=1)
    _file(tmp_path, 'snapshot_20260102_000000.json', 1700000000)
    expected = _file(tmp_path, 'snapshot_20260101_000000.json', 1700000100)
    assert mgr.get_latest_snapshot() == str(expected)
