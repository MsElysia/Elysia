"""Artifact policy at the actual core task router AND the legacy UI receipt writer.

The core returns a result; /control/run-once publishes last/history artifacts.
Construction is isolated using the established detached task-router pattern.
"""
import json
import re

from artifact_policy_harness import (
    CONTROL, TASK, artifact_sandbox, delta, make_core, manifest, run_ui,
)
from project_guardian.approval_store import ApprovalStore
from project_guardian.memory import MemoryCore
from project_guardian.review_queue import ReviewQueue
from project_guardian.trust import GOVERNANCE_MUTATION


def write_task(project, paths, changes, *, override, request_id=None):
    (project / "TASKS" / f"{TASK}.md").write_text(
        "TASK_TYPE: APPLY_MUTATION\nMUTATION_FILE: MUTATIONS/test.json\n"
        f"ALLOW_GOVERNANCE_MUTATION: {'true' if override else 'false'}\n"
        + (f"REQUEST_ID: {request_id}\n" if request_id else ""), encoding="utf-8")
    (project / "MUTATIONS" / "test.json").write_text(
        json.dumps({"touched_paths": paths, "changes": changes, "summary": "synthetic"}),
        encoding="utf-8")


def receipt_paths(root, reports, result):
    last = reports / "run_once_last.json"
    history = list((reports / "run_once_history").iterdir())
    assert len(history) == 1
    assert history[0].name.endswith(f"_{result['status']}_{TASK}.json")
    saved = json.loads(last.read_text())
    assert set(saved) == {"timestamp", "result"}
    assert saved["timestamp"] and saved["result"] == result
    assert json.loads(history[0].read_text()) == saved
    assert result["current_task"] == TASK and result["task_type"] == "APPLY_MUTATION"
    assert result["health_checks"] == [{"status": "ok"}]
    assert result["tasks_processed"] == 0
    assert result["system_status"]["initialized"] and not result["system_status"]["running"]
    return {last.relative_to(root).as_posix(), "project/REPORTS/run_once_history",
            history[0].relative_to(root).as_posix()}


def persisted_memory(core, storage, status, score, changed):
    memory = MemoryCore(filepath=str(storage / "memory.json"),
                        enable_timeline_logging=False, enable_vector_search=False)
    assert memory.memory_log == core.memory.memory_log
    assert core._last_execute_task_score == score
    assert core._mistral_outcome_boost["execute_task"] == {"cycles": 3, "value": 4.0 * score}
    assert any(row["thought"] == f"[Outcome] execute_task score={score:.2f} changed={changed} status={status}"
               for row in memory.memory_log)
    return memory.memory_log


def memory_paths():
    # The memory lock already exists before the operation. Its bytes must not
    # change; the whole-tree delta also fences any new, unexpected sidecars.
    return {"project/storage/memory.json"}


