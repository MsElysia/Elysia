"""Bounded real trust-writer progress and persistence, disposable source only.

Each case runs in an isolated child with a deadline so a regression cannot
leave a deadlocked lock or writer thread in the pytest process.
"""
from pathlib import Path
import os
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
CASES = (
    "audit-boundary", "audit-retention", "audit-healthy",
    "escalate", "approve", "reject", "dismiss", "expire-pending",
    "expire-load", "clear-resolved", "review-healthy", "policy-add",
    "policy-update", "policy-remove", "policy-healthy", "exception-release",
    "concurrent", "dashboard-contention", "dashboard-writer", "audit-exception-release", "escalation-exception-release",
)


@pytest.mark.parametrize("case", CASES)
def test_trust_writer_progress(tmp_path, case):
    env = os.environ.copy()
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), TMPDIR=str(tmp_path),
               PYTHONPATH=os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")]))
    # Explicit kill/wait by subprocess.run on timeout, including deadlocked
    # worker threads. Child uses actual target modules, no package startup.
    timeout = 8 if case in ("concurrent", "dashboard-contention", "dashboard-writer") else 3
    try:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), case, str(tmp_path)],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        pytest.fail(f"{case}: exceeded {timeout}s isolated writer deadline (child killed)")
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]
    assert "TRUST WRITER CASE PASS" in result.stdout


