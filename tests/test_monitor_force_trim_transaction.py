"""Actual primary storage and monitor force-trim failure/commit receipts."""
import copy
import json
import logging
import os
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from tests.test_memory_cleanup_transaction import _open
from project_guardian import memory as memory_module, monitoring

PRIVATE = "SYNTH_TRIM_PRIVATE_DIAGNOSTIC"


class PrivateFault(OSError):
    def __init__(self):
        super().__init__(PRIVATE)
        self.formatted = []

    def __str__(self):
        self.formatted.append("str")
        return PRIVATE

    def __repr__(self):
        self.formatted.append("repr")
        return PRIVATE


def _seed(tmp_path, count=60, lazy=False):
    path = tmp_path / "primary.json"
    rows = [{"time": datetime.now().isoformat(), "thought": f"Synthetic retained primary observation {i}",
             "priority": 0.9, "category": "fact", "metadata": {"row": i}}
            for i in range(count)]
    path.write_text(json.dumps(rows), encoding="utf-8")
    core = memory_module.MemoryCore(str(path), enable_timeline_logging=False,
                                    enable_vector_search=False, lazy_load=lazy)
    guardian = SimpleNamespace(config={}, memory=core, web_reader=None, proposal_system=None)
    monitor = monitoring.SystemMonitor(core, guardian)
    return path, rows, core, monitor


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    import socket
    def deny(*args, **kwargs):
        pytest.fail("network use forbidden in synthetic force trim fixture")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    # Keep cleanup's optional caches/host pressure out of the storage fault tests.
    monkeypatch.setattr(monitoring.SystemMonitor, "_clear_caches", lambda *a: {})
    from project_guardian import startup_runtime_guard, memory_noise
    monkeypatch.setattr(startup_runtime_guard, "should_skip_nonessential_remember", lambda *a: False)
    monkeypatch.setattr(memory_noise, "routine_autonomy_remember_suppressed", lambda *a: False)


def _clean(caplog, capsys, fault, result):
    stream = capsys.readouterr()
    assert PRIVATE not in caplog.text + stream.out + stream.err + json.dumps(result)
    assert fault.formatted == []
    assert not any(r.exc_info or r.stack_info for r in caplog.records if r.name == monitoring.__name__)


@pytest.mark.parametrize("fault_kind", ["false", "raise", "replace_before"])
def test_direct_failed_trim_preserves_exact_primary(tmp_path, monkeypatch, caplog, capsys, fault_kind):
    path, rows, core, monitor = _seed(tmp_path)
    before, digest = path.read_bytes(), core._primary_digest
    caplog.set_level(logging.INFO, logger=monitoring.__name__)
    fault = PrivateFault()
    seen = []
    real_replace = os.replace
    real_save = core._save

    def failed_save(*args, **kwargs):
        seen.append(copy.deepcopy(core.memory_log))
        if fault_kind == "false":
            return False
        if fault_kind == "raise":
            raise fault
        return real_save(*args, **kwargs)

    def fail_replace(source, destination):
        if os.fspath(destination) == str(path):
            raise fault
        return real_replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(core, "_save", failed_save)
        if fault_kind == "replace_before":
            patch.setattr(memory_module.os, "replace", fail_replace)
        result = monitor._force_trim_memory(core, 20)
    assert (len(core.memory_log), len(json.loads(path.read_bytes())), len(seen[0])) == (60, 60, 60)
    assert seen == [rows]
    assert core.memory_log == rows and core._primary_digest == digest
    assert path.read_bytes() == before and _open(path).memory_log == rows
    assert not core.persistence_blocked
    assert result["success"] is False and result["persisted"] is False
    assert result["memory_before"] == result["memory_after"] == 60 and result["removed"] == 0
    assert "Force trimmed memory" not in caplog.text
    _clean(caplog, capsys, fault, result)
    retry = monitor._force_trim_memory(core, 20)
    assert retry["success"] and retry["persisted"] is True and retry["removed"] == 40
    assert _open(path).memory_log == core.memory_log == rows[-20:]


