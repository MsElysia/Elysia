"""
ReviewQueue Smoke Tests
=======================
Behavioral tests for ReviewQueue durability, correctness, and append-only semantics.
"""

import pytest
import json
import tempfile
import os
from pathlib import Path
from unittest.mock import patch

from project_guardian.review_queue import ReviewQueue, ReviewRequest
from project_guardian.trust import NETWORK_ACCESS


class TestAppendOnlyIntegrity:
    """Test A1: Append-only integrity - JSONL grows, earlier lines unchanged"""
    
    def test_enqueue_preserves_existing_lines(self):
        """Verify enqueueing preserves existing JSONL lines"""
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = Path(tmpdir) / "review_queue.jsonl"
            queue = ReviewQueue(queue_file=queue_file)
            
            # Enqueue first request
            request_id_1 = queue.enqueue(
                component="WebReader",
                action=NETWORK_ACCESS,
                context={"target": "example.com", "method": "GET"}
            )
            
            # Read file content after first enqueue
            with open(queue_file, 'r', encoding='utf-8') as f:
                content_after_first = f.read()
            
            # Enqueue second request
            request_id_2 = queue.enqueue(
                component="FileWriter",
                action="file_write",
                context={"target": "test.txt", "mode": "w"}
            )
            
            # Read file content after second enqueue
            with open(queue_file, 'r', encoding='utf-8') as f:
                content_after_second = f.read()
            
            # Verify first line is still present
            assert content_after_first in content_after_second, \
                "First enqueued request should still be in file"
            
            # Verify file grew (second line added)
            lines_after_first = content_after_first.strip().split('\n')
            lines_after_second = content_after_second.strip().split('\n')
            assert len(lines_after_second) == len(lines_after_first) + 1, \
                f"File should have grown by 1 line, got {len(lines_after_second)} vs {len(lines_after_first)}"
            
            # Verify first line content unchanged
            first_line_after_first = lines_after_first[0] if lines_after_first else ""
            first_line_after_second = lines_after_second[0] if lines_after_second else ""
            assert first_line_after_first == first_line_after_second, \
                "First line should be unchanged after second enqueue"
    
    def test_multiple_enqueues_grow_file(self):
        """Verify multiple enqueues grow JSONL file correctly"""
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = Path(tmpdir) / "review_queue.jsonl"
            queue = ReviewQueue(queue_file=queue_file)
            
            # Enqueue 3 requests
            request_ids = []
            for i in range(3):
                request_id = queue.enqueue(
                    component=f"Component{i}",
                    action=NETWORK_ACCESS,
                    context={"target": f"example{i}.com", "method": "GET"}
                )
                request_ids.append(request_id)
            
            # Verify file has 3 lines
            with open(queue_file, 'r', encoding='utf-8') as f:
                lines = [line.strip() for line in f if line.strip()]
            
            assert len(lines) == 3, f"File should have 3 lines, got {len(lines)}"
            
            # Verify all request IDs are in file
            file_content = '\n'.join(lines)
            for req_id in request_ids:
                assert req_id in file_content, f"Request ID {req_id} should be in file"
            
            # Verify all lines are valid JSON
            for line in lines:
                try:
                    data = json.loads(line)
                    assert 'request_id' in data, "Each line should have request_id"
                except json.JSONDecodeError as e:
                    pytest.fail(f"Invalid JSON in line: {line}. Error: {e}")


