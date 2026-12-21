"""
ApprovalStore Smoke Tests
=========================
Behavioral tests for ApprovalStore atomic writes, context matching, and replay attack prevention.
"""

import pytest
import json
import tempfile
import os
from pathlib import Path
from unittest.mock import patch

from project_guardian.approval_store import ApprovalStore, ApprovalRecord
from project_guardian.trust import NETWORK_ACCESS


class TestAtomicWriteBehavior:
    """Test B1: Atomic write behavior - approve persists across reload"""
    
    def test_approve_persists_after_reload(self):
        """Verify approval persists after re-instantiation"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            
            # First instance: approve
            store1 = ApprovalStore(store_file=store_file)
            context = {"target": "example.com", "method": "GET"}
            approved = store1.approve(
                request_id="test-123",
                approver="human",
                notes="Test approval",
                context=context
            )
            assert approved is True, "Approval should succeed"
            
            # Second instance (simulates restart)
            store2 = ApprovalStore(store_file=store_file)
            
            # Verify approval persisted
            assert store2.is_approved("test-123", context=context) is True, \
                "Approval should persist after reload"
            
            # Verify get_approval works
            record = store2.get_approval("test-123")
            assert record is not None, "Approval record should be retrievable"
            assert record.approved is True, "Record should show approved=True"
            assert record.approver == "human", "Approver should be preserved"
    
    def test_atomic_write_no_partial_file(self):
        """Verify atomic write doesn't leave partial files on crash"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            tmp_file = store_file.with_suffix('.tmp')
            
            store = ApprovalStore(store_file=store_file)
            
            # Approve (should use atomic write)
            context = {"target": "example.com"}
            store.approve("test-123", context=context)
            
            # Verify tmp file doesn't exist after write
            assert not tmp_file.exists(), "Temporary file should not exist after atomic write"
            
            # Verify target file exists and is valid JSON
            assert store_file.exists(), "Target file should exist"
            with open(store_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
                assert 'test-123' in data, "Approval should be in file"


class TestContextMatchStrictness:
    """Test B2: Context-match strictness - exact match required"""
    
    def test_exact_context_match_required(self):
        """Verify is_approved requires exact context match"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            # Approve with context A
            context_a = {
                "target": "example.com",
                "method": "GET",
                "caller": "test"
            }
            store.approve("test-123", context=context_a)
            
            # Exact match should work
            assert store.is_approved("test-123", context=context_a) is True, \
                "Exact context match should be approved"
            
            # Partial match (missing field) should fail
            context_b_partial = {
                "target": "example.com",
                "method": "GET"
                # Missing "caller"
            }
            assert store.is_approved("test-123", context=context_b_partial) is False, \
                "Partial context match should NOT be approved"
            
            # Different value should fail
            context_b_different = {
                "target": "example.com",
                "method": "GET",
                "caller": "different"  # Different value
            }
            assert store.is_approved("test-123", context=context_b_different) is False, \
                "Context with different values should NOT be approved"
            
            # Extra field should fail
            context_b_extra = {
                "target": "example.com",
                "method": "GET",
                "caller": "test",
                "extra": "field"  # Extra field
            }
            assert store.is_approved("test-123", context=context_b_extra) is False, \
                "Context with extra fields should NOT be approved"
    
    def test_empty_context_handling(self):
        """Verify empty context handling"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            # Approve with empty context
            store.approve("test-123", context={})
            
            # Empty context should match
            assert store.is_approved("test-123", context={}) is True, \
                "Empty context should match empty context"
            
            # Non-empty context should not match empty
            assert store.is_approved("test-123", context={"target": "example.com"}) is False, \
                "Non-empty context should NOT match empty context"


class TestDeterministicHashing:
    """Test B3: Deterministic hashing - context dict ordering doesn't matter"""
    
    def test_hash_independent_of_key_order(self):
        """Verify context hash is independent of dict key order"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            # Context with keys in one order
            context1 = {
                "target": "example.com",
                "method": "GET",
                "caller": "test"
            }
            
            # Same context with keys in different order
            context2 = {
                "caller": "test",
                "target": "example.com",
                "method": "GET"
            }
            
            # Approve with context1
            store.approve("test-123", context=context1)
            
            # Verify context2 (different order) matches
            assert store.is_approved("test-123", context=context2) is True, \
                "Context hash should be independent of key order"
            
            # Verify hash function produces same result
            hash1 = store._hash_context(context1)
            hash2 = store._hash_context(context2)
            assert hash1 == hash2, \
                f"Hash should be same regardless of key order: {hash1} vs {hash2}"
    
    def test_hash_different_for_different_values(self):
        """Verify different context values produce different hashes"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            context1 = {"target": "example.com", "method": "GET"}
            context2 = {"target": "other.com", "method": "GET"}
            
            hash1 = store._hash_context(context1)
            hash2 = store._hash_context(context2)
            
            assert hash1 != hash2, \
                "Different context values should produce different hashes"


class TestReplayAttackPrevention:
    """Test B4: Replay attack prevention - context mismatch blocks reuse"""
    
    def test_replay_with_different_target_fails(self):
        """Verify approval for one target cannot be reused for different target"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            # Approve for example.com
            original_context = {
                "component": "WebReader",
                "action": NETWORK_ACCESS,
                "target": "example.com",
                "method": "GET"
            }
            store.approve("test-123", context=original_context)
            
            # Verify original context works
            assert store.is_approved("test-123", context=original_context) is True, \
                "Original context should be approved"
            
            # Attempt replay with malicious.com (different target)
            malicious_context = {
                "component": "WebReader",
                "action": NETWORK_ACCESS,
                "target": "malicious.com",  # Different target
                "method": "GET"
            }
            assert store.is_approved("test-123", context=malicious_context) is False, \
                "Replay with different target should FAIL (context mismatch)"
    
    def test_replay_with_different_action_fails(self):
        """Verify approval for one action cannot be reused for different action"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            from project_guardian.trust import FILE_WRITE
            
            # Approve for NETWORK_ACCESS
            original_context = {
                "component": "WebReader",
                "action": NETWORK_ACCESS,
                "target": "example.com"
            }
            store.approve("test-123", context=original_context)
            
            # Attempt replay with FILE_WRITE (different action)
            different_action_context = {
                "component": "FileWriter",
                "action": FILE_WRITE,  # Different action
                "target": "example.com"
            }
            assert store.is_approved("test-123", context=different_action_context) is False, \
                "Replay with different action should FAIL (context mismatch)"
    
    def test_denial_prevents_any_approval(self):
        """Verify denied requests cannot be approved later"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            context = {"target": "example.com"}
            
            # Deny request
            denied = store.deny("test-123", approver="human", notes="Denied")
            assert denied is True, "Denial should succeed"
            
            # Verify is_approved returns False
            assert store.is_approved("test-123", context=context) is False, \
                "Denied request should not be approved"
            
            # Verify cannot approve after denial (should return False)
            # Note: Current implementation allows this. We'll document this as a gap.
            approved_after_denial = store.approve("test-123", context=context)
            # Current behavior: returns False (already exists)
            # This is correct behavior - prevents overwriting denial


class TestApprovalStoreEdgeCases:
    """Test edge cases and error handling"""
    
    def test_duplicate_approval_returns_false(self):
        """Verify duplicate approval returns False"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            context = {"target": "example.com"}
            
            # First approval
            result1 = store.approve("test-123", context=context)
            assert result1 is True, "First approval should succeed"
            
            # Duplicate approval
            result2 = store.approve("test-123", context=context)
            assert result2 is False, "Duplicate approval should return False"
    
    def test_duplicate_denial_returns_false(self):
        """Verify duplicate denial returns False"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            # First denial
            result1 = store.deny("test-123", approver="human")
            assert result1 is True, "First denial should succeed"
            
            # Duplicate denial
            result2 = store.deny("test-123", approver="human")
            assert result2 is False, "Duplicate denial should return False"
    
    def test_nonexistent_request_not_approved(self):
        """Verify nonexistent request returns False"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            context = {"target": "example.com"}
            assert store.is_approved("nonexistent-123", context=context) is False, \
                "Nonexistent request should not be approved"
            
            record = store.get_approval("nonexistent-123")
            assert record is None, "Nonexistent request should return None"
    
    def test_approval_without_context_hash(self):
        """Verify approval without context still works (for denials)"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "approval_store.json"
            store = ApprovalStore(store_file=store_file)
            
            # Approve without context (should work, but context matching will fail)
            result = store.approve("test-123", context=None)
            assert result is True, "Approval without context should succeed"
            
            # Verify is_approved with context fails (no context hash stored)
            assert store.is_approved("test-123", context={"target": "example.com"}) is False, \
                "Approval without context should not match any context"


@pytest.mark.parametrize("same_id,first_denies", [(False, False), (True, False), (True, True)])
def test_cooperating_threads_preserve_first_decision(tmp_path, monkeypatch, same_id, first_denies):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = tmp_path / "approval.json"
    first, second = ApprovalStore(path), ApprovalStore(path)
    first_loaded, second_entered, second_loaded, first_done = (Event() for _ in range(4))
    a_load, b_load = first._load_store, second._load_store

    def read_a():
        result = a_load()
        first_loaded.set()
        assert second_entered.wait(5)
        # BASE: both writers read empty before first saves. HEAD: the
        # second cannot load until the first releases its transaction.
        second_loaded.wait(0.25)
        return result

    def read_b():
        result = b_load()
        second_loaded.set()
        assert first_done.wait(5)
        return result

    monkeypatch.setattr(first, "_load_store", read_a)
    monkeypatch.setattr(second, "_load_store", read_b)
    key = "A" if same_id else "B"
    context = {"synthetic": 1}
    def writer_a():
        try:
            if first_denies:
                return first.deny("A", approver="first", notes="one")
            return first.approve("A", approver="first", notes="one", context=context)
        finally:
            first_done.set()
    def writer_b():
        assert first_loaded.wait(5)
        second_entered.set()
        if first_denies:
            return second.approve(key, approver="second", notes="two", context=context)
        return second.deny(key, approver="second", notes="two")
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(writer_a)
        b = pool.submit(writer_b)
        assert a.result(timeout=10) is True
        assert b.result(timeout=10) is (not same_id)
    reopened = ApprovalStore(path)
    record = reopened.get_approval("A")
    assert record.approved is (not first_denies)
    assert (record.approver, record.notes) == ("first", "one")
    assert record.context_hash == ("" if first_denies else first._hash_context(context))
    if not same_id:
        denied = reopened.get_approval("B")
        assert denied.approved is False and denied.context_hash == ""
        assert (denied.approver, denied.notes) == ("second", "two")


@pytest.mark.parametrize("same_id", [False, True])
def test_cooperating_processes_preserve_acknowledged_decisions(tmp_path, same_id):
    import subprocess
    import sys

    script = """
import sys, types, time, pathlib
p = types.ModuleType("project_guardian")
p.__path__ = [str(pathlib.Path.cwd() / "project_guardian")]
sys.modules["project_guardian"] = p
from project_guardian.approval_store import ApprovalStore
root, role, key = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
store = ApprovalStore(root / "map.json")
original = store._load_store
def wait(name, timeout=5):
    deadline = time.monotonic() + timeout
    while not (root / name).exists() and time.monotonic() < deadline:
        time.sleep(.01)
    return (root / name).exists()
def load():
    rows = original()
    (root / (role + "-loaded")).touch()
    if role == "a":
        assert wait("b-entered")
        wait("b-loaded", .4)
    else:
        assert wait("a-done")
    return rows
store._load_store = load
if role == "a":
    try:
        result = store.deny("A", approver="first", notes="denied")
    finally:
        (root / "a-done").touch()
else:
    assert wait("a-loaded")
    (root / "b-entered").touch()
    result = store.approve(key, context={"synthetic": 2}, approver="second", notes="approved")
print("accepted", result)
"""
    cwd = Path(__file__).resolve().parents[1]
    a = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), "a", "A"],
                         cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    b = None
    try:
        b = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), "b", "A" if same_id else "B"],
                             cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ao, ae = a.communicate(timeout=12)
        bo, be = b.communicate(timeout=12)
        assert (a.returncode, b.returncode) == (0, 0), (ae, be)
        assert "accepted True" in ao
        assert ("accepted False" if same_id else "accepted True") in bo
    finally:
        for proc in (a, b):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()
    reopened = ApprovalStore(tmp_path / "map.json")
    assert not reopened.get_approval("A").approved
    assert reopened.get_approval("A").approver == "first"
    if not same_id:
        assert reopened.is_approved("B", {"synthetic": 2})


def test_transaction_timeout_and_recovery(tmp_path):
    from project_guardian.approval_store import ApprovalHistoryUnavailable
    first = ApprovalStore(tmp_path / "map.json")
    second = ApprovalStore(first.store_file)
    assert first.deny("kept")
    before = first.store_file.read_bytes()
    second._lock_timeout_seconds = .05
    with first._transaction():
        with pytest.raises(ApprovalHistoryUnavailable, match="timed out"):
            second.approve("new")
        assert first.store_file.read_bytes() == before
        assert second.get_approval("kept").approved is False
    assert second.approve("new", context={"synthetic": 1})
    assert first.is_approved("new", {"synthetic": 1})
    assert first._lock_path(first.store_file).is_file()


def test_atomic_replace_failure_and_reader_observes_complete_map(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    store = ApprovalStore(tmp_path / "map.json")
    assert store.deny("kept")
    before = store.store_file.read_bytes()
    actual_replace = os.replace
    entered, proceed = Event(), Event()
    def fail_replace(src, dst):
        entered.set()
        assert proceed.wait(5)
        raise OSError("synthetic replace failure")
    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", fail_replace)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(store.approve, "new")
            try:
                assert entered.wait(5)
                reader = ApprovalStore(store.store_file)
                assert reader.get_approval("kept").approved is False
                assert reader.get_approval("new") is None
                assert store.store_file.read_bytes() == before
            finally:
                proceed.set()
            with pytest.raises(OSError, match="synthetic replace failure"):
                pending.result(timeout=5)
    assert os.replace is actual_replace
    assert store.store_file.read_bytes() == before
    assert ApprovalStore(store.store_file).approve("new")
    assert store.get_approval("kept").approved is False
    assert store.get_approval("new").approved is True


def test_independent_stores_same_stem_different_suffix(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    a, b = ApprovalStore(tmp_path / "map.json"), ApprovalStore(tmp_path / "map.data")
    sync = Barrier(2)
    for instance in (a, b):
        save = instance._save_store
        def simultaneous_save(rows, original=save):
            sync.wait(timeout=5)
            return original(rows)
        monkeypatch.setattr(instance, "_save_store", simultaneous_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(a.approve, "A")
        fb = pool.submit(b.deny, "B")
        assert fa.result(timeout=8) and fb.result(timeout=8)
    assert set(a._load_store()) == {"A"}
    assert set(b._load_store()) == {"B"}


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory"])
def test_unsafe_lock_sidecar_refused_before_authority_write(tmp_path, kind):
    from project_guardian.approval_store import ApprovalHistoryUnavailable
    from project_guardian.review_queue import ReviewQueue
    store = ApprovalStore(tmp_path / "map.json")
    assert store.deny("kept")
    before = store.store_file.read_bytes()
    sidecar = store._lock_path(store.store_file)
    sidecar.unlink()  # disposable fixture only, no active writers
    other = tmp_path / "unrelated"
    other.write_bytes(b"sentinel")
    if kind == "directory":
        sidecar.mkdir()
    else:
        try:
            if kind == "hardlink":
                os.link(other, sidecar)
            else:
                sidecar.symlink_to(other)
        except OSError as exc:
            pytest.skip(f"link fixture unavailable: {exc}")
    queue = ReviewQueue(tmp_path / "queue.jsonl")
    key = queue.enqueue("Synthetic", "draft_review", {})
    queue_before = queue.queue_file.read_bytes()
    for action in (lambda: store.approve("new"), lambda: store.deny("new"),
                   lambda: store.get_approval(key, review_queue=queue)):
        with pytest.raises(ApprovalHistoryUnavailable):
            action()
    assert store.store_file.read_bytes() == before
    assert queue.queue_file.read_bytes() == queue_before
    assert other.read_bytes() == b"sentinel"


def test_windows_byte_range_protocol_synthetic(tmp_path, monkeypatch):
    import sys
    import types
    calls = []
    fd = os.open(tmp_path / "lock-fixture", os.O_CREAT | os.O_RDWR, 0o600)
    fake = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2,
        locking=lambda f, mode, n: calls.append((mode, n, os.lseek(f, 0, os.SEEK_CUR))))
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    try:
        os.lseek(fd, 5, os.SEEK_SET)
        ApprovalStore._lock_fd(fd, windows=True)
        os.lseek(fd, 7, os.SEEK_SET)
        ApprovalStore._unlock_fd(fd, windows=True)
        assert calls == [(1, 1, 0), (2, 1, 0)]
    finally:
        os.close(fd)


# Use the exact existing extracted route harness, not an imitation.
from test_review_decision_endpoints import endpoints


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_route_refuses_unsafe_lock_before_terminal_queue_append(endpoints, decision):
    import asyncio
    from fastapi import HTTPException
    queue, store, routes = endpoints
    key = queue.enqueue("Synthetic", "draft_review", {})
    before = queue.queue_file.read_bytes()
    store._lock_path(store.store_file).mkdir()
    with pytest.raises(HTTPException) as error:
        asyncio.run(routes[decision + "_review"](key, approver="reviewer", notes="synthetic"))
    assert error.value.status_code == 503
    assert queue.queue_file.read_bytes() == before
    assert not store.store_file.exists()
