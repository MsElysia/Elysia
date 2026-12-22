"""Real mutation containment for existing aliases and whole-batch preflight.

All links target synthetic objects inside the outer artifact sandbox. No
application startup, real system target, provider, or listener is needed.
"""
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from artifact_policy_harness import artifact_sandbox, delta, make_core, manifest, run_ui
from project_guardian.mutation import MutationDeniedError
from test_artifact_policy_run_once import (
    memory_paths, persisted_memory, receipt_paths, write_task,
)

STAMP = "20260101_000000"
OLD = b"old\r\nbytes\n"
NEW = "replacement"


@pytest.fixture
def case(artifact_sandbox, monkeypatch):
    root, project, reports, storage = artifact_sandbox
    core = make_core(project, reports, storage)
    monkeypatch.setattr(core.mutation, "_backup_timestamp", lambda: STAMP)
    for obj, name in ((core.trust, "validate_trust_for_action"),
                      (core.approval_store, "is_approved"),
                      (core.review_queue, "enqueue")):
        monkeypatch.setattr(obj, name, Mock(wraps=getattr(obj, name)))
    return root, project, reports, storage, core


def symlink(link, target, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except NotImplementedError:
        pytest.skip("Platform does not implement symlinks")
    except OSError as exc:
        if sys.platform == "win32" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Native Windows symlink privilege unavailable")
        raise


def hardlink(link, target):
    if not hasattr(os, "link"):
        pytest.skip("Platform does not support hard links")
    os.link(target, link)
    assert link.stat().st_nlink >= 2 and os.path.samefile(link, target)


def setup_alias(case, kind):
    root, project, _, _, _ = case
    outside = root / "sibling"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_bytes(OLD)
    target = project / "nested" / "second.py"
    target.parent.mkdir()
    target.write_bytes(OLD)
    backup_root = project / "guardian_backups"
    leaf = backup_root / "nested" / f"second.py.bak.{STAMP}"
    if kind == "target-hardlink":
        target.unlink()
        hardlink(target, sentinel)
    elif kind == "target-internal-symlink":
        target.unlink()
        local = project / "local.txt"
        local.write_bytes(OLD)
        symlink(target, local)
    elif kind == "target-dangling-symlink":
        target.unlink()
        symlink(target, project / "missing.txt")
    elif kind == "backup-root-symlink":
        symlink(backup_root, outside, directory=True)
    elif kind == "backup-nested-symlink":
        backup_root.mkdir()
        symlink(leaf.parent, outside, directory=True)
    elif kind == "backup-nested-dangling":
        backup_root.mkdir()
        symlink(leaf.parent, outside / "missing", directory=True)
    else:
        leaf.parent.mkdir(parents=True)
        if kind == "backup-leaf-hardlink":
            hardlink(leaf, sentinel)
        elif kind == "backup-leaf-symlink":
            symlink(leaf, sentinel)
        elif kind == "backup-leaf-dangling":
            symlink(leaf, outside / "missing.txt")
        elif kind == "backup-leaf-occupied":
            leaf.write_bytes(OLD)
        elif kind == "backup-leaf-directory":
            leaf.mkdir()
        else:
            raise AssertionError(kind)
    return target, sentinel


ALIASES = [
    "target-hardlink", "target-internal-symlink", "target-dangling-symlink",
    "backup-root-symlink", "backup-nested-symlink", "backup-nested-dangling",
    "backup-leaf-hardlink", "backup-leaf-symlink", "backup-leaf-dangling",
    "backup-leaf-occupied", "backup-leaf-directory",
]


def assert_no_authority(core):
    core.trust.validate_trust_for_action.assert_not_called()
    core.review_queue.enqueue.assert_not_called()
    core.approval_store.is_approved.assert_not_called()
    assert not core.mutation.mutation_log


@pytest.mark.parametrize("kind", ALIASES)
def test_direct_alias_denied_before_gate_or_any_write(case, kind):
    root, project, _, _, core = case
    target, sentinel = setup_alias(case, kind)
    before = manifest(root)
    with pytest.raises(MutationDeniedError) as exc:
        core.mutation.apply(str(target.relative_to(project)), NEW,
                            allow_governance_mutation=True)
    assert exc.value.reason == ("PATH_ALIAS_UNSAFE" if kind.startswith("target")
                                else "BACKUP_PATH_UNSAFE")
    assert manifest(root) == before
    assert sentinel.read_bytes() == OLD
    assert_no_authority(core)


@pytest.mark.parametrize("kind", ["target-hardlink", "backup-root-symlink",
                                  "backup-nested-symlink", "backup-leaf-hardlink",
                                  "backup-leaf-symlink", "backup-leaf-occupied"])
@pytest.mark.parametrize("reverse", [False, True])
def test_actual_route_denies_alias_anywhere_in_batch(case, monkeypatch, kind, reverse):
    root, project, reports, storage, core = case
    second, sentinel = setup_alias(case, kind)
    first = project / "first.py"
    first.write_bytes(OLD)
    changes = [{"path": "first.py", "content": NEW},
               {"path": second.relative_to(project).as_posix(), "content": NEW}]
    if reverse:
        changes.reverse()
    write_task(project, [c["path"] for c in changes], changes, override=True)
    before = manifest(root)
    observed_apply = Mock(wraps=core.mutation.apply)
    monkeypatch.setattr(core.mutation, "apply", observed_apply)
    result = run_ui(monkeypatch, core, project)
    assert result["status"] == "denied" and result["code"] == "MUTATION_DENIED"
    assert result["detail"] == "path_validation_failed"
    observed_apply.assert_not_called()
    assert_no_authority(core)
    assert first.read_bytes() == second.read_bytes() == sentinel.read_bytes() == OLD
    assert delta(before, manifest(root)) == receipt_paths(root, reports, result) | memory_paths()
    persisted_memory(core, storage, "denied", 0.2, False)


@pytest.mark.parametrize("kind", ["backup-root", "target"])
def test_reparse_attribute_fails_closed_in_portable_simulation(case, monkeypatch, kind):
    root, project, _, _, core = case
    target = project / "valid.py"
    target.write_bytes(OLD)
    selected = target if kind == "target" else project / "guardian_backups"
    if kind == "backup-root":
        selected.mkdir()
    original = Path.lstat
    def reparse_lstat(path):
        info = original(path)
        if path == selected:
            return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info
    before = manifest(root)
    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "lstat", reparse_lstat)
        with pytest.raises(MutationDeniedError) as exc:
            core.mutation.apply("valid.py", NEW)
    assert exc.value.reason == ("PATH_ALIAS_UNSAFE" if kind == "target" else "BACKUP_PATH_UNSAFE")
    assert manifest(root) == before
    assert_no_authority(core)