class TestLatestStateCorrectness:
    """Test A2: Latest-state correctness - get_request() returns latest status"""
    
    def test_get_request_returns_latest_status(self):
        """Verify get_request() returns latest status after updates (monotonic transitions)"""
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = Path(tmpdir) / "review_queue.jsonl"
            queue = ReviewQueue(queue_file=queue_file)
            
            # Enqueue request
            request_id = queue.enqueue(
                component="WebReader",
                action=NETWORK_ACCESS,
                context={"target": "example.com"}
            )
            
            # Verify initial status is pending
            req = queue.get_request(request_id)
            assert req is not None, "Request should be found"
            assert req.status == "pending", "Initial status should be pending"
            
            # Update to approved
            result = queue.update_status(request_id, "approved", approver="human", notes="Approved")
            assert result is True, "Approval should succeed"
            
            # Verify latest status is approved
            req = queue.get_request(request_id)
            assert req.status == "approved", "Latest status should be approved"
            
            # Try to update to denied (should fail - monotonic policy prevents reversal)
            result = queue.update_status(request_id, "denied", approver="human", notes="Actually denied")
            assert result is False, "Reversal should be rejected (monotonic policy)"
            
            # Verify latest status is still approved (reversal was rejected)
            req = queue.get_request(request_id)
            assert req.status == "approved", "Status should remain approved (reversal rejected)"
    
    def test_status_transitions_monotonic(self):
        """
        Test that status transitions are monotonic (pending → approved/denied only).
        
        Policy: Once approved or denied, status cannot be changed (monotonic enforcement).
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = Path(tmpdir) / "review_queue.jsonl"
            queue = ReviewQueue(queue_file=queue_file)
            
            # Enqueue request
            request_id = queue.enqueue(
                component="WebReader",
                action=NETWORK_ACCESS,
                context={"target": "example.com"}
            )
            
            # Approve
            result = queue.update_status(request_id, "approved", approver="human")
            assert result is True, "Approval should succeed"
            
            # Verify status is approved
            req = queue.get_request(request_id)
            assert req.status == "approved", "Status should be approved"
            
            # Try to deny (should fail - already approved, monotonic policy)
            result = queue.update_status(request_id, "denied", approver="human")
            assert result is False, "Reversal should be rejected (monotonic policy)"
            
            # Verify status is still approved (not changed)
            req = queue.get_request(request_id)
            assert req.status == "approved", "Status should remain approved (reversal rejected)"
            
            # Test: pending → denied → approved (should also fail)
            request_id_2 = queue.enqueue(
                component="FileWriter",
                action="file_write",
                context={"target": "test.txt"}
            )
            
            # Deny
            result = queue.update_status(request_id_2, "denied", approver="human")
            assert result is True, "Denial should succeed"
            
            # Try to approve (should fail - already denied, monotonic policy)
            result = queue.update_status(request_id_2, "approved", approver="human")
            assert result is False, "Reversal should be rejected (monotonic policy)"
            
            # Verify status is still denied
            req = queue.get_request(request_id_2)
            assert req.status == "denied", "Status should remain denied (reversal rejected)"


class TestRestartTolerance:
    """Test A3: Restart tolerance - re-instantiation preserves state"""
    
    def test_restart_preserves_pending_requests(self):
        """Verify re-instantiation preserves pending requests"""
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = Path(tmpdir) / "review_queue.jsonl"
            
            # First instance: enqueue requests
            queue1 = ReviewQueue(queue_file=queue_file)
            request_id_1 = queue1.enqueue(
                component="WebReader",
                action=NETWORK_ACCESS,
                context={"target": "example.com"}
            )
            request_id_2 = queue1.enqueue(
                component="FileWriter",
                action="file_write",
                context={"target": "test.txt"}
            )
            
            # Approve one (should not appear in pending)
            queue1.update_status(request_id_1, "approved", approver="human")
            
            # Second instance (simulates restart)
            queue2 = ReviewQueue(queue_file=queue_file)
            
            # Verify pending list is correct
            pending = queue2.list_pending()
            pending_ids = [req.request_id for req in pending]
            
            assert request_id_2 in pending_ids, "Pending request should be in list"
            assert request_id_1 not in pending_ids, "Approved request should NOT be in pending list"
            assert len(pending) == 1, f"Should have 1 pending request, got {len(pending)}"
    
    def test_restart_preserves_all_requests(self):
        """Verify re-instantiation preserves all requests (not just pending)"""
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = Path(tmpdir) / "review_queue.jsonl"
            
            # First instance: enqueue and update
            queue1 = ReviewQueue(queue_file=queue_file)
            request_id = queue1.enqueue(
                component="WebReader",
                action=NETWORK_ACCESS,
                context={"target": "example.com"}
            )
            queue1.update_status(request_id, "approved", approver="human", notes="Test")
            
            # Second instance (simulates restart)
            queue2 = ReviewQueue(queue_file=queue_file)
            
            # Verify get_request still works
            req = queue2.get_request(request_id)
            assert req is not None, "Request should be retrievable after restart"
            assert req.status == "approved", "Status should be preserved"
            assert req.request_id == request_id, "Request ID should match"


class TestCorruptionHandling:
    """Test A4: Corruption handling - invalid JSON lines are skipped"""
    
    def test_invalid_json_line_is_skipped(self):
        """Verify invalid JSON lines are skipped without crashing"""
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = Path(tmpdir) / "review_queue.jsonl"
            
            # Write valid request
            queue = ReviewQueue(queue_file=queue_file)
            request_id = queue.enqueue(
                component="WebReader",
                action=NETWORK_ACCESS,
                context={"target": "example.com"}
            )
            
            # Append invalid JSON line manually
            with open(queue_file, 'a', encoding='utf-8') as f:
                f.write("invalid json line { not valid\n")
            
            # Append another valid request
            request_id_2 = queue.enqueue(
                component="FileWriter",
                action="file_write",
                context={"target": "test.txt"}
            )
            
            # Verify list_pending skips invalid line
            pending = queue.list_pending()
            pending_ids = [req.request_id for req in pending]
            
            assert request_id in pending_ids, "Valid request before corruption should be in list"
            assert request_id_2 in pending_ids, "Valid request after corruption should be in list"
            assert len(pending) == 2, f"Should have 2 pending requests, got {len(pending)}"
            
            # Verify get_request handles corruption
            req = queue.get_request(request_id)
            assert req is not None, "get_request should work despite corruption"
            assert req.request_id == request_id, "Should retrieve correct request"
    
    def test_empty_lines_are_skipped(self):
        """Verify empty lines in JSONL are skipped"""
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = Path(tmpdir) / "review_queue.jsonl"
            
            queue = ReviewQueue(queue_file=queue_file)
            request_id = queue.enqueue(
                component="WebReader",
                action=NETWORK_ACCESS,
                context={"target": "example.com"}
            )
            
            # Append empty lines manually
            with open(queue_file, 'a', encoding='utf-8') as f:
                f.write("\n\n")
            
            # Verify list_pending works
            pending = queue.list_pending()
            assert len(pending) == 1, "Should have 1 pending request despite empty lines"
            assert pending[0].request_id == request_id, "Should retrieve correct request"


class TestConcurrentAppendSafety:
    """Test that append operations are safe (atomic at OS level)"""
    
    def test_concurrent_appends_dont_corrupt(self):
        """Verify multiple appends don't corrupt file (simulate concurrent writes)"""
        with tempfile.TemporaryDirectory() as tmpdir:
            queue_file = Path(tmpdir) / "review_queue.jsonl"
            queue = ReviewQueue(queue_file=queue_file)
            
            # Enqueue multiple requests rapidly
            request_ids = []
            for i in range(10):
                request_id = queue.enqueue(
                    component=f"Component{i}",
                    action=NETWORK_ACCESS,
                    context={"target": f"example{i}.com"}
                )
                request_ids.append(request_id)
            
            # Verify all requests are readable
            with open(queue_file, 'r', encoding='utf-8') as f:
                lines = [line.strip() for line in f if line.strip()]
            
            assert len(lines) == 10, f"Should have 10 lines, got {len(lines)}"
            
            # Verify all lines are valid JSON
            for line in lines:
                try:
                    data = json.loads(line)
                    assert 'request_id' in data, "Each line should have request_id"
                except json.JSONDecodeError as e:
                    pytest.fail(f"Invalid JSON in line: {line}. Error: {e}")
            
            # Verify all request IDs are retrievable
            for req_id in request_ids:
                req = queue.get_request(req_id)
                assert req is not None, f"Request {req_id} should be retrievable"
                assert req.request_id == req_id, f"Request ID should match"