@pytest.mark.parametrize("mode", ["replace_after", "readback", "false_after_commit", "true_without_commit"])
def test_direct_uncertain_publication_fences_and_does_not_claim_success(tmp_path, monkeypatch, caplog, capsys, mode):
    path, rows, core, monitor = _seed(tmp_path)
    before = path.read_bytes()
    fault = PrivateFault()
    real_replace, real_digest, real_save = os.replace, core._current_primary_digest, core._save

    def replace(source, destination):
        real_replace(source, destination)
        if os.fspath(destination) == str(path):
            raise fault

    def digest():
        if path.read_bytes() != before:
            raise fault
        return real_digest()

    def false_after(*args, **kwargs):
        assert real_save(*args, **kwargs) is True
        return False

    with monkeypatch.context() as patch:
        if mode == "replace_after":
            patch.setattr(memory_module.os, "replace", replace)
        elif mode == "readback":
            patch.setattr(core, "_current_primary_digest", digest)
        elif mode == "false_after_commit":
            patch.setattr(core, "_save", false_after)
        else:
            patch.setattr(core, "_save", lambda **kw: True)
        result = monitor._force_trim_memory(core, 20)
    assert core.persistence_blocked and core.get_memory_count() is None
    assert result["success"] is False and result["persisted"] is None
    assert result["memory_after"] is None and result["removed"] == 0
    if mode == "true_without_commit":
        assert path.read_bytes() == before and core.memory_log == rows
    else:
        assert _open(path).memory_log == rows[-20:]
        if mode != "false_after_commit":
            assert core.memory_log == rows
    assert "Force trimmed memory" not in caplog.text
    _clean(caplog, capsys, fault, result)


@pytest.mark.parametrize("mode", ["stale_peer", "missing", "changed_corrupt", "blocked_corrupt"])
def test_trim_refuses_stale_or_blocked_primary(tmp_path, monkeypatch, mode):
    path, rows, core, monitor = _seed(tmp_path)
    if mode == "stale_peer":
        peer = _open(path)
        peer.remember("Synthetic peer writer must survive monitor trim", priority=0.9)
    elif mode == "missing":
        path.unlink()
    elif mode == "changed_corrupt":
        path.write_bytes(b"{synthetic unreadable")
    else:
        path.write_bytes(b"{synthetic unreadable")
        core.load()
    before = path.read_bytes() if path.exists() else None
    original = copy.deepcopy(core.memory_log)
    digest = core._primary_digest
    calls = []
    monkeypatch.setattr(core, "_save", lambda *a, **kw: calls.append(True))
    result = monitor._force_trim_memory(core, 20)
    assert not calls and core.memory_log == original and core._primary_digest == digest
    assert (path.read_bytes() if path.exists() else None) == before
    assert core.persistence_blocked and core.get_memory_count() is None
    assert result["success"] is False and result["memory_after"] is None and result["removed"] == 0


@pytest.mark.parametrize("lazy", [False, True])
def test_direct_healthy_exact_recent_selection(tmp_path, lazy):
    path, rows, core, monitor = _seed(tmp_path, lazy=lazy)
    result = monitor._force_trim_memory(core, 20)
    assert core.memory_log == _open(path).memory_log == rows[-20:]
    assert result["success"] and result["persisted"] is True and result["removed"] == 40
    assert result["memory_before"] == 60 and result["memory_after"] == 20
    before = path.read_bytes()
    no_op = monitor._force_trim_memory(core, 20)
    assert no_op["success"] and not no_op["action_taken"] and no_op["removed"] == 0
    assert no_op["persisted"] is None and path.read_bytes() == before


