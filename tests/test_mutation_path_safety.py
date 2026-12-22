"""Real mutation path gates, isolated stores, and whole-tree write receipts.

No actual OS-sensitive paths or application startup. All targets, including
escape sentinels, are synthetic and under the outer artifact sandbox.
"""
import os
import sys
from unittest.mock import Mock

import pytest

from artifact_policy_harness import (
    CONTROL, TASK, artifact_sandbox, delta, make_core, manifest, run_ui,
)
from project_guardian.memory import MemoryCore
from project_guardian.mutation import (
    MutationDeniedError, MutationEngine, MutationReviewRequiredError,
)
from project_guardian.trust import GOVERNANCE_MUTATION
from test_artifact_policy_run_once import (
    memory_paths, persisted_memory, receipt_paths, write_task,
)

CALLER = "SyntheticPathTest"
OLD = b"original synthetic bytes"
NEW = "new synthetic content"


@pytest.fixture
def mutation_case(artifact_sandbox, monkeypatch):
    root, project, reports, storage = artifact_sandbox
    core = make_core(project, reports, storage, trust_level=0.95)
    engine = core.mutation

    # Observe real decisions, not a replacement allow/deny policy.
    for obj, attr in (
        (engine, "_is_protected_path"),
        (core.trust, "validate_trust_for_action"),
        (core.review_queue, "enqueue"),
        (core.approval_store, "is_approved"),
    ):
        monkeypatch.setattr(obj, attr, Mock(wraps=getattr(obj, attr)))

    provider_calls = []
    def reject_provider(*args, **kwargs):
        provider_calls.append(True)
        raise AssertionError("Unexpected mutation provider invocation")

    for name in ("generate_mutation_with_openai", "review_with_gpt"):
        monkeypatch.setattr(MutationEngine, name, reject_provider)

    assert engine.repo_root == project
    assert engine.trust_matrix is core.trust
    assert engine.review_queue is core.review_queue
    assert engine.approval_store is core.approval_store
    yield root, project, reports, storage, core
    assert not provider_calls


def apply(engine, filename, *, override=False):
    return engine.apply(filename=filename, new_code=NEW, origin=CALLER,
                        caller_identity=CALLER, task_id=TASK,
                        allow_governance_mutation=override)


def assert_no_gate(engine):
    engine._is_protected_path.assert_not_called()
    engine.trust_matrix.validate_trust_for_action.assert_not_called()
    engine.review_queue.enqueue.assert_not_called()
    engine.approval_store.is_approved.assert_not_called()


def assert_unchanged(root, before, engine):
    assert manifest(root) == before
    assert engine.mutation_log == []
    assert engine.last_origin is None


def assert_path_denied(case, filename, reason, detail, *, override=False):
    root, project, _, _, core = case
    engine = core.mutation
    before = manifest(root)
    memory_before = list(core.memory.memory_log)
    try:
        apply(engine, filename, override=override)
    except MutationDeniedError as exc:
        assert exc.filename == filename
        assert exc.reason == reason
        assert exc.context["reason"] == detail
        assert exc.context["path"] == filename
        assert exc.context["repo_root"] == str(project)
    else:
        raise AssertionError("invalid path was accepted")
    assert_no_gate(engine)
    assert_unchanged(root, before, engine)
    assert core.memory.memory_log == memory_before


def sibling(root):
    target = root / "outside.txt"
    target.write_bytes(OLD)
    return target


