"""Synthetic backup-only tests; no mutation, rollback, or real provider."""
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from project_guardian.metacoder import MetaCoder
from project_guardian.file_writer import FileWriter
from project_guardian.memory import MemoryCore
from project_guardian.trust import TrustMatrix, TrustDecision, FILE_WRITE
from project_guardian.review_queue import ReviewQueue
from project_guardian.approval_store import ApprovalStore


@pytest.fixture
def backup(tmp_path):
    root = tmp_path / "repo"
    project = root / "project"
    project.mkdir(parents=True)
    original = project / "sample.py"
    # Preserve exact bytes, including CRLF and non-ASCII source.
    original.write_bytes(b"# caf\xc3\xa9\r\nvalue = 1\r\n")
    memory = Mock(spec=MemoryCore)
    trust = Mock(spec=TrustMatrix)
    trust.validate_trust_for_action.return_value = TrustDecision(
        allowed=True, decision="allow", reason_code="ALLOWED",
        message="synthetic allow", risk_score=0.1)
    queue = ReviewQueue(tmp_path / "review.jsonl")
    store = ApprovalStore(tmp_path / "approval.json")
    writer = FileWriter(memory, trust, queue, store, repo_root=root)
    coder = MetaCoder(file_writer=writer, project_root=str(project),
                       storage_path=str(tmp_path / "metacoder.json"))
    return coder, writer, trust, queue, original


def test_backup_exact_bytes_and_relative_gateway_context(backup):
    coder, writer, trust, queue, original = backup
    before = original.read_bytes()
    result = coder.backup_module("sample.py")
    assert result is not None
    target = Path(result)
    assert target.is_file() and target.read_bytes() == before
    assert original.read_bytes() == before
    args, kwargs = trust.validate_trust_for_action.call_args
    assert args == ("FileWriter", FILE_WRITE)
    ctx = kwargs["context"]
    assert Path(ctx["target"]) == target.relative_to(writer.repo_root)
    assert not Path(ctx["target"]).is_absolute()
    assert ctx["mode"] == "wb" and ctx["bytes"] == len(before)
    assert ctx["allow_overwrite"] is False and ctx["caller_identity"] == "MetaCoder"
    assert queue.list_pending() == []
    # Another backup must not replace the first one.
    second = coder.backup_module("sample.py")
    assert second and second != result and Path(second).read_bytes() == before
    assert target.read_bytes() == before


@pytest.mark.parametrize("decision", ["deny", "review"])
def test_denied_or_review_backup_has_no_artifact(backup, decision):
    coder, writer, trust, queue, original = backup
    before = original.read_bytes()
    trust.validate_trust_for_action.return_value = TrustDecision(
        allowed=False, decision=decision, reason_code="BLOCKED",
        message="synthetic decision", risk_score=0.8)
    assert coder.backup_module("sample.py") is None
    assert original.read_bytes() == before
    assert list(coder.backup_dir.iterdir()) == []
    trust.validate_trust_for_action.assert_called_once()
    pending = queue.list_pending()
    assert len(pending) == (1 if decision == "review" else 0)
    if pending:
        assert pending[0].context["mode"] == "wb"
        assert pending[0].context["bytes"] == len(before)


def test_failed_replace_leaves_no_artifact(backup):
    coder, writer, trust, queue, original = backup
    before = original.read_bytes()
    with patch("project_guardian.file_writer.os.replace", side_effect=OSError("fixture fault")) as replace:
        assert coder.backup_module("sample.py") is None
        replace.assert_called_once()
    assert list(coder.backup_dir.iterdir()) == []
    assert original.read_bytes() == before


@pytest.mark.parametrize("kind", ["absolute", "traversal", "outside", "missing"])
def test_unsafe_or_missing_source_fail_before_gateway(backup, tmp_path, kind):
    coder, writer, trust, queue, original = backup
    outside = tmp_path / "external.py"
    outside.write_bytes(b"outside")
    source = {"absolute": str(original), "traversal": "../project/sample.py",
              "outside": str(outside), "missing": "missing.py"}[kind]
    assert coder.backup_module(source) is None
    trust.validate_trust_for_action.assert_not_called()
    assert list(coder.backup_dir.iterdir()) == []
    assert outside.read_bytes() == b"outside"


def test_symlink_source_outside_project_denied(backup, tmp_path):
    coder, writer, trust, queue, original = backup
    outside = tmp_path / "external.py"
    outside.write_bytes(b"outside")
    link = original.parent / "link.py"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation unavailable")
    assert coder.backup_module("link.py") is None
    trust.validate_trust_for_action.assert_not_called()
    assert list(coder.backup_dir.iterdir()) == []


def test_backup_dir_escape_and_mismatched_gateway_root(backup, tmp_path):
    coder, writer, trust, queue, original = backup
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    coder.backup_dir = unrelated
    assert coder.backup_module("sample.py") is None
    assert list(unrelated.iterdir()) == []
    coder.backup_dir = original.parent / "backups" / "metacoder"
    writer.repo_root = unrelated
    assert coder.backup_module("sample.py") is None
    assert list(coder.backup_dir.iterdir()) == []
    trust.validate_trust_for_action.assert_not_called()


def test_false_success_without_file_is_not_reported(backup):
    coder, writer, trust, queue, original = backup
    with patch.object(writer, "write_file", return_value="[FileWriter] Successfully wrote fixture"):
        assert coder.backup_module("sample.py") is None
    assert list(coder.backup_dir.iterdir()) == []