@pytest.mark.parametrize("status", ["approved", "denied"])
def test_decision_provenance_and_latest_state_survive_restart(tmp_path, status):
    path = tmp_path / "queue.jsonl"
    queue = ReviewQueue(path)
    context = {"target": "example.com", "method": "GET", "nested": {"a": None}}
    request_id = queue.enqueue("WebReader", NETWORK_ACCESS, context)
    pending_bytes = path.read_bytes()
    pending = queue.get_request(request_id)
    assert pending.to_dict() == json.loads(pending_bytes)
    assert queue.update_status(request_id, status, approver="reviewer", notes="reviewed")
    final_bytes = path.read_bytes()
    assert final_bytes.startswith(pending_bytes)
    reopened = ReviewQueue(path)
    final = reopened.get_request(request_id)
    assert final.status == status
    assert final.request_id == request_id
    assert final.component == pending.component and final.action == pending.action
    assert final.context == context and final.created_at == pending.created_at
    assert final.approver == "reviewer" and final.notes == "reviewed"
    assert final.updated_at
    assert final.to_dict() == json.loads(final_bytes.splitlines()[-1])
    assert reopened.list_pending() == []
    for next_status in ("pending", "approved", "denied"):
        assert reopened.update_status(request_id, next_status) is False
    assert path.read_bytes() == final_bytes