def test_same_instance_writer_waits_for_trim_selection_and_commit(tmp_path, monkeypatch):
    path, rows, core, monitor = _seed(tmp_path)
    real_save = core._save
    entered, release, writer_started, writer_done = (threading.Event() for _ in range(4))
    observed, failures, results = [], [], []

    def paused_save(*args, **kwargs):
        if threading.current_thread().name == "synthetic-trimmer":
            observed.append(copy.deepcopy(core.memory_log))
            entered.set()
            assert release.wait(5)
        return real_save(*args, **kwargs)

    def trim():
        try:
            results.append(monitor._force_trim_memory(core, 20))
        except Exception as exc:
            failures.append(exc)

    def writer():
        writer_started.set()
        try:
            core.remember("Synthetic concurrent writer after force trim must survive", priority=0.9)
        except Exception as exc:
            failures.append(exc)
        finally:
            writer_done.set()

    monkeypatch.setattr(core, "_save", paused_save)
    t = threading.Thread(target=trim, name="synthetic-trimmer")
    w = threading.Thread(target=writer, name="synthetic-writer")
    t.start()
    try:
        assert entered.wait(5)
        w.start()
        assert writer_started.wait(5)
        premature = writer_done.wait(0.15)
    finally:
        release.set()
        t.join(5)
        if w.ident is not None:
            w.join(5)
    assert not t.is_alive() and not w.is_alive() and not failures
    assert observed == [rows] and not premature
    assert results[0]["success"]
    reopened = _open(path).memory_log
    assert reopened[:-1] == rows[-20:] and len(reopened) == 21
    assert reopened[-1]["thought"].startswith("Synthetic concurrent writer")
    assert core.memory_log == reopened