def _exercise(case, root):
    # Refuse outbound or child-program activity; only synthetic local files.
    def audit(event, args):
        if event in ("socket.connect", "socket.bind", "socket.getaddrinfo",
                     "socket.gethostbyname", "subprocess.Popen", "os.system", "os.posix_spawn"):
            raise PermissionError("offline test refused " + event)
    sys.addaudithook(audit)
    import json
    import threading
    import types
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta
    import copy
    pkg = types.ModuleType("project_guardian")
    pkg.__path__ = [str(ROOT / "project_guardian")]
    sys.modules["project_guardian"] = pkg
    sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
    from project_guardian.trust_audit_log import TrustAuditLog, AuditEventType, AuditEntry, AuditSeverity
    from project_guardian.trust_escalation_handler import (
        TrustEscalationHandler, EscalationRequest, EscalationStatus, EscalationPriority)
    from project_guardian.trust_policy_manager import TrustPolicyManager, PolicyAction, PolicySeverity

    audit_path, review_path, policy_path = (root / n for n in ("audit.json", "reviews.json", "policy.json"))

    def new_audit(**kwargs):
        return TrustAuditLog(str(audit_path), **kwargs)

    def entry(i, age=0):
        return AuditEntry(str(i), AuditEventType.POLICY_VIOLATION, AuditSeverity.INFO,
                          datetime.now() - timedelta(days=age), "synthetic")

    def seed_audit(log, n, old=0):
        log.entries = [entry(i, 100 if i < old else 0) for i in range(n)]
        log.stats["total_entries"] = log.stats["violations"] = n

    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    def check_audit(log):
        # Public save must remain independently callable. Callers below
        # separately assert automatic persistence before this explicit save.
        log.save()
        assert read(audit_path)["entries"] == [x.to_dict() for x in log.entries[-1000:]]
        assert read(audit_path)["stats"] == log.stats
        reopened = new_audit(max_entries=log.max_entries, retention_days=log.retention_days)
        assert [x.to_dict() for x in reopened.entries] == [x.to_dict() for x in log.entries[-1000:]]
        assert reopened.stats == log.stats

    def handler(audit_log=None, **kwargs):
        return TrustEscalationHandler(audit_log, str(review_path), **kwargs)

    def seed_review(h, key, status=EscalationStatus.PENDING, expired=False, old=False):
        now = datetime.now()
        req = EscalationRequest(key, {"synthetic": key}, {}, None, "low",
                                EscalationPriority.LOW, "synthetic", now, status=status,
                                expiration_time=now + timedelta(days=-1 if expired else 1),
                                reviewed_at=now-timedelta(days=10) if old else None)
        h.escalations[key] = req
        h.stats["total_escalations"] += 1
        h.stats[status.value] += 1
        return req

    def check_reviews(h, auto_expire=False):
        saved = read(review_path)
        assert saved["escalations"] == {k: v.to_dict() for k,v in h.escalations.items()}
        assert saved["stats"] == h.stats
        reopened = handler(auto_expire=auto_expire)
        assert {k: v.to_dict() for k,v in reopened.escalations.items()} == saved["escalations"]
        assert reopened.stats == h.stats

    def manager():
        return TrustPolicyManager(str(policy_path))

    def add(m, key="synthetic"):
        return m.add_policy(key, "Synthetic", "disposable", PolicyAction.REVIEW,
                            PolicySeverity.LOW, conditions={"test": True}, priority=10)

    def seed_policy(m):
        from project_guardian.trust_policy_manager import TrustPolicy
        m.policies["synthetic"] = TrustPolicy("synthetic", "Synthetic", "disposable",
                                              PolicyAction.REVIEW, PolicySeverity.LOW)
        m.save()

    def check_policy(m):
        saved = read(policy_path)
        assert saved["policies"] == {k:v.to_dict() for k,v in m.policies.items()}
        assert saved["default_deny"] is m.default_deny
        reopened = manager()
        assert {k:v.to_dict() for k,v in reopened.policies.items()} == saved["policies"]
        assert reopened.default_deny is m.default_deny
        assert reopened.evaluate_action({"action_type":"synthetic"})["decision"] == m.evaluate_action({"action_type":"synthetic"})["decision"]

    if case == "audit-exception-release":
        log = new_audit()
        seed_audit(log, 49)
        original = log.entries[0].to_dict
        def fail():
            raise RuntimeError("synthetic audit serialization failure")
        log.entries[0].to_dict = fail
        try:
            log.log_event(AuditEventType.POLICY_VIOLATION, "synthetic")
        except RuntimeError:
            pass
        else:
            raise AssertionError("audit serialization exception not propagated")
        finally:
            log.entries[0].to_dict = original
        assert log._lock.acquire(blocking=False)
        log._lock.release()
        assert len(log.entries) == 50
        log.log_event(AuditEventType.POLICY_VIOLATION, "synthetic")
        check_audit(log)
    elif case == "escalation-exception-release":
        h = handler(auto_expire=False)
        req = seed_review(h, "x")
        original = req.to_dict
        def fail():
            raise RuntimeError("synthetic review serialization failure")
        req.to_dict = fail
        try:
            h.approve_escalation("x", "synthetic")
        except RuntimeError:
            pass
        else:
            raise AssertionError("review serialization exception not propagated")
        finally:
            req.to_dict = original
        assert h._lock.acquire(blocking=False)
        h._lock.release()
        assert req.status is EscalationStatus.APPROVED
        assert h.stats["approved"] == 1 and h.stats["pending"] == 0
        h.save()
        check_reviews(h)
    elif case.startswith("audit-"):
        log = new_audit(max_entries=100 if case == "audit-retention" else 10000)
        if case == "audit-healthy":
            seed_audit(log, 49)
            new = log.log_event(AuditEventType.ACTION_ALLOWED, "synthetic")
            assert len(log.entries) == 50 and read(audit_path)["entries"][-1]["entry_id"] == new
            # Public cleanup outside any writer lock remains safe.
            log._cleanup_old_entries()
        else:
            seed_audit(log, 99 if case == "audit-boundary" else 100, old=0 if case == "audit-boundary" else 2)
            new = log.log_event(AuditEventType.POLICY_VIOLATION, "synthetic")
            if case == "audit-boundary":
                assert len(log.entries) == 100
                assert len(read(audit_path)["entries"]) == 100
            else:
                # trim removes first old record, retention removes the second.
                assert len(log.entries) == 99 and log.entries[0].entry_id == "2"
                # Because cleanup leaves 99 entries, existing periodic save
                # should not be forced; explicit save below still works.
                assert not audit_path.exists()
            assert log.entries[-1].entry_id == new
            assert log.stats["violations"] == log.stats["total_entries"] == (100 if case == "audit-boundary" else 101)
        check_audit(log)
    elif case == "escalate":
        log = new_audit()
        h = handler(log, auto_expire=False)
        key = h.escalate_action({"synthetic":1}, {"severity":"high"}, "policy", "synthetic")
        assert h.escalations[key].status is EscalationStatus.PENDING
        assert h.stats["pending"] == h.stats["total_escalations"] == 1
        assert len(log.entries) == 1 and log.entries[0].event_type is AuditEventType.ACTION_ESCALATED
        assert log.entries[0].metadata["escalation_id"] == key
        check_reviews(h)
        check_audit(log)
    elif case in ("approve", "reject", "dismiss"):
        log = new_audit()
        h = handler(log, auto_expire=False)
        seed_review(h, "x")
        h.save()
        assert h.review_escalation("x", case, "synthetic", "note")
        state = {"approve":EscalationStatus.APPROVED,"reject":EscalationStatus.REJECTED,
                 "dismiss":EscalationStatus.DISMISSED}[case]
        assert h.escalations["x"].status is state and h.escalations["x"].review_notes == "note"
        assert h.stats["pending"] == 0 and h.stats[state.value] == 1
        assert not h.review_escalation("x", case, "synthetic")
        assert len(log.entries) == 1 and log.entries[0].event_type is AuditEventType.ACTION_REVIEWED
        assert log.entries[0].result["escalation_id"] == "x" and log.entries[0].result["decision"] == case
        check_reviews(h)
        check_audit(log)
    elif case in ("expire-pending", "expire-load"):
        h = handler(auto_expire=True)
        seed_review(h, "expired", expired=True)
        seed_review(h, "valid")
        h.save()
        if case == "expire-load":
            h = handler(auto_expire=True)
        else:
            assert [r.escalation_id for r in h.get_pending_reviews()] == ["valid"]
        assert h.escalations["expired"].status is EscalationStatus.EXPIRED
        assert h.stats["pending"] == h.stats["expired"] == 1
        assert [r.escalation_id for r in h.get_pending_reviews()] == ["valid"]
        check_reviews(h, auto_expire=True)
    elif case == "clear-resolved":
        h = handler(auto_expire=False)
        seed_review(h, "old", EscalationStatus.APPROVED, old=True)
        seed_review(h, "recent", EscalationStatus.REJECTED)
        seed_review(h, "pending", old=True)
        h.save()
        assert h.clear_resolved() == 1
        assert set(h.escalations) == {"recent", "pending"}
        assert h.stats["approved"] == 1  # lifetime stats unchanged by cleanup
        assert h.clear_resolved() == 0
        check_reviews(h)
    elif case == "review-healthy":
        h = handler(auto_expire=False)
        seed_review(h, "pending", expired=True)
        h.save()
        before = review_path.read_bytes()
        assert not h.review_escalation("missing", "approve", "synthetic")
        assert not h.review_escalation("pending", "bad", "synthetic")
        assert h.get_pending_reviews()[0].status is EscalationStatus.PENDING
        assert h.clear_resolved() == 0 and review_path.read_bytes() == before
        check_reviews(h)
    elif case.startswith("policy-"):
        m = manager()
        if case == "policy-add":
            assert add(m) and m.policies["synthetic"].action is PolicyAction.REVIEW
        elif case == "policy-update":
            seed_policy(m)
            assert m.update_policy("synthetic", {"action":"deny", "enabled":False, "conditions":{"a":1}})
            p = m.policies["synthetic"]
            assert p.action is PolicyAction.DENY and p.enabled is False and p.conditions == {"a":1}
        elif case == "policy-remove":
            seed_policy(m)
            assert m.remove_policy("synthetic") and "synthetic" not in m.policies
        else:
            before = policy_path.read_bytes()
            assert not m.remove_policy("default_deny_all")
            assert not m.remove_policy("missing")
            assert not m.update_policy("missing", {})
            assert policy_path.read_bytes() == before
        check_policy(m)
    elif case == "exception-release":
        m = manager()
        seed_policy(m)
        try:
            m.update_policy("synthetic", {"action":"bad enum"})
        except ValueError:
            pass
        else:
            raise AssertionError("invalid policy action accepted")
        assert m._lock.acquire(blocking=False)
        m._lock.release()
        # Exception while serializing in the lock-held writer must release.
        original = m.policies["synthetic"].to_dict
        def fail():
            raise RuntimeError("synthetic serialization failure")
        m.policies["synthetic"].to_dict = fail
        try:
            m.update_policy("synthetic", {"priority":8})
        except RuntimeError:
            pass
        else:
            raise AssertionError("serialization exception not propagated")
        finally:
            m.policies["synthetic"].to_dict = original
        assert m._lock.acquire(blocking=False)
        m._lock.release()
        assert m.update_policy("synthetic", {"priority":9})
        check_policy(m)
    elif case == "concurrent":
        log = new_audit()
        h = handler(log, auto_expire=False)
        m = manager()
        gate = threading.Barrier(4)
        def worker(i):
            gate.wait(timeout=3)
            ids = []
            for j in range(25):
                ids.append(log.log_event(AuditEventType.POLICY_VIOLATION, "synthetic"))
            key = h.escalate_action({"worker":i}, {"severity":"low"})
            assert h.approve_escalation(key, "synthetic")
            assert add(m, f"worker-{i}")
            assert m.update_policy(f"worker-{i}", {"priority":7})
            return ids, key
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(worker, range(4)))
        assert len({x for ids,_ in results for x in ids}) == 100
        assert len({x.entry_id for x in log.entries}) == len(log.entries) == 108
        assert log.stats["violations"] == 100 and log.stats["escalations"] == 4
        assert h.stats["approved"] == 4 and h.stats["pending"] == 0
        assert len({key for _,key in results}) == 4
        assert sum(x.event_type is AuditEventType.ACTION_REVIEWED for x in log.entries) == 4
        for i in range(4):
            assert m.policies[f"worker-{i}"].priority == 7
        check_reviews(h)
        check_policy(m)
        check_audit(log)
    elif case in ("dashboard-contention", "dashboard-writer"):
        from test_control_panel_restricted_runtime import _panel, _auth
        from types import SimpleNamespace
        log = new_audit()
        h = handler(log, auto_expire=True)
        m = manager()
        seed_review(h, "expired", expired=True)
        h.save()
        panel = _panel(None, config={"contained_startup":True})
        host = panel.orchestrator
        host._running = host._initialized = True
        host.elysia_loop = SimpleNamespace(running=True, paused=False, queue_size=0)
        host.trust_audit,host.trust_escalation,host.trust_policy = log,h,m
        client = panel.app.test_client()
        auth = _auth(panel)
        def status():
            response = client.get("/api/status", headers=auth)
            assert response.status_code == 200
            return response.get_json()["security"]
        assert status() == {"recent_violations":0, "pending_reviews":1, "policy_loaded":True}
        entered,release = threading.Event(),threading.Event()
        req = h.escalations["expired"]
        original = req.to_dict
        if case == "dashboard-writer":
            def paused_serialization():
                entered.set()
                assert release.wait(4)
                return original()
            req.to_dict = paused_serialization
            def hold():
                assert h.approve_escalation("expired", "synthetic")
        else:
            def hold():
                with h._lock:
                    entered.set()
                    assert release.wait(4)
        thread = threading.Thread(target=hold, daemon=True)
        thread.start()
        try:
            assert entered.wait(2)
            assert status() == {"recent_violations":0, "policy_loaded":True}
            expected_state = EscalationStatus.APPROVED if case == "dashboard-writer" else EscalationStatus.PENDING
            assert h.escalations["expired"].status is expected_state
            assert read(review_path)["escalations"]["expired"]["status"] == "pending"
            assert "security" not in client.get("/api/status").get_json()
            assert client.get("/api/status", headers={**auth,"X-Elysia-Token":"wrong"}).status_code in (401,403)
        finally:
            release.set(); thread.join(2)
        assert not thread.is_alive()
        req.to_dict = original
        if case == "dashboard-writer":
            assert status()["pending_reviews"] == 0
            assert h.stats["approved"] == 1
        else:
            assert status()["pending_reviews"] == 1
            # Actual writer after status read must progress and expire as before.
            assert h.get_pending_reviews() == []
            assert status()["pending_reviews"] == 0
        check_reviews(h, auto_expire=True)
    else:
        raise AssertionError(case)


if __name__ == "__main__":
    _exercise(sys.argv[1], Path(sys.argv[2]))
    print("TRUST WRITER CASE PASS")