@pytest.mark.parametrize("change", ["status", "context", "identity", "missing_provenance",
                                    "extra_field", "terminal_without_origin", "reversal"])
def test_invalid_events_do_not_resurrect_or_infer_decisions(tmp_path, change):
    path = tmp_path / "queue.jsonl"
    queue = ReviewQueue(path)
    request_id = queue.enqueue("WebReader", NETWORK_ACCESS, {"target": "example.com"})
    other = queue.enqueue("WebReader", NETWORK_ACCESS, {"target": "other.example.com"})
    if change == "reversal":
        assert queue.update_status(request_id, "denied", approver="reviewer")
    event = queue.get_request(request_id).to_dict()
    event.update(status="approved", approver="reviewer", notes="", updated_at="2026-01-01T00:00:00")
    if change == "status":
        event["status"] = "unknown"
    elif change == "context":
        event["context"] = {"target": "other.example.com"}
    elif change == "identity":
        event["component"] = "DifferentComponent"
    elif change == "missing_provenance":
        del event["approver"]
    elif change == "extra_field":
        event["unexpected"] = True
    elif change == "terminal_without_origin":
        request_id = event["request_id"] = "orphan-decision"
    with path.open("ab") as f:
        f.write((json.dumps(event) + "\n").encode())
    before = path.read_bytes()
    reopened = ReviewQueue(path)
    assert reopened.get_request(request_id) is None
    assert request_id not in {r.request_id for r in reopened.list_pending()}
    assert reopened.get_request(other).status == "pending"
    assert reopened.update_status(request_id, "approved") is False
    assert path.read_bytes() == before


@pytest.mark.parametrize("status,approver,notes", [
    ("pending", "reviewer", ""), ("unknown", "reviewer", ""),
    ("approved", "", ""), ("denied", None, ""), ("approved", "reviewer", None),
])
def test_bad_update_is_rejected_before_write(tmp_path, status, approver, notes):
    path = tmp_path / "queue.jsonl"
    queue = ReviewQueue(path)
    request_id = queue.enqueue("WebReader", NETWORK_ACCESS, {"target": "example.com"})
    before = path.read_bytes()
    assert queue.update_status(request_id, status, approver, notes) is False
    assert path.read_bytes() == before
    assert queue.get_request(request_id).status == "pending"


