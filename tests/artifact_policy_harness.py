"""Disposable artifact-policy test harness; no application construction or listeners.

Real core routing, mutation, trust, memory, review/approval and UI receipt writer
are used. Only the startup factory and unrelated health/task/planner collaborators
are replaced, following test_task_execution's detached-core pattern.
"""
import asyncio
import builtins
import datetime
import importlib.util
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from unittest.mock import Mock

import pytest

from project_guardian import approval_store, core as core_module, guardian_singleton
from project_guardian import planner_readiness, review_queue
from project_guardian.core import GuardianCore
from project_guardian.memory import MemoryCore
from project_guardian.mutation import MutationEngine
from project_guardian.trust import TrustMatrix
from project_guardian.local_memory_chat import LocalOllama

SOURCE_ROOT = Path(__file__).resolve().parents[1]
TASK = "TASK-0001"
CONTROL = b"CURRENT_TASK: TASK-0001\n"


def manifest(root):
    """Whole disposable tree: directory entries and exact file contents."""
    return {p.relative_to(root).as_posix(): (
        ("symlink", os.readlink(p)) if p.is_symlink() else
        ("directory",) if p.is_dir() else ("file", p.read_bytes())
    ) for p in root.rglob("*")}


def delta(before, after):
    return {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}


@pytest.fixture
def artifact_sandbox(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    project = root / "project"
    reports = project / "REPORTS"
    home = root / "home"
    storage = project / "storage"
    for directory in (reports, project / "TASKS", project / "MUTATIONS", home, storage):
        directory.mkdir(parents=True, exist_ok=True)
    (project / "CONTROL.md").write_bytes(CONTROL)
    (root / "evil.txt").write_bytes(b"denied sibling sentinel")
    (root / "home" / "sentinel").write_bytes(b"synthetic home sentinel")
    singleton = (GuardianCore._any_instance_initialized, guardian_singleton._guardian_core_instance,
                 guardian_singleton._monitoring_started)
    forbidden_calls = []
    repo_reports = SOURCE_ROOT / "REPORTS"
    original_reports = manifest(repo_reports)

    with monkeypatch.context() as scoped:
        scoped.chdir(project)
        for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMPDIR", "TEMP", "TMP"):
            scoped.setenv(name, str(home))
        scoped.setattr(tempfile, "tempdir", str(home))
        scoped.setattr(sys, "dont_write_bytecode", True)

        def forbidden(name):
            def reject(*args, **kwargs):
                forbidden_calls.append(name)
                raise AssertionError(f"Unexpected artifact-policy side effect: {name}")
            return reject

        for owner, name in (
            (socket.socket, "connect"), (socket.socket, "connect_ex"), (socket.socket, "bind"),
            (socket, "create_connection"), (subprocess, "Popen"), (os, "system"),
            (GuardianCore, "__init__"), (GuardianCore, "_load_api_keys_from_folder"),
            (LocalOllama, "generate"),
        ):
            scoped.setattr(owner, name, forbidden(name))

        # Fail even on swallowed out-of-root write attempts. No filesystem-redirection
        # primitives are introduced by this fixture; descriptor writes use admitted opens.
        def admit(path, *, writing):
            if isinstance(path, int):
                return
            resolved = Path(os.fsdecode(path)).resolve()
            if any(part.casefold() == "api keys" for part in resolved.parts):
                forbidden("credential folder access")()
            if writing and not resolved.is_relative_to(root):
                forbidden("write outside disposable root")()

        for owner in (builtins, io):
            original = owner.open

            def guarded_open(file, mode="r", *args, _original=original, **kwargs):
                admit(file, writing=any(c in mode for c in "wax+"))
                return _original(file, mode, *args, **kwargs)

            scoped.setattr(owner, "open", guarded_open)

        original_os_open = os.open
        def guarded_os_open(path, flags, *args, **kwargs):
            if kwargs.get("dir_fd") is not None:
                forbidden("descriptor-relative open")()
            admit(path, writing=bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)))
            return original_os_open(path, flags, *args, **kwargs)
        scoped.setattr(os, "open", guarded_os_open)

        for name in ("mkdir", "rmdir", "unlink", "remove", "chmod", "rename", "replace"):
            original = getattr(os, name)
            def guarded_path(path, *args, _original=original, _name=name, **kwargs):
                if any(v is not None for k, v in kwargs.items() if k.endswith("dir_fd")):
                    forbidden("descriptor-relative filesystem mutation")()
                admit(path, writing=True)
                if _name in ("rename", "replace"):
                    admit(args[0], writing=True)
                return _original(path, *args, **kwargs)
            scoped.setattr(os, name, guarded_path)

        scoped.setattr(planner_readiness, "clear_autonomy_noop_streak", Mock())
        scoped.setattr(planner_readiness, "record_autonomy_noop_outcome", Mock())
        yield root, project, reports, storage
        assert forbidden_calls == []
        assert manifest(repo_reports) == original_reports
    assert (GuardianCore._any_instance_initialized, guardian_singleton._guardian_core_instance,
            guardian_singleton._monitoring_started) == singleton