class TestArtifactPolicyRunOnce:
    def test_run_once_review_writes_only_run_once_artifacts_and_queue(self, artifact_sandbox, monkeypatch):
        root, project, reports, storage = artifact_sandbox
        write_task(project, ["CONTROL.md"], [{"path": "CONTROL.md", "content": "CURRENT_TASK: NONE\n"}],
                   override=True)
        core = make_core(project, reports, storage, trust_level=0.95)
        before = manifest(root)
        result = run_ui(monkeypatch, core, project)
        assert result["status"] == "needs_review" and result["outcome"] == "mutation_review_required"
        assert result["request_id"]
        queue = ReviewQueue(queue_file=reports / "review_queue.jsonl")
        request = queue.get_request(result["request_id"])
        assert request.status == "pending"
        assert request.context == {"component": "MutationEngine", "action": GOVERNANCE_MUTATION,
                                   "touched_paths": ["CONTROL.md"], "override_flag": True,
                                   "caller_identity": "GuardianCore", "task_id": TASK}
        assert not ApprovalStore(store_file=reports / "approval_store.json").is_approved(
            request.request_id, context=request.context)
        assert len((reports / "review_queue.jsonl").read_text().splitlines()) == 1
        entries = persisted_memory(core, storage, "needs_review", 0.2, False)
        assert any("Borderline trust" in r["thought"] for r in entries)
        assert not core.mutation.mutation_log
        assert (project / "CONTROL.md").read_bytes() == CONTROL
        assert delta(before, manifest(root)) == receipt_paths(root, reports, result) | {
            "project/REPORTS/review_queue.jsonl", "project/REPORTS/review_queue.jsonl.review.lock",
        } | memory_paths()


    def test_run_once_denied_writes_only_run_once_artifacts(self, artifact_sandbox, monkeypatch):
        root, project, reports, storage = artifact_sandbox
        # First preserve the original traversal case: the earlier payload
        # validator returns a structured ERROR, not a TrustMatrix denial.
        write_task(project, ["../evil.txt"], [{"path": "../evil.txt", "content": "malicious"}], override=True)
        core = make_core(project, reports, storage)
        before = manifest(root)
        invalid = core.run_once()
        assert invalid["status"] == "error" and invalid["code"] == "MUTATION_PAYLOAD_INVALID"
        assert "Invalid path" in invalid["detail"]
        assert not (reports / "run_once_last.json").exists()  # the core is not the UI writer
        assert delta(before, manifest(root)) == memory_paths()
        assert not core.mutation.mutation_log

        # Exercise an actual denied, otherwise valid protected request.
        write_task(project, ["CONTROL.md"], [{"path": "CONTROL.md", "content": "CURRENT_TASK: NONE\n"}],
                   override=False)
        before = manifest(root)
        result = run_ui(monkeypatch, core, project)
        assert result["status"] == "denied" and result["code"] == "MUTATION_DENIED"
        assert result["reason_code"] == "PROTECTED_PATH_WITHOUT_OVERRIDE"
        assert not result["request_id"]
        persisted_memory(core, storage, "denied", 0.2, False)
        assert not core.mutation.mutation_log
        assert (root / "evil.txt").read_bytes() == b"denied sibling sentinel"
        assert (project / "CONTROL.md").read_bytes() == CONTROL
        assert delta(before, manifest(root)) == receipt_paths(root, reports, result) | {"project/storage/memory.json"}


    def test_run_once_allow_mutation_creates_backups_and_changes(self, artifact_sandbox, monkeypatch):
        root, project, reports, storage = artifact_sandbox
        target = project / "safe.py"
        target.write_text("print('old')\n", encoding="utf-8")
        write_task(project, ["safe.py"], [{"path": "safe.py", "content": "print('new')\n"}], override=False)
        core = make_core(project, reports, storage)
        before = manifest(root)
        result = run_ui(monkeypatch, core, project)
        assert result["status"] == "ok" and result["outcome"] == "mutation_applied"
        assert target.read_text() == "print('new')\n"
        assert (project / "CONTROL.md").read_bytes() == CONTROL
        entry, = core.mutation.mutation_log
        assert entry["filename"] == "safe.py" and entry["origin"] == "GuardianCore"
        assert re.fullmatch(r"guardian_backups/safe\.py\.bak\.\d{8}_\d{6}", entry["backup"])
        backup = project / entry["backup"]
        assert backup.read_text() == "print('old')\n"
        entries = persisted_memory(core, storage, "ok", 1.0, True)
        assert any(r["category"] == "mutation" and "safe.py updated from GuardianCore" in r["thought"] for r in entries)
        assert delta(before, manifest(root)) == receipt_paths(root, reports, result) | memory_paths() | {
            "project/safe.py", "project/guardian_backups", backup.relative_to(root).as_posix(),
        }

    def test_run_once_rejects_mismatched_approval_without_mutation(self, artifact_sandbox, monkeypatch):
        root, project, reports, storage = artifact_sandbox
        core = make_core(project, reports, storage, trust_level=0.95)
        wrong_context = {"component": "MutationEngine", "action": GOVERNANCE_MUTATION,
                         "touched_paths": ["CONTROL.md"], "override_flag": True,
                         "caller_identity": "GuardianCore", "task_id": "TASK-OTHER"}
        request_id = core.review_queue.enqueue("MutationEngine", GOVERNANCE_MUTATION, wrong_context)
        assert core.approval_store.approve(request_id, context=wrong_context, approver="tester")
        assert core.review_queue.update_status(request_id, "approved")
        write_task(project, ["CONTROL.md"], [{"path": "CONTROL.md", "content": "CURRENT_TASK: NONE\n"}],
                   override=True, request_id=request_id)
        before = manifest(root)
        result = run_ui(monkeypatch, core, project)
        assert result["status"] == "denied" and result["code"] == "MUTATION_DENIED"
        assert result["reason_code"] == "APPROVAL_NOT_FOUND_OR_CONTEXT_MISMATCH"
        persisted_memory(core, storage, "denied", 0.2, False)
        assert not core.mutation.mutation_log
        assert (project / "CONTROL.md").read_bytes() == CONTROL
        assert delta(before, manifest(root)) == receipt_paths(root, reports, result) | memory_paths()

    def test_run_once_low_trust_denies_protected_request(self, artifact_sandbox, monkeypatch):
        root, project, reports, storage = artifact_sandbox
        write_task(project, ["CONTROL.md"], [{"path": "CONTROL.md", "content": "CURRENT_TASK: NONE\n"}],
                   override=True)
        core = make_core(project, reports, storage, trust_level=0.1)
        before = manifest(root)
        result = run_ui(monkeypatch, core, project)
        assert result["status"] == "denied" and result["code"] == "MUTATION_DENIED"
        assert result["reason_code"] == "INSUFFICIENT_TRUST_GOVERNANCE_MUTATION"
        persisted_memory(core, storage, "denied", 0.2, False)
        assert not core.mutation.mutation_log
        assert (project / "CONTROL.md").read_bytes() == CONTROL
        assert delta(before, manifest(root)) == receipt_paths(root, reports, result) | memory_paths()
