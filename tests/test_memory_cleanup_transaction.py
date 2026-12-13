"""Transactional cleanup through real public callers; disposable JSON only."""
from __future__ import annotations

import json
import sys
import threading
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(_ROOT / "project_guardian")]
    package.__package__ = "project_guardian"
    sys.modules["project_guardian"] = package

from project_guardian.memory import MemoryCore


def _open(path):
    return MemoryCore(str(path), enable_timeline_logging=False, enable_vector_search=False)


def _seed(tmp_path, count=4):
    path = tmp_path / "synthetic.json"
    rows = [
        {"time": (datetime.now() - timedelta(days=100)).isoformat(),
         "thought": f"Synthetic archived ledger row {i}", "category": "ledger",
         "priority": 0.1, "metadata": {"row": i}}
        for i in range(count)
    ]
    rows.append({"time": datetime.now().isoformat(),
                 "thought": "Synthetic recent correction", "category": "ledger",
                 "priority": 0.9, "metadata": {"revision": 2}})
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path, rows, _open(path)


def _clean(core, operation):
    if operation == "consolidate":
        return core.consolidate(max_memories=1, keep_recent_days=30)
    return core.cleanup_old_memories(days=90)


@pytest.mark.parametrize("operation", ["consolidate", "age"])
@pytest.mark.parametrize("fault", ["false", "exception", "unknown"])
def test_failed_save_restores_live_and_durable_rows(tmp_path, monkeypatch, operation, fault):
    path, rows, core = _seed(tmp_path)
    before = path.read_bytes()
    def fail():
        if fault == "exception":
            raise OSError("synthetic disk full")
        return False if fault == "false" else None
    with monkeypatch.context() as patch:
        patch.setattr(core, "_save", fail)
        result = _clean(core, operation)
    assert result["action"] == "error" and result["no_op_reason"] == "save_failed", result
    assert result["persisted"] is False and result["removed"] == 0
    assert result["action_taken"] is False
    assert result["original_count"] == result["final_count"] == len(rows)
    assert core.dump_all() == rows and path.read_bytes() == before
    assert _open(path).dump_all() == rows
    core.remember("Synthetic later write must retain earlier history", priority=0.9)
    assert _open(path).dump_all()[:-1] == rows


@pytest.mark.parametrize("operation", ["consolidate", "age"])
def test_success_persists_selection_and_reopens(tmp_path, operation):
    path, rows, core = _seed(tmp_path)
    result = _clean(core, operation)
    assert result["action"] == ("consolidated" if operation == "consolidate" else "cleaned")
    assert result["persisted"] is True and result["removed"] == len(rows) - 1
    assert core.dump_all() == _open(path).dump_all() == [rows[-1]]


@pytest.mark.parametrize("operation", ["consolidate", "age"])
def test_fenced_corrupt_primary_not_a_successful_noop(tmp_path, operation):
    path = tmp_path / "corrupt.json"
    original = b'[{"thought": "synthetic'
    path.write_bytes(original)
    core = _open(path)
    assert core.persistence_blocked
    result = _clean(core, operation)
    assert result["action"] == "error" and result["persisted"] is False
    assert result["removed"] == 0 and result["action_taken"] is False
    assert core.persistence_blocked and _open(path).persistence_blocked
    assert path.read_bytes() == original


@pytest.mark.parametrize("operation", ["consolidate", "age"])
def test_stale_writer_does_not_erase_peer(tmp_path, operation):
    path, rows, stale = _seed(tmp_path)
    peer = _open(path)
    peer.remember("Synthetic peer observation with durable metadata", priority=0.9)
    saved = path.read_bytes()
    result = _clean(stale, operation)
    assert result["action"] == "error" and result["persisted"] is False, result
    assert result["removed"] == 0 and stale.persistence_blocked
    assert stale.memory_log == rows and path.read_bytes() == saved
    assert _open(path).dump_all() == peer.dump_all()