def make_core(project, reports, storage, *, trust_level=None):
    core = object.__new__(GuardianCore)
    core._initialized = True
    core._running = False
    core.start_time = datetime.datetime.now()
    core.control_path = project / "CONTROL.md"
    core.tasks_dir = project / "TASKS"
    core.mutations_dir = project / "MUTATIONS"
    core._mistral_outcome_boost = {}
    core.memory = MemoryCore(filepath=str(storage / "memory.json"),
                             enable_timeline_logging=False, enable_vector_search=False)
    core.trust = TrustMatrix(core.memory)
    if trust_level is not None:
        core.trust.trust["MutationEngine"] = trust_level
    core.review_queue = review_queue.ReviewQueue(queue_file=reports / "review_queue.jsonl", memory=core.memory)
    core.approval_store = approval_store.ApprovalStore(store_file=reports / "approval_store.json")
    core.mutation = MutationEngine(core.memory, trust_matrix=core.trust,
                                   review_queue=core.review_queue, approval_store=core.approval_store,
                                   repo_root=project)
    core.tasks = Mock(spec_set=["get_active_tasks"])
    core.tasks.get_active_tasks.return_value = []
    core.run_safety_check = Mock(return_value={"status": "ok"})
    return core


def ui_module(monkeypatch, project, queue, store):
    """Load the actual UI source in a private namespace, binding its default
    stores before module initialization. Do not create repo REPORTS or a server.
    """
    with monkeypatch.context() as scoped:
        scoped.setattr(review_queue, "ReviewQueue", lambda *a, **kw: queue)
        scoped.setattr(approval_store, "ApprovalStore", lambda *a, **kw: store)
        scoped.setattr(sys, "path", list(sys.path))
        spec = importlib.util.spec_from_file_location(
            "_artifact_policy_ui", SOURCE_ROOT / "project_guardian" / "ui" / "app.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    assert module.FASTAPI_AVAILABLE, module.FASTAPI_IMPORT_ERROR
    module.project_root = project
    return module


def post_ui(module, path, **kwargs):
    import httpx
    async def request():
        transport = httpx.ASGITransport(app=module.app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            return await client.post(path, follow_redirects=False, **kwargs)
    return asyncio.run(request())


def run_ui(monkeypatch, core, project):
    module = ui_module(monkeypatch, project, core.review_queue, core.approval_store)
    receipts = []
    actual_run_once = core.run_once
    def observed_run_once():
        result = actual_run_once()
        receipts.append(result)
        return result
    factory = Mock(return_value=core)
    with monkeypatch.context() as scoped:
        scoped.setattr(core, "run_once", observed_run_once)
        scoped.setattr(core_module, "GuardianCore", factory)
        response = post_ui(module, "/control/run-once")
    factory.assert_called_once_with(config={"enable_vector_memory": False, "enable_resource_monitoring": False})
    assert response.status_code == 302, response.text
    assert response.headers["location"] == "/"
    assert len(receipts) == 1
    return receipts[0]