class TestMutationPathSafety:
    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX absolute path test")
    def test_blocks_absolute_path_posix(self, mutation_case):
        root, _, _, _, _ = mutation_case
        target = sibling(root)
        assert target.is_absolute()
        assert_path_denied(mutation_case, str(target), "PATH_TRAVERSAL_BLOCKED", "absolute_path_rejected")

    @pytest.mark.skipif(sys.platform != "win32", reason="Native Windows absolute path test")
    def test_blocks_absolute_path_windows(self, mutation_case):
        root, _, _, _, _ = mutation_case
        target = sibling(root)
        assert target.is_absolute() and target.drive
        assert_path_denied(mutation_case, str(target), "PATH_TRAVERSAL_BLOCKED", "absolute_path_rejected")

    def test_blocks_traversal_simple(self, mutation_case):
        root, _, _, _, _ = mutation_case
        sibling(root)
        assert_path_denied(mutation_case, "../outside.txt", "PATH_TRAVERSAL_BLOCKED", "traversal_detected")

    def test_blocks_traversal_nested(self, mutation_case):
        root, project, _, _, _ = mutation_case
        sibling(root)
        (project / "a").mkdir()
        (project / "outside.txt").write_bytes(OLD)
        for path in ("a/../outside.txt", "a/../../outside.txt"):
            assert_path_denied(mutation_case, path, "PATH_TRAVERSAL_BLOCKED", "traversal_detected")

    @pytest.mark.skipif(not hasattr(os, "symlink"), reason="Platform has no symlink API")
    def test_blocks_symlink_escape(self, mutation_case):
        root, project, _, _, _ = mutation_case
        outside_dir = root / "outside"
        outside_dir.mkdir()
        target = outside_dir / "target.txt"
        target.write_bytes(OLD)
        link = project / "link_to_outside"
        try:
            os.symlink(outside_dir, link, target_is_directory=True)
        except NotImplementedError:
            pytest.skip("Platform does not implement directory symlinks")
        except OSError as exc:
            # Native Windows can require Developer Mode or symlink privilege.
            if sys.platform == "win32" and getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink privilege unavailable; no junction process invoked")
            raise
        assert link.resolve() == outside_dir
        assert_path_denied(mutation_case, "link_to_outside/target.txt",
                           "PATH_TRAVERSAL_BLOCKED", "path_outside_repo_root")

    def test_denies_before_writing_anything(self, mutation_case):
        root, project, _, _, _ = mutation_case
        target = sibling(root)
        (project / "valid.py").write_bytes(OLD)
        assert_path_denied(mutation_case, str(target), "PATH_TRAVERSAL_BLOCKED", "absolute_path_rejected")

    @pytest.mark.parametrize("invalid", ["../outside.txt", "directory"])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_denies_before_writing_mixed_batch(self, mutation_case, monkeypatch, invalid, reverse):
        root, project, reports, storage, core = mutation_case
        sibling(root)
        (project / "valid.py").write_bytes(OLD)
        (project / "directory").mkdir()
        (project / "directory" / "sentinel").write_bytes(OLD)
        changes = [{"path": "valid.py", "content": NEW}, {"path": invalid, "content": NEW}]
        if reverse:
            changes.reverse()
        write_task(project, [c["path"] for c in changes], changes, override=True)
        before = manifest(root)
        # A real two-change task via actual run_once + ASGI receipt path.
        observed_apply = Mock(wraps=core.mutation.apply)
        monkeypatch.setattr(core.mutation, "apply", observed_apply)
        observed_validate = Mock(wraps=core.mutation._validate_and_resolve_path)
        monkeypatch.setattr(core.mutation, "_validate_and_resolve_path", observed_validate)
        result = run_ui(monkeypatch, core, project)
        if invalid == "directory":
            assert result["status"] == "denied" and result["code"] == "MUTATION_DENIED"
            assert result["reason_code"] == "PATH_TRAVERSAL_BLOCKED"
            assert result["detail"] == "path_validation_failed"
            assert [c.args[0] for c in observed_validate.call_args_list] == [c["path"] for c in changes]
        else:
            assert result["status"] == "error" and result["code"] == "MUTATION_PAYLOAD_INVALID"
            assert "Invalid path" in result["detail"] and invalid in result["detail"]
            observed_validate.assert_not_called()
        observed_apply.assert_not_called()
        assert_no_gate(core.mutation)
        assert not core.mutation.mutation_log
        assert delta(before, manifest(root)) == receipt_paths(root, reports, result) | memory_paths()
        assert (root / "outside.txt").read_bytes() == OLD
        assert (project / "valid.py").read_bytes() == OLD
        assert (project / "directory" / "sentinel").read_bytes() == OLD
        assert (project / "CONTROL.md").read_bytes() == CONTROL
        assert not (project / "guardian_backups").exists()
        persisted_memory(core, storage, result["status"],
                         0.2 if result["status"] == "denied" else 0.0, False)

    def test_allows_safe_path(self, mutation_case):
        root, project, _, storage, core = mutation_case
        target = project / "test.py"
        target.write_bytes(OLD)
        before = manifest(root)
        result = apply(core.mutation, "./test.py")
        assert result.ok is True
        assert result.changed_files == ["test.py"]
        backup_name, = result.backup_paths
        backup = project / backup_name
        assert backup.parent == project / "guardian_backups"
        assert backup.name.startswith("test.py.bak.")
        assert backup.read_bytes() == OLD
        assert target.read_bytes() == NEW.encode()
        entry, = core.mutation.mutation_log
        assert (entry["filename"], entry["backup"], entry["origin"]) == ("test.py", backup_name, CALLER)
        assert core.mutation.last_origin == CALLER
        core.mutation._is_protected_path.assert_called_once_with("test.py")
        core.trust.validate_trust_for_action.assert_not_called()
        core.review_queue.enqueue.assert_not_called()
        core.approval_store.is_approved.assert_not_called()
        memory = MemoryCore(filepath=str(storage / "memory.json"),
                            enable_timeline_logging=False, enable_vector_search=False)
        assert memory.memory_log == core.memory.memory_log
        assert any(r["category"] == "mutation" and r["thought"] == result.summary for r in memory.memory_log)
        assert delta(before, manifest(root)) == memory_paths() | {
            "project/test.py", "project/guardian_backups", backup.relative_to(root).as_posix(),
        }

    def test_blocks_writing_to_directory(self, mutation_case):
        _, project, _, _, _ = mutation_case
        directory = project / "test_dir"
        directory.mkdir()
        (directory / "sentinel").write_bytes(OLD)
        assert_path_denied(mutation_case, "test_dir", "PATH_IS_DIRECTORY", "target_is_directory")

    def test_validation_occurs_before_governance_check(self, mutation_case):
        root, _, _, _, _ = mutation_case
        # Even a protected basename and explicit override cannot authorize an absolute path.
        outside = root / "CONTROL.md"
        outside.write_bytes(OLD)
        assert_path_denied(mutation_case, str(outside), "PATH_TRAVERSAL_BLOCKED",
                           "absolute_path_rejected", override=True)

    def test_normalized_paths_in_context(self, mutation_case):
        root, project, reports, storage, core = mutation_case
        before = manifest(root)
        # The protected synthetic control is reviewed, never promoted or written.
        with pytest.raises(MutationReviewRequiredError) as caught:
            apply(core.mutation, "./CONTROL.md", override=True)
        request = core.review_queue.get_request(caught.value.request_id)
        context = {"component": "MutationEngine", "action": GOVERNANCE_MUTATION,
                   "touched_paths": ["CONTROL.md"], "override_flag": True,
                   "caller_identity": CALLER, "task_id": TASK}
        core.mutation._is_protected_path.assert_called_once_with("CONTROL.md")
        core.trust.validate_trust_for_action.assert_called_once_with(
            "MutationEngine", GOVERNANCE_MUTATION, context=context)
        assert request.status == "pending" and request.context == context
        assert not core.approval_store.is_approved(request.request_id, context=context)
        assert (project / "CONTROL.md").read_bytes() == CONTROL
        assert not core.mutation.mutation_log
        memory = MemoryCore(filepath=str(storage / "memory.json"),
                            enable_timeline_logging=False, enable_vector_search=False)
        assert memory.memory_log == core.memory.memory_log
        assert any("Borderline trust" in r["thought"] for r in memory.memory_log)
        assert delta(before, manifest(root)) == memory_paths() | {
            "project/REPORTS/review_queue.jsonl", "project/REPORTS/review_queue.jsonl.review.lock",
        }

    def test_denial_assertions_detect_simulated_validator_bypass(self, mutation_case, monkeypatch):
        # Fault injection only: the target is outside the synthetic PROJECT but
        # inside the approved outer temporary root; no real external write.
        root, _, _, _, core = mutation_case
        target = sibling(root)
        before = manifest(root)
        monkeypatch.setattr(core.mutation, "_validate_and_resolve_path",
                            lambda path: (target, "outside.txt"))
        with pytest.raises(AssertionError, match="invalid path was accepted"):
            assert_path_denied(mutation_case, "../outside.txt", "PATH_TRAVERSAL_BLOCKED",
                               "traversal_detected")
        assert target.read_bytes() == NEW.encode()
        with pytest.raises(AssertionError):
            assert_unchanged(root, before, core.mutation)