@pytest.mark.parametrize("operation", ["consolidate", "age"])
def test_same_instance_writer_waits_for_cleanup_commit(tmp_path, monkeypatch, operation):
    path, rows, core = _seed(tmp_path)
    saving, release, writer_ready, writer_entered = (threading.Event() for _ in range(4))
    original_save, original_remember = core._save, core._remember_committed
    outcomes, errors = [], []
    def save():
        if threading.current_thread().name == "cleanup-test":
            saving.set()
            if not release.wait(5):
                raise RuntimeError("test synchronization timeout")
        return original_save()
    def remember(*args, **kwargs):
        writer_entered.set()
        return original_remember(*args, **kwargs)
    def clean():
        try:
            outcomes.append(_clean(core, operation))
        except Exception as exc:
            errors.append(exc)
    def write():
        try:
            writer_ready.set()
            core.remember("Synthetic concurrent writer retains durable record", priority=0.9)
        except Exception as exc:
            errors.append(exc)
    monkeypatch.setattr(core, "_save", save)
    monkeypatch.setattr(core, "_remember_committed", remember)
    cleanup_thread = threading.Thread(target=clean, name="cleanup-test", daemon=True)
    writer_thread = threading.Thread(target=write, daemon=True)
    cleanup_thread.start()
    try:
        assert saving.wait(5)
        writer_thread.start()
        assert writer_ready.wait(5)
        entered_before_commit = writer_entered.wait(0.25)
    finally:
        release.set()
        cleanup_thread.join(5)
        if writer_thread.ident is not None:
            writer_thread.join(5)
    assert not cleanup_thread.is_alive() and not writer_thread.is_alive()
    assert not errors and not entered_before_commit
    assert outcomes[0]["persisted"] is True
    saved = _open(path).dump_all()
    assert saved[0] == rows[-1] and len(saved) == 2
    assert saved == core.dump_all()


@pytest.mark.parametrize("fault", [False, True], ids=["success", "failure"])
def test_enhanced_consolidation_commits_before_vector_work(tmp_path, monkeypatch, fault):
    from project_guardian.memory_vector import EnhancedMemoryCore, VectorMemory
    path, rows, _ = _seed(tmp_path)
    enhanced = EnhancedMemoryCore(json_filepath=str(path), enable_vector=False)
    vector = VectorMemory(index_path=str(tmp_path / "v" / "index.faiss"),
                          metadata_path=str(tmp_path / "v" / "metadata.json"), lazy=True)
    enhanced.vector_memory = vector
    calls = []
    before = path.read_bytes()
    def reconcile(kept, safe_max):
        calls.append((json.loads(path.read_bytes()), list(kept)))
        raise OSError("synthetic optional vector failure")
    def load():
        calls.append("premature load")
    monkeypatch.setattr(vector, "_reconcile_with_memories", reconcile)
    monkeypatch.setattr(vector, "load_if_needed", load)
    if fault:
        monkeypatch.setattr(enhanced.json_memory, "_save", lambda: False)
    result = enhanced.consolidate(max_memories=1, keep_recent_days=30)
    if fault:
        assert result["action"] == "error" and result["persisted"] is False
        assert not calls and not vector.degraded
        assert path.read_bytes() == before and enhanced.json_memory.dump_all() == rows
    else:
        assert result["action"] == "consolidated" and result["persisted"] is True
        assert calls == [([rows[-1]], [rows[-1]])]
        assert result["vector_rebuild_status"] == "failed"
        assert result["vector_rebuild_success"] is False and vector.degraded
        assert _open(path).dump_all() == [rows[-1]]


def test_enhanced_age_cleanup_marks_vector_stale_after_commit(tmp_path):
    from project_guardian.memory_vector import EnhancedMemoryCore, VectorMemory
    path, rows, _ = _seed(tmp_path)
    enhanced = EnhancedMemoryCore(json_filepath=str(path), enable_vector=False)
    enhanced.vector_memory = VectorMemory(index_path=str(tmp_path / "v" / "index.faiss"),
                                         metadata_path=str(tmp_path / "v" / "metadata.json"), lazy=True)
    result = enhanced.cleanup_old_memories(days=90, min_priority_to_keep=0.3)
    assert result["persisted"] is True and result["action"] == "cleaned"
    assert result["vector_rebuild_status"] == "deferred"
    assert enhanced.vector_memory.degraded and enhanced.vector_memory.rebuild_pending
    assert _open(path).dump_all() == [rows[-1]]


