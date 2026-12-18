"""The deterministic mutation engine must not depend on a cloud SDK.

The package namespace isolation is the same as the restricted-panel tests:
real pinned mutation/memory/trust/queue modules, not full GuardianCore boot.
No cloud SDK/client is supplied or invoked.
"""
import builtins
import importlib.util
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from test_control_panel_restricted_runtime import _memory


@pytest.fixture
def mutation_module(monkeypatch):
    original = builtins.__import__
    attempts = []

    def import_without_sdk(name, *args, **kwargs):
        if name == "openai" or name.startswith("openai."):
            attempts.append(name)
            raise ModuleNotFoundError("synthetic SDK absent", name="openai")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_sdk)
    source = Path(__file__).resolve().parents[1] / "project_guardian" / "mutation.py"
    # Fresh execution of the exact source, even when another test imported it.
    spec = importlib.util.spec_from_file_location("project_guardian._offline_mutation_probe", source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert attempts == [], "deterministic module eagerly imported cloud SDK"
    return module, attempts


def test_import_and_constructor_ignore_deprecated_key(mutation_module, monkeypatch, tmp_path):
    module, attempts = mutation_module
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-not-a-credential")
    engine = module.MutationEngine(None, api_key="synthetic-deprecated-argument", repo_root=tmp_path)
    assert engine.repo_root == tmp_path.resolve()
    assert attempts == []
    assert engine.mutation_log == []


@pytest.mark.parametrize("key_present", [False, True])
def test_unavailable_generation_returns_before_file_or_prompt_work(
    mutation_module, monkeypatch, tmp_path, caplog, key_present
):
    module, attempts = mutation_module
    if key_present:
        monkeypatch.setenv("OPENAI_API_KEY", "synthetic-not-a-credential")
    else:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    engine = module.MutationEngine(None, repo_root=tmp_path)
    target = tmp_path / "synthetic.txt"
    target.write_text("original", encoding="utf-8")
    def unexpected(*args, **kwargs):
        pytest.fail("unavailable cloud path attempted file or prompt work")
    monkeypatch.setattr(engine, "_validate_and_resolve_path", unexpected)
    monkeypatch.setattr(Path, "read_text", unexpected)
    with caplog.at_level("INFO"):
        result = engine.generate_mutation_with_openai(
            "synthetic.txt", "synthetic instruction", module_name="planner", agent_name="executor")
    assert result is None
    assert attempts == (["openai"] if key_present else [])
    assert ("SDK unavailable" if key_present else "OPENAI_API_KEY not set") in caplog.text
    assert "synthetic-not-a-credential" not in caplog.text
    assert target.read_bytes() == b"original"
    assert not (tmp_path / "guardian_backups").exists()
    assert engine.mutation_log == []


@pytest.mark.parametrize("error", [
    ModuleNotFoundError("internal dependency absent", name="sdk_internal_dependency"),
    ImportError("incompatible SDK"),
])
def test_unrelated_import_failure_is_not_disguised_as_missing_sdk(
    mutation_module, monkeypatch, tmp_path, error
):
    module, _ = mutation_module
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-not-a-credential")
    engine = module.MutationEngine(None, repo_root=tmp_path)
    original = builtins.__import__
    def broken_sdk(name, *args, **kwargs):
        if name == "openai":
            raise error
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", broken_sdk)
    def unexpected(*args, **kwargs):
        pytest.fail("broken SDK attempted file or prompt work")
    monkeypatch.setattr(engine, "_validate_and_resolve_path", unexpected)
    with pytest.raises(type(error), match=str(error)):
        engine.generate_mutation_with_openai("synthetic.txt", "synthetic instruction",
                                             module_name="planner")


def test_local_synthetic_mutation_and_governance_refusals_still_work(
    mutation_module, monkeypatch, tmp_path
):
    module, attempts = mutation_module
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    memory = _memory(tmp_path / "memory.json")
    trust = module.TrustMatrix(memory)
    queue = module.ReviewQueue(queue_file=tmp_path / "reviews.jsonl", memory=memory)
    approvals = module.ApprovalStore(store_file=tmp_path / "approvals.json")
    engine = module.MutationEngine(memory, trust_matrix=trust, review_queue=queue,
                                   approval_store=approvals, repo_root=tmp_path)
    ordinary = tmp_path / "synthetic.txt"
    ordinary.write_text("original", encoding="utf-8")
    result = engine.apply("synthetic.txt", "replacement", origin="synthetic")
    assert result.ok and result.changed_files == ["synthetic.txt"]
    assert ordinary.read_text(encoding="utf-8") == "replacement"
    assert (tmp_path / result.backup_paths[0]).read_text(encoding="utf-8") == "original"
    protected = tmp_path / "CONTROL.md"
    protected.write_text("synthetic protected", encoding="utf-8")
    with pytest.raises(module.MutationDeniedError) as denied:
        engine.apply("CONTROL.md", "must not write")
    assert denied.value.reason == "PROTECTED_PATH_WITHOUT_OVERRIDE"
    with pytest.raises(module.MutationDeniedError) as traversal:
        engine.apply("../outside.txt", "must not write")
    assert traversal.value.reason == "PATH_TRAVERSAL_BLOCKED"
    trust.validate_trust_for_action = Mock(return_value=module.TrustDecision(
        allowed=False, decision="review", reason_code="REVIEW_REQUIRED",
        message="synthetic review", risk_score=0.5))
    with pytest.raises(module.MutationReviewRequiredError):
        engine.apply("CONTROL.md", "must not write", allow_governance_mutation=True)
    assert protected.read_text(encoding="utf-8") == "synthetic protected"
    assert len(engine.mutation_log) == 1
    assert engine.review_with_gpt("synthetic", "synthetic.txt") == "reject"
    assert attempts == []