@pytest.mark.parametrize("mode", ["success", "false", "raise", "readback"])
def test_monitor_fallback_reports_prior_commit_and_trim_truth(tmp_path, monkeypatch, caplog, capsys, mode):
    path, rows, core, monitor = _seed(tmp_path)
    real_consolidate, real_save, real_digest = core.consolidate, core._save, core._current_primary_digest
    calls, prior = [], []
    fault = PrivateFault()

    def over_target(*args, **kwargs):
        result = real_consolidate(max_memories=40, keep_recent_days=30)
        assert result["persisted"] and result["removed"] == 20
        prior.append((path.read_bytes(), copy.deepcopy(core.memory_log)))
        return result

    def save(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            if mode == "false":
                return False
            if mode == "raise":
                raise fault
        return real_save(*args, **kwargs)

    def digest():
        if prior and path.read_bytes() != prior[0][0]:
            raise fault
        return real_digest()

    monkeypatch.setattr(core, "consolidate", over_target)
    monkeypatch.setattr(core, "_save", save)
    if mode == "readback":
        monkeypatch.setattr(core, "_current_primary_digest", digest)
    caplog.set_level(logging.INFO, logger=monitoring.__name__)
    result = monitor._perform_cleanup(20)
    assert len(calls) >= 2 and len(prior) == 1
    assert result["memory_before"] == 60 and result["action_taken"] is True
    assert result["consolidation_persisted"] is True
    if mode == "success":
        assert result["outcome"] == "consolidated" and result["removed"] == 40
        assert result["force_trim"]["persisted"] is True and result["memory_after"] == 20
        assert _open(path).memory_log == core.memory_log == prior[0][1][-20:]
        assert monitor._post_cleanup_quiet_until is not None
    else:
        assert result["outcome"] == "failed" and result["removed"] == 20
        assert result["force_trim"]["success"] is False
        assert "Consolidated:" not in caplog.text and "Force trimmed memory" not in caplog.text
        assert monitor._post_cleanup_quiet_until is None
        assert core.memory_log == prior[0][1]
        if mode == "readback":
            assert core.persistence_blocked and result["memory_after"] is None
            assert _open(path).memory_log == prior[0][1][-20:]
        else:
            assert result["memory_after"] == 40 and path.read_bytes() == prior[0][0]
            assert not core.persistence_blocked and _open(path).memory_log == prior[0][1]
    assert not monitor._cleanup_in_progress
    _clean(caplog, capsys, fault, result)


def test_monitor_unknown_count_does_not_start_cleanup(tmp_path, monkeypatch):
    path, rows, core, monitor = _seed(tmp_path)
    path.write_bytes(b"{synthetic corrupt")
    core.load()
    before = path.read_bytes()
    monkeypatch.setattr(core, "consolidate", lambda **kw: pytest.fail("unknown count starts cleanup"))
    result = monitor._perform_cleanup(20)
    assert result["outcome"] == "failed" and not result["action_taken"]
    assert result["memory_before"] is None and result["memory_after"] is None
    assert path.read_bytes() == before and core.persistence_blocked


def test_direct_unsupported_and_enhanced_authority_refused(tmp_path):
    path, rows, core, monitor = _seed(tmp_path)
    fake = SimpleNamespace(memory_log=copy.deepcopy(rows), _save=lambda: True)
    result = monitor._force_trim_memory(fake, 20)
    assert fake.memory_log == rows and not result["success"]
    from project_guardian.memory_vector import EnhancedMemoryCore
    enhanced = EnhancedMemoryCore(str(path), enable_vector=False)
    enhanced_monitor = monitoring.SystemMonitor(enhanced, monitor.guardian)
    result = enhanced_monitor._force_trim_memory(enhanced.json_memory, 20)
    assert not result["success"] and _open(path).memory_log == rows


def test_caller_reentrancy_and_queued_write_survive_fallback(tmp_path, monkeypatch):
    path, rows, core, monitor = _seed(tmp_path)
    original_consolidate = core.consolidate
    duplicate = []

    def consolidate(*args, **kwargs):
        duplicate.append(monitor._perform_cleanup(20))
        monitor._queue_or_write_memory("Synthetic queued observation after fallback trim",
                                       category="fact", priority=0.9)
        return original_consolidate(max_memories=40, keep_recent_days=30)

    monkeypatch.setattr(core, "consolidate", consolidate)
    result = monitor._perform_cleanup(20)
    assert duplicate[0]["no_op_reason"] == "cleanup_already_in_progress"
    assert result["outcome"] == "consolidated" and result["memory_after"] == 20
    assert result["force_trim"]["removed"] == 20 and result["removed"] == 40
    assert result["queued_writes_processed"] == 1
    assert not monitor._cleanup_in_progress and not monitor._pending_memory_writes
    assert len(_open(path).memory_log) == 21
    assert _open(path).memory_log[-1]["thought"] == "Synthetic queued observation after fallback trim"



def test_peer_commit_between_selection_and_save_fences(tmp_path, monkeypatch):
    path, rows, core, monitor = _seed(tmp_path)
    peer = _open(path)
    real_save = core._save

    def interposed_save(*args, **kwargs):
        peer.remember("Synthetic peer commit during fallback selection must remain", priority=0.9)
        return real_save(*args, **kwargs)

    monkeypatch.setattr(core, "_save", interposed_save)
    result = monitor._force_trim_memory(core, 20)
    assert core.persistence_blocked and core.memory_log == rows
    assert result["success"] is False and result["memory_after"] is None and result["removed"] == 0
    assert _open(path).memory_log == peer.memory_log
    assert len(peer.memory_log) == 61


@pytest.mark.parametrize("fail", [False, True])
def test_monitor_count_increase_fallback_retains_confirmed_removals(tmp_path, monkeypatch, caplog, fail):
    path, rows, core, monitor = _seed(tmp_path)
    real_consolidate, real_save = core.consolidate, core._save
    additions = [{"time": datetime.now().isoformat(), "thought": f"Synthetic concurrent observation {i}",
                  "category": "fact", "priority": 0.9, "metadata": {}}
                 for i in range(25)]
    after_first = []
    def consolidate(*args, **kwargs):
        result = real_consolidate(max_memories=40, keep_recent_days=30)
        assert result["persisted"] is True and result["removed"] == 20
        assert real_save(replacement_log=core.memory_log + additions) is True
        result["final_count"] = 65
        after_first.append(copy.deepcopy(core.memory_log))
        return result
    def save(*args, **kwargs):
        if after_first and fail:
            return False
        return real_save(*args, **kwargs)
    monkeypatch.setattr(core, "consolidate", consolidate)
    monkeypatch.setattr(core, "_save", save)
    result = monitor._perform_cleanup(20)
    assert "Memory count increased during cleanup" in caplog.text
    assert result["consolidation_persisted"] and result["action_taken"]
    assert result["force_trim"]["memory_before"] == 65
    if fail:
        assert result["outcome"] == "failed" and result["memory_after"] == 65
        assert result["removed"] == 20 and _open(path).memory_log == after_first[0]
        assert monitor._post_cleanup_quiet_until is None
    else:
        assert result["outcome"] == "consolidated" and result["memory_after"] == 20
        assert result["removed"] == 65  # 20 prior + 45 fallback, not net count delta.
        assert _open(path).memory_log == after_first[0][-20:]



@pytest.mark.parametrize("fail", [False, True])
def test_monitor_fallback_without_prior_commit(tmp_path, monkeypatch, fail):
    path, rows, core, monitor = _seed(tmp_path)
    before = path.read_bytes()
    monkeypatch.setattr(core, "consolidate", lambda **kw: {
        "action": "no_action_needed", "action_taken": False, "persisted": None,
        "original_count": 60, "final_count": 60, "removed": 0,
        "no_op_reason": "memory_count_below_threshold", "error": None})
    if fail:
        monkeypatch.setattr(core, "_save", lambda *a, **kw: False)
    result = monitor._perform_cleanup(20)
    assert not result["consolidation_persisted"]
    if fail:
        assert result["outcome"] == "failed" and not result["action_taken"]
        assert result["removed"] == 0 and result["memory_after"] == 60
        assert path.read_bytes() == before and core.memory_log == rows
        assert monitor._post_cleanup_quiet_until is None
    else:
        assert result["outcome"] == "consolidated" and result["action_taken"]
        assert result["no_op_reason"] is None and result["error"] is None
        assert result["removed"] == 40 and result["memory_after"] == 20
        assert _open(path).memory_log == core.memory_log == rows[-20:]


@pytest.mark.parametrize("mode", ["false_after_commit", "raise_after_commit", "readback",
                                  "false_before_commit", "raise_before_commit"])
def test_failed_monitor_fallback_retains_or_confirms_queue(tmp_path, monkeypatch, caplog, capsys, mode):
    """A real prior consolidation and fallback cannot discard queued observations."""
    path, rows, core, monitor = _seed(tmp_path)
    original_consolidate, original_save, original_digest = (
        core.consolidate, core._save, core._current_primary_digest)
    actual_load = core.load
    queued = "Synthetic queued observation must survive failed fallback"
    metadata = {"synthetic": ["preserved", 7]}
    prior, saves = [], []
    fault = PrivateFault()

    def consolidate(*args, **kwargs):
        monitor._queue_or_write_memory(queued, category="fact", priority=0.9, metadata=metadata)
        result = original_consolidate(max_memories=40, keep_recent_days=30)
        assert result["persisted"] is True
        prior.append(path.read_bytes())
        return result

    def save(*args, **kwargs):
        saves.append(True)
        if len(saves) == 2:
            if mode == "false_before_commit":
                return False
            if mode == "raise_before_commit":
                raise fault
            if mode == "false_after_commit":
                assert original_save(*args, **kwargs) is True
                return False
            if mode == "raise_after_commit":
                assert original_save(*args, **kwargs) is True
                raise fault
        return original_save(*args, **kwargs)

    def digest():
        if prior and path.read_bytes() != prior[0]:
            raise fault
        return original_digest()

    caplog.set_level(logging.INFO, logger=monitoring.__name__)
    with monkeypatch.context() as patch:
        patch.setattr(core, "consolidate", consolidate)
        patch.setattr(core, "_save", save)
        patch.setattr(core, "load", lambda: pytest.fail("cleanup must not automatically reload"))
        if mode == "readback":
            patch.setattr(core, "_current_primary_digest", digest)
        result = monitor._perform_cleanup(20)
    persisted = _open(path).memory_log
    retained = monitor._pending_memory_writes
    # Exact independent counterexample: observation must be on disk OR in queue.
    assert any(x["thought"] == queued for x in persisted + retained)
    assert result["outcome"] == "failed" and result["removed"] == 20
    assert result["action_taken"] and result["consolidation_persisted"] is True
    assert monitor._post_cleanup_quiet_until is None and not monitor._cleanup_in_progress
    assert "Consolidated:" not in caplog.text
    if mode in ("false_before_commit", "raise_before_commit"):
        assert not core.persistence_blocked and result["memory_after"] == 40
        assert len(persisted) == 41 and persisted[-1]["thought"] == queued
        assert persisted[-1]["metadata"] == metadata and not retained
        assert result["queued_writes_processed"] == 1 and result["queued_writes_pending"] == 0
        assert len(saves) == 3
    else:
        assert core.persistence_blocked and result["memory_after"] is None
        assert len(persisted) == 20 and all(x["thought"] != queued for x in persisted)
        assert retained == [{"thought": queued, "category": "fact", "priority": 0.9,
                             "metadata": metadata}]
        assert result["queued_writes_processed"] == 0 and result["queued_writes_pending"] == 1
        assert "Processed 1 memory writes successfully" not in caplog.text
        assert "Confirmed 1 queued memory writes" not in caplog.text
        assert len(saves) == 2
        blocked_bytes = path.read_bytes()
        assert monitor._process_pending_memory_writes() == 0
        assert path.read_bytes() == blocked_bytes and len(retained) == 1
        # Explicit legitimate recovery of the same disposable primary.
        actual_load()
        assert not core.persistence_blocked
        retry = monitor._perform_cleanup(100)
        assert retry["queued_writes_processed"] == 1 and retry["queued_writes_pending"] == 0
        assert monitor._process_pending_memory_writes() == 0
        reopened = _open(path).memory_log
        assert len(reopened) == 21 and reopened[:-1] == persisted
        assert reopened[-1]["thought"] == queued and reopened[-1]["metadata"] == metadata
        assert not retained
    _clean(caplog, capsys, fault, result)


@pytest.mark.parametrize("mode", ["false_save", "raise_save", "suppressed"])
def test_queue_drain_removes_only_confirmed_prefix(tmp_path, monkeypatch, caplog, capsys, mode):
    path, rows, core, monitor = _seed(tmp_path, count=4)
    thoughts = [f"Synthetic queued observation number {i}" for i in range(3)]
    monitor._cleanup_in_progress = True
    for i, thought in enumerate(thoughts):
        monitor._queue_or_write_memory(thought, category="fact", priority=0.8,
                                       metadata={"ordinal": i})
    monitor._cleanup_in_progress = False
    original_save = core._save
    attempts = []
    fault = PrivateFault()

    def save(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 2:
            if mode == "false_save":
                return False
            if mode == "raise_save":
                raise fault
        return original_save(*args, **kwargs)

    from project_guardian import startup_runtime_guard
    with monkeypatch.context() as patch:
        patch.setattr(core, "_save", save)
        if mode == "suppressed":
            patch.setattr(startup_runtime_guard, "should_skip_nonessential_remember",
                          lambda category, priority, thought: thought == thoughts[1])
        caplog.set_level(logging.INFO, logger=monitoring.__name__)
        confirmed = monitor._process_pending_memory_writes()
    assert confirmed == 1
    assert len(attempts) == (1 if mode == "suppressed" else 2)
    assert _open(path).memory_log == core.memory_log
    assert [r["thought"] for r in core.memory_log] == [r["thought"] for r in rows] + thoughts[:1]
    assert [r["thought"] for r in monitor._pending_memory_writes] == thoughts[1:]
    assert not core.persistence_blocked
    assert "Processed 3 memory writes successfully" not in caplog.text
    assert "Confirmed 1 queued memory writes" in caplog.text
    _clean(caplog, capsys, fault, {"confirmed": confirmed})
    assert monitor._process_pending_memory_writes() == 2
    assert monitor._process_pending_memory_writes() == 0
    assert not monitor._pending_memory_writes
    reopened = _open(path).memory_log
    assert reopened[:-3] == rows
    assert [(r["thought"], r["metadata"]) for r in reopened[-3:]] == [
        (thought, {"ordinal": i}) for i, thought in enumerate(thoughts)]