def test_failed_append_before_write_leaves_retryable_pending_request(tmp_path):
    path = tmp_path / "queue.jsonl"
    queue = ReviewQueue(path)
    request_id = queue.enqueue("WebReader", NETWORK_ACCESS, {"target": "example.com"})
    before = path.read_bytes()
    real_open = open

    def fail_append(filename, mode, *args, **kwargs):
        if mode == "a+b":
            raise OSError("write failed")
        return real_open(filename, mode, *args, **kwargs)

    with patch("project_guardian.review_queue.open", side_effect=fail_append, create=True):
        with pytest.raises(OSError, match="write failed"):
            queue.update_status(request_id, "approved", approver="reviewer")
    assert path.read_bytes() == before
    reopened = ReviewQueue(path)
    assert reopened.get_request(request_id).status == "pending"
    assert reopened.update_status(request_id, "denied", approver="reviewer")
    assert reopened.get_request(request_id).status == "denied"


@pytest.mark.parametrize("tail", [b'{"request_id":', b'{"status":"approved"}'])
def test_interrupted_tail_fences_reads_and_appends_without_rewriting(tmp_path, tail):
    path = tmp_path / "queue.jsonl"
    queue = ReviewQueue(path)
    request_id = queue.enqueue("WebReader", NETWORK_ACCESS, {"target": "example.com"})
    with path.open("ab") as f:
        f.write(tail)
    before = path.read_bytes()
    reopened = ReviewQueue(path)
    assert reopened.get_request(request_id) is None
    assert reopened.list_pending() == []
    assert reopened.update_status(request_id, "approved") is False
    with pytest.raises(OSError, match="incomplete final record"):
        reopened.enqueue("WebReader", NETWORK_ACCESS, {})
    assert path.read_bytes() == before


def test_queue_status_alone_does_not_authorize_webreader_replay(tmp_path):
    from unittest.mock import Mock
    from project_guardian.external import WebReader, TrustDeniedError, TrustReviewRequiredError
    from project_guardian.approval_store import ApprovalStore
    from project_guardian.trust import TrustDecision

    path = tmp_path / "queue.jsonl"
    approval_path = tmp_path / "approval.json"
    queue = ReviewQueue(path)
    store = ApprovalStore(approval_path)
    trust = Mock()
    trust.validate_trust_for_action.return_value = TrustDecision(
        allowed=False, decision="review", reason_code="REVIEW", message="review", risk_score=0.5)
    reader = WebReader(Mock(), trust, queue, store)
    with patch.object(reader.session, "get") as transport:
        with pytest.raises(TrustReviewRequiredError) as review:
            reader.fetch("https://example.com", caller_identity="test", task_id="task")
        transport.assert_not_called()
    request_id = review.value.request_id
    assert queue.update_status(request_id, "approved", approver="reviewer", notes="reviewed")
    reopened = ReviewQueue(path)
    final = reopened.get_request(request_id)
    assert final.status == "approved" and final.approver == "reviewer"
    reader = WebReader(Mock(), trust, reopened, ApprovalStore(approval_path))
    trust.validate_trust_for_action.reset_mock()
    with patch.object(reader.session, "get") as transport:
        with pytest.raises(TrustDeniedError):
            reader.fetch("https://example.com", caller_identity="test", task_id="task", request_id=request_id)
        transport.assert_not_called()
        trust.validate_trust_for_action.assert_not_called()
        assert reader.approval_store.approve(request_id, context=final.context, approver="reviewer")
        transport.return_value = Mock(status_code=200, text="<p>synthetic review response</p>")
        assert reader.fetch("https://example.com", caller_identity="test", task_id="task",
                            request_id=request_id) == "synthetic review response"
        transport.assert_called_once_with("https://example.com", timeout=10)