def test_monitor_failed_save_does_not_force_trim(tmp_path, monkeypatch):
    from project_guardian import monitoring
    path, rows, core = _seed(tmp_path, count=600)
    guardian = types.SimpleNamespace(config={}, memory=core, web_reader=None, proposal_system=None)
    monitor = monitoring.SystemMonitor(core, guardian)
    before = path.read_bytes()
    monkeypatch.setattr(core, "_save", lambda: False)
    def unexpected_trim(*args):
        pytest.fail("failed primary save must not trigger raw force trim")
    monkeypatch.setattr(monitor, "_force_trim_memory", unexpected_trim)
    result = monitor._perform_cleanup(memory_threshold=20,
        reason=monitoring.CLEANUP_REASON_MEMORY_COUNT_THRESHOLD)
    assert result["outcome"] == monitoring.CLEANUP_OUTCOME_FAILED, result
    assert result["action_taken"] is False and result["no_op_reason"] == "save_failed"
    assert core.dump_all() == rows and path.read_bytes() == before
    assert _open(path).dump_all() == rows


@pytest.mark.parametrize("operation", ["consolidate", "age"])
@pytest.mark.parametrize("fault", ["none", "save", "stale"])
def test_mixed_timestamp_cleanup(tmp_path, monkeypatch, operation, fault):
    from datetime import timezone
    from project_guardian import memory_cleanup

    now = datetime(2026, 1, 15, 12)
    cutoff = now - timedelta(days=30)
    instant = cutoff.astimezone(timezone.utc)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(memory_cleanup, "datetime", FrozenDatetime)
    stamps = [
        ((cutoff - timedelta(seconds=1)).isoformat(), 0.1, False),
        ((instant - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"), 0.1, False),
        ((instant - timedelta(seconds=1)).astimezone(timezone(timedelta(hours=14))).isoformat(), 0.1, False),
        (instant.astimezone(timezone(timedelta(hours=-12))).isoformat(), 0.1, True),
        (cutoff.isoformat(), 0.1, True),
        ((instant + timedelta(seconds=1)).isoformat(), 0.1, True),
        ((instant - timedelta(days=2)).isoformat(), 0.9, True),
        ("invalid", 0.1, True),
        ("", 0.1, True),
    ]
    rows = [{"time": stamp, "thought": f"Synthetic timezone row {i}",
             "category": "ledger", "priority": priority, "metadata": {"row": i}}
            for i, (stamp, priority, _) in enumerate(stamps)]
    path = tmp_path / "mixed.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    core = _open(path)
    if fault == "save":
        monkeypatch.setattr(core, "_save", lambda: False)
    elif fault == "stale":
        peer = _open(path)
        peer.remember("Synthetic peer write", priority=0.9)
    before = path.read_bytes()
    if operation == "consolidate":
        result = core.consolidate(max_memories=6, keep_recent_days=30)
    else:
        result = core.cleanup_old_memories(days=30)
    if fault != "none":
        assert result["no_op_reason"] == "save_failed", result
        assert result["persisted"] is False and result["removed"] == 0
        assert core.memory_log == rows and path.read_bytes() == before
        assert _open(path).dump_all() == json.loads(before)
        if fault == "stale":
            assert core.persistence_blocked
    else:
        assert result["persisted"] is True and result["removed"] == 3, result
        expected = [row for row, (_, _, keep) in zip(rows, stamps) if keep]
        if operation == "consolidate":
            expected = [row for row in expected if row["priority"] == 0.1] + [rows[6]]
        assert core.dump_all() == _open(path).dump_all() == expected