@pytest.mark.parametrize("paths", [
    ["first.py", "./first.py"],
    ["first.py", "first.py"],
    ["new", "new/child.py"],
    ["first.py", f"guardian_backups/first.py.bak.{STAMP}"],
])
def test_conflicting_batch_plan_denied_before_first_apply(case, monkeypatch, paths):
    root, project, reports, storage, core = case
    write_task(project, paths, [{"path": p, "content": NEW} for p in paths], override=True)
    before = manifest(root)
    observed_apply = Mock(wraps=core.mutation.apply)
    monkeypatch.setattr(core.mutation, "apply", observed_apply)
    result = run_ui(monkeypatch, core, project)
    assert result["status"] == "denied" and result["code"] == "MUTATION_DENIED"
    assert result["detail"] == "conflicting_mutation_paths"
    observed_apply.assert_not_called()
    assert_no_authority(core)
    assert delta(before, manifest(root)) == receipt_paths(root, reports, result) | memory_paths()
    persisted_memory(core, storage, "denied", 0.2, False)


def test_normal_batch_exact_original_bytes_and_new_slot_safety(case, monkeypatch):
    root, project, reports, storage, core = case
    first = project / "first.py"
    second = project / "nested" / "second.py"
    second.parent.mkdir()
    for target in (first, second):
        target.write_bytes(OLD)
    paths = ["first.py", "nested/second.py"]
    write_task(project, paths, [{"path": p, "content": NEW} for p in paths], override=False)
    before = manifest(root)
    result = run_ui(monkeypatch, core, project)
    assert result["status"] == "ok" and result["outcome"] == "mutation_applied"
    assert first.read_bytes() == second.read_bytes() == NEW.encode()
    backups = {f"guardian_backups/{p}.bak.{STAMP}" for p in paths}
    assert {Path(entry["backup"]).as_posix() for entry in core.mutation.mutation_log} == backups
    assert all((project / p).read_bytes() == OLD for p in backups)
    assert delta(before, manifest(root)) == receipt_paths(root, reports, result) | memory_paths() | {
        "project/first.py", "project/nested/second.py", "project/guardian_backups",
        "project/guardian_backups/nested", *("project/" + p for p in backups),
    }
    persisted_memory(core, storage, "ok", 1.0, True)

    # A second write in the same timestamp cannot destroy the first backup.
    before = manifest(root)
    with pytest.raises(MutationDeniedError, match="BACKUP_PATH_UNSAFE"):
        core.mutation.apply("first.py", "another replacement")
    assert manifest(root) == before