def test_partial_write_preserves_prefix_and_never_reports_approval(tmp_path):
    path = tmp_path / "queue.jsonl"
    queue = ReviewQueue(path)
    request_id = queue.enqueue("WebReader", NETWORK_ACCESS, {"target": "example.com"})
    original = path.read_bytes()
    real_open = open

    class PartialAppend:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def write(self, payload):
            return self.stream.write(payload[:len(payload) // 2])

    def short_write(filename, mode, *args, **kwargs):
        stream = real_open(filename, mode, *args, **kwargs)
        return PartialAppend(stream) if mode == "a+b" else stream

    with patch("project_guardian.review_queue.open", side_effect=short_write, create=True):
        with pytest.raises(OSError, match="Incomplete review queue append"):
            queue.update_status(request_id, "approved", approver="reviewer")
    torn = path.read_bytes()
    assert torn.startswith(original) and len(torn) > len(original)
    reopened = ReviewQueue(path)
    assert reopened.get_request(request_id) is None
    assert reopened.list_pending() == []
    assert reopened.update_status(request_id, "denied") is False
    assert path.read_bytes() == torn


@pytest.mark.parametrize("first_status,second_status,same_id", [
    ("denied", "approved", True), ("approved", "denied", True),
    ("approved", "approved", True), ("denied", "denied", True),
    ("denied", "approved", False),
])
def test_concurrent_terminal_transaction(tmp_path, monkeypatch, first_status, second_status, same_id):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    path = tmp_path / "queue.jsonl"
    a, b = ReviewQueue(path), ReviewQueue(path)
    key = a.enqueue("component", "action", {"synthetic": 1})
    other = key if same_id else a.enqueue("component", "action", {"synthetic": 2})
    prefix = path.read_bytes()
    a_read, b_enter, b_read, a_done = (Event() for _ in range(4))
    original_a, original_b = a.get_request, b.get_request

    def read_a(key):
        result = original_a(key)
        a_read.set()
        assert b_enter.wait(5)
        b_read.wait(.3)
        return result

    def read_b(key):
        result = original_b(key)
        b_read.set()
        assert a_done.wait(5)
        return result

    monkeypatch.setattr(a, "get_request", read_a)
    monkeypatch.setattr(b, "get_request", read_b)
    def writer_a():
        try:
            return a.update_status(key, first_status, "first", "one")
        finally:
            a_done.set()
    def writer_b():
        assert a_read.wait(5)
        b_enter.set()
        return b.update_status(other, second_status, "second", "two")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(writer_a), pool.submit(writer_b)
        assert first.result(10) is True
        assert second.result(10) is (not same_id)
    restored = ReviewQueue(path)
    row = restored.get_request(key)
    assert (row.status, row.approver, row.notes, row.context) == (first_status, "first", "one", {"synthetic": 1})
    assert row.updated_at
    assert len(restored.list_requests()) == (1 if same_id else 2)
    assert path.read_bytes().startswith(prefix)
    assert len(path.read_bytes().splitlines()) == (2 if same_id else 4)
    if not same_id:
        assert restored.get_request(other).status == second_status


@pytest.mark.parametrize("first_status,second_status", [("denied", "approved"), ("approved", "denied"), ("denied", "denied")])
def test_process_terminal_transaction(tmp_path, first_status, second_status):
    import subprocess
    import sys
    path = tmp_path / "queue.jsonl"
    owner = ReviewQueue(path)
    key = owner.enqueue("component", "action", {"synthetic": 1})
    prefix = path.read_bytes()
    script = """
import sys, types, time, pathlib
p = types.ModuleType("project_guardian")
p.__path__ = [str(pathlib.Path.cwd() / "project_guardian")]
sys.modules["project_guardian"] = p
from project_guardian.review_queue import ReviewQueue
root, role, key, status = pathlib.Path(sys.argv[1]), *sys.argv[2:]
q = ReviewQueue(root / "queue.jsonl")
original = q.get_request
def wait(name, timeout=5):
    deadline = time.monotonic() + timeout
    while not (root / name).exists() and time.monotonic() < deadline:
        time.sleep(.01)
    return (root / name).exists()
def read(key):
    result = original(key)
    (root / (role + "-read")).touch()
    if role == "a":
        assert wait("b-enter")
        wait("b-read", .4)
    else:
        assert wait("a-done")
    return result
q.get_request = read
if role == "a":
    try:
        result = q.update_status(key, status, role, role)
    finally:
        (root / "a-done").touch()
else:
    assert wait("a-read")
    (root / "b-enter").touch()
    result = q.update_status(key, status, role, role)
print("accepted", result)
"""
    cwd = Path(__file__).resolve().parents[1]
    procs = []
    try:
        for role, status in (("a", first_status), ("b", second_status)):
            procs.append(subprocess.Popen([sys.executable, "-c", script, str(tmp_path), role, key, status],
                                          cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        outputs = [p.communicate(timeout=12) for p in procs]
        assert all(p.returncode == 0 for p in procs), outputs
        assert "accepted True" in outputs[0][0]
        assert "accepted False" in outputs[1][0]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.communicate()
    row = ReviewQueue(path).list_requests()[0]
    assert (row.status, row.approver, row.notes) == (first_status, "a", "a")
    assert path.read_bytes().startswith(prefix) and len(path.read_bytes().splitlines()) == 2


def test_many_concurrent_enqueue_and_decide(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    path = tmp_path / "queue.jsonl"
    def work(i):
        q = ReviewQueue(path)
        key = q.enqueue("component", "action", {"index": i, "payload": "x" * 8192})
        status = "approved" if i % 2 else "denied"
        assert q.update_status(key, status, str(i), "synthetic")
        return key, status, i
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(work, range(48)))
    reopened = ReviewQueue(path)
    actual = {r.request_id: r for r in reopened.list_requests()}
    assert len(actual) == len(results) == 48
    assert len(path.read_bytes().splitlines()) == 96
    for key, status, i in results:
        assert (actual[key].status, actual[key].approver, actual[key].context["index"]) == (status, str(i), i)


def test_lock_timeout_independent_queue_and_recovery(tmp_path):
    from project_guardian.review_queue import ReviewQueueStorageUnavailable
    path = tmp_path / "queue.jsonl"
    a, b = ReviewQueue(path), ReviewQueue(path)
    key = a.enqueue("component", "action", {})
    before = path.read_bytes()
    b._lock_timeout_seconds = .05
    with a._transaction():
        with pytest.raises(ReviewQueueStorageUnavailable, match="timed out"):
            b.update_status(key, "approved")
        with pytest.raises(ReviewQueueStorageUnavailable, match="timed out"):
            b.enqueue("component", "action", {})
        other = ReviewQueue(tmp_path / "other.jsonl")
        assert other.enqueue("component", "action", {})
        assert path.read_bytes() == before
    lock = a._lock_path(path)
    identity = lock.stat().st_ino
    assert b.update_status(key, "denied")
    assert lock.stat().st_ino == identity


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory"])
def test_unsafe_review_lock_refused(tmp_path, kind):
    from project_guardian.review_queue import ReviewQueueStorageUnavailable
    path = tmp_path / "queue.jsonl"
    q = ReviewQueue(path)
    key = q.enqueue("component", "action", {})
    before = path.read_bytes()
    lock = q._lock_path(path)
    lock.unlink()  # isolated fixture, no live writers
    target = tmp_path / "target"
    target.write_bytes(b"untouched")
    try:
        if kind == "symlink":
            lock.symlink_to(target)
        elif kind == "hardlink":
            os.link(target, lock)
        else:
            lock.mkdir()
    except OSError:
        pytest.skip("fixture links unavailable")
    for action in (lambda: q.update_status(key, "approved"), lambda: q.enqueue("component", "action", {})):
        with pytest.raises(ReviewQueueStorageUnavailable):
            action()
    assert path.read_bytes() == before and target.read_bytes() == b"untouched"


def test_killed_queue_lock_holder_releases_os_lock(tmp_path):
    import sys
    import subprocess
    import time
    path = tmp_path / "queue.jsonl"
    q = ReviewQueue(path)
    key = q.enqueue("component", "action", {})
    lock = q._lock_path(path)
    original = lock.stat().st_ino
    script = """
import sys, types, pathlib, time
p = types.ModuleType("project_guardian")
p.__path__ = [str(pathlib.Path.cwd() / "project_guardian")]
sys.modules["project_guardian"] = p
from project_guardian.review_queue import ReviewQueue
q = ReviewQueue(pathlib.Path(sys.argv[1]))
with q._transaction():
    pathlib.Path(sys.argv[2]).touch()
    time.sleep(60)
"""
    marker = tmp_path / "held"
    p = subprocess.Popen([sys.executable, "-c", script, str(path), str(marker)],
                         cwd=Path(__file__).resolve().parents[1])
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert marker.exists() and p.poll() is None
    finally:
        p.kill()
        p.wait(timeout=5)
    assert q.update_status(key, "approved") is True
    assert lock.stat().st_ino == original


def test_lock_fault_releases_handle_and_audit_is_outside_transaction(tmp_path, monkeypatch):
    from project_guardian.review_queue import ReviewQueueStorageUnavailable
    path = tmp_path / "queue.jsonl"
    q, other = ReviewQueue(path), ReviewQueue(path)
    key = q.enqueue("component", "action", {})
    before = path.read_bytes()
    with monkeypatch.context() as m:
        def fault(*args, **kwargs):
            raise OSError("fixture lock fault")
        m.setattr(q, "_check_lock_identity", fault)
        with pytest.raises(ReviewQueueStorageUnavailable):
            q.update_status(key, "approved")
    assert path.read_bytes() == before
    assert other.update_status(key, "denied")
    class Audit:
        def remember(self, *args, **kwargs):
            other._lock_timeout_seconds = .05
            with other._transaction():
                assert "rejected - monotonic policy" in args[0]
    q.memory = Audit()
    assert q.update_status(key, "approved") is False


def test_windows_queue_lock_protocol_synthetic(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    calls = []
    fd = os.open(tmp_path / "synthetic", os.O_CREAT | os.O_RDWR)
    try:
        def locking(fd, command, size):
            calls.append((os.lseek(fd, 0, os.SEEK_CUR), command, size))
        monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(locking=locking, LK_NBLCK=1, LK_UNLCK=2))
        os.lseek(fd, 20, os.SEEK_SET)
        ReviewQueue._lock_fd(fd, windows=True)
        os.lseek(fd, 20, os.SEEK_SET)
        ReviewQueue._unlock_fd(fd, windows=True)
        assert calls == [(0, 1, 1), (0, 2, 1)]
    finally:
        os.close(fd)


def test_flush_fault_never_acknowledges_and_releases_queue_lock(tmp_path, monkeypatch):
    path = tmp_path / "queue.jsonl"
    q = ReviewQueue(path)
    key = q.enqueue("component", "action", {})
    before = path.read_bytes()
    normal_open = open
    class FlushFault:
        def __init__(self, stream):
            self.stream = stream
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.stream.close()
        def __getattr__(self, name):
            return getattr(self.stream, name)
        def flush(self):
            raise OSError("synthetic flush failure")
    def faulty_open(filename, mode, *args, **kwargs):
        stream = normal_open(filename, mode, *args, **kwargs)
        return FlushFault(stream) if mode == "a+b" else stream
    with monkeypatch.context() as m:
        m.setattr("project_guardian.review_queue.open", faulty_open, raising=False)
        with pytest.raises(OSError, match="synthetic flush failure"):
            q.update_status(key, "approved")
    assert path.read_bytes().startswith(before)
    reopened = ReviewQueue(path)
    # close may have flushed the terminal row despite the reported error.
    assert reopened.get_request(key).status == "approved"
    assert reopened.update_status(key, "denied") is False
    assert reopened.enqueue("component", "action", {})


def test_synthetic_reparse_lock_refused_before_append(tmp_path, monkeypatch):
    import stat
    from types import SimpleNamespace
    from project_guardian.review_queue import ReviewQueueStorageUnavailable
    path = tmp_path / "queue.jsonl"
    q = ReviewQueue(path)
    key = q.enqueue("component", "action", {})
    before = path.read_bytes()
    lock = q._lock_path(path)
    original = Path.lstat
    def flagged(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if self == lock:
            return SimpleNamespace(st_mode=result.st_mode, st_nlink=result.st_nlink,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return result
    monkeypatch.setattr(Path, "lstat", flagged)
    with pytest.raises(ReviewQueueStorageUnavailable):
        q.update_status(key, "approved")
    assert path.read_bytes() == before
