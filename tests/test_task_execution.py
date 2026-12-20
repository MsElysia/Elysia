"""Offline unit contracts for real GuardianCore task routing and handlers.

The fixture does NOT exercise construction, startup/health, provider activation,
the gateway's own authorization implementation, or native PowerShell execution.
Only unrelated collaborators and the gateway transport boundary are substituted.
"""

import datetime
import os
import socket
import subprocess
import sys
from unittest.mock import Mock

import pytest

from project_guardian import guardian_singleton, planner_readiness
from project_guardian.core import GuardianCore
from project_guardian.external import TrustDeniedError, TrustReviewRequiredError
from project_guardian.subprocess_runner import SubprocessRunner

TASK = "TASK-0001"
CONTROL = f"CURRENT_TASK: {TASK}\n# Preserve unrelated control text\n"


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def task_core(tmp_path, monkeypatch):
    """Build only the state consumed by run_once; never invoke __init__."""
    flag = GuardianCore._any_instance_initialized
    singleton = guardian_singleton._guardian_core_instance
    monitoring = guardian_singleton._monitoring_started
    modules = {name: sys.modules[name] for name in (
        "project_guardian", "project_guardian.core",
        "project_guardian.guardian_singleton", "project_guardian.planner_readiness",
        "project_guardian.subprocess_runner")}
    environment = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}

    with monkeypatch.context() as scoped:
        forbidden = []
        for owner, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                            (socket, "create_connection"), (subprocess, "Popen"),
                            (os, "system"), (GuardianCore, "__init__")):
            guard = Mock(side_effect=AssertionError(f"Unexpected task-test side effect: {name}"))
            scoped.setattr(owner, name, guard)
            forbidden.append(guard)
        # Outcome-learning counters are global in production; don't mutate them
        # from these unrelated routing contracts.
        scoped.setattr(planner_readiness, "clear_autonomy_noop_streak", Mock())
        scoped.setattr(planner_readiness, "record_autonomy_noop_outcome", Mock())

        def make_core(name="case"):
            root = tmp_path / name
            root.mkdir()
            core = object.__new__(GuardianCore)
            core._initialized = True
            core._running = False
            core.start_time = datetime.datetime.now()
            core.control_path = root / "CONTROL.md"
            core.tasks_dir = root / "TASKS"
            core.mutations_dir = root / "MUTATIONS"
            core.tasks_dir.mkdir()
            core.mutations_dir.mkdir()
            core.control_path.write_text(CONTROL, encoding="utf-8")
            (core.mutations_dir / "sentinel.txt").write_text("synthetic mutation data", encoding="utf-8")
            core._mistral_outcome_boost = {}
            core.memory = Mock(spec_set=["remember"])
            core.tasks = Mock(spec_set=["get_active_tasks"])
            core.tasks.get_active_tasks.return_value = []
            core.trust = Mock(spec_set=["decay_all"])
            core.run_safety_check = Mock(return_value={"status": "ok"})
            core.subprocess_runner = Mock(spec_set=SubprocessRunner)
            core.subprocess_runner.run_command.return_value = {
                "stdout": "Synthetic acceptance output", "stderr": "",
                "returncode": 0, "success": True,
            }
            return core

        yield make_core
        for guard in forbidden:
            guard.assert_not_called()

    assert GuardianCore._any_instance_initialized is flag
    assert guardian_singleton._guardian_core_instance is singleton
    assert guardian_singleton._monitoring_started is monitoring
    assert all(sys.modules[name] is module for name, module in modules.items())
    assert {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"} == environment


def write_contract(core, text):
    (core.tasks_dir / f"{TASK}.md").write_text(text, encoding="utf-8")


def write_acceptance(core):
    # The actual handler resolves the script from mutations_dir.parent.
    script = core.mutations_dir.parent / "scripts" / "acceptance.ps1"
    script.parent.mkdir()
    script.write_text("# Synthetic acceptance script\n", encoding="utf-8")
    return script


def assert_gateway_call(core, script):
    core.subprocess_runner.run_command.assert_called_once_with(
        command=["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(script.resolve())],
        caller_identity="GuardianCore", task_id=TASK, request_id=None, timeout=300,
    )


@pytest.mark.parametrize(("contract", "detail"), [
    ("TASK_TYPE: UNKNOWN_TYPE\n", "Unknown TASK_TYPE: UNKNOWN_TYPE"),
    ("# TASK-0001\n\nNo TASK_TYPE directive\n", "Missing TASK_TYPE directive"),
    ("TASK_TYPE: RUN_ACCEPTANCE\nTASK_TYPE: CLEAR_CURRENT_TASK\n",
     "Multiple TASK_TYPE directives"),
], ids=["unknown", "missing", "multiple"])
def test_invalid_task_type_returns_error(task_core, contract, detail):
    core = task_core()
    write_contract(core, contract)
    before = snapshot(core.mutations_dir.parent)
    result = core.run_once()
    assert result["status"] == "error"
    assert result["code"] == "TASK_TYPE_INVALID"
    assert result["current_task"] == TASK
    assert detail.lower() in result["detail"].lower()
    core.subprocess_runner.run_command.assert_not_called()
    assert snapshot(core.mutations_dir.parent) == before


def test_run_acceptance_calls_acceptance_runner(task_core):
    core = task_core()
    write_contract(core, "TASK_TYPE: RUN_ACCEPTANCE\n")
    script = write_acceptance(core)
    before = snapshot(core.mutations_dir.parent)
    result = core.run_once()
    assert_gateway_call(core, script)
    assert result["status"] == "ok"
    assert result["current_task"] == TASK
    assert result["task_type"] == "RUN_ACCEPTANCE"
    assert result["outcome"] == "acceptance_ran"
    assert result["exit_code"] == 0
    assert snapshot(core.mutations_dir.parent) == before


def test_run_acceptance_handles_missing_script(task_core):
    core = task_core()
    write_contract(core, "TASK_TYPE: RUN_ACCEPTANCE\n")
    before = snapshot(core.mutations_dir.parent)
    result = core.run_once()
    assert result["status"] == "error"
    assert result["code"] == "ACCEPTANCE_SCRIPT_NOT_FOUND"
    assert result["current_task"] == TASK
    assert str(core.mutations_dir.parent / "scripts" / "acceptance.ps1") in result["detail"]
    core.subprocess_runner.run_command.assert_not_called()
    assert snapshot(core.mutations_dir.parent) == before


def test_clear_current_task_updates_control(task_core):
    core = task_core()
    write_contract(core, "TASK_TYPE: CLEAR_CURRENT_TASK\n")
    before = snapshot(core.mutations_dir.parent)
    result = core.run_once()
    assert result["status"] == "ok"
    assert result["current_task"] == TASK
    assert result["task_type"] == "CLEAR_CURRENT_TASK"
    assert result["outcome"] == "task_cleared"
    before["CONTROL.md"] = before["CONTROL.md"].replace(TASK.encode(), b"NONE")
    assert snapshot(core.mutations_dir.parent) == before
    core.subprocess_runner.run_command.assert_not_called()


def test_clear_current_task_handler_creates_missing_control(task_core):
    """run_once needs an existing control; test the actual handler's create path."""
    core = task_core()
    write_contract(core, "TASK_TYPE: CLEAR_CURRENT_TASK\n")
    core.control_path.unlink()
    before = snapshot(core.mutations_dir.parent)
    # Missing control is an error at the public entrypoint, not a task grant.
    result = core.run_once()
    assert result["status"] == "error" and result["code"] == "CONTROL_MISSING"
    assert snapshot(core.mutations_dir.parent) == before
    # Exercise the actual dispatched handler, not a fabricated task read.
    result = core._execute_task(TASK, "CLEAR_CURRENT_TASK")
    assert result["status"] == "ok"
    assert result["outcome"] == "task_cleared"
    before["CONTROL.md"] = ("CURRENT_TASK: NONE" + os.linesep).encode()
    assert snapshot(core.mutations_dir.parent) == before
    core.subprocess_runner.run_command.assert_not_called()


@pytest.mark.parametrize("review", [False, True], ids=["denied", "review"])
def test_run_acceptance_preserves_gateway_refusal(task_core, review):
    core = task_core()
    write_contract(core, "TASK_TYPE: RUN_ACCEPTANCE\n")
    script = write_acceptance(core)
    if review:
        error = TrustReviewRequiredError("synthetic-review", "GuardianCore",
                                         "subprocess", str(script), "Approval required")
    else:
        error = TrustDeniedError("GuardianCore", "subprocess", str(script), "synthetic-denial")
    core.subprocess_runner.run_command.side_effect = error
    before = snapshot(core.mutations_dir.parent)
    result = core.run_once()
    assert_gateway_call(core, script)
    assert result["current_task"] == TASK
    assert result["task_type"] == "RUN_ACCEPTANCE"
    if review:
        assert result["status"] == "needs_review"
        assert result["request_id"] == "synthetic-review"
        assert result["summary"] == "Approval required"
        assert result["outcome"] == "acceptance_review_required"
    else:
        assert result["status"] == "denied"
        assert result["code"] == "ACCEPTANCE_DENIED"
        assert result["reason_code"] == "synthetic-denial"
        assert "synthetic-denial" in result["detail"]
    assert snapshot(core.mutations_dir.parent) == before


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
def test_repeated_task_cores_are_isolated(task_core, reverse):
    first, second = task_core("first"), task_core("second")
    write_contract(first, "TASK_TYPE: CLEAR_CURRENT_TASK\n")
    write_contract(second, "TASK_TYPE: RUN_ACCEPTANCE\n")
    script = write_acceptance(second)
    before_first, before_second = snapshot(first.mutations_dir.parent), snapshot(second.mutations_dir.parent)
    for core in ([second, first] if reverse else [first, second]):
        assert core.run_once()["status"] == "ok"
    before_first["CONTROL.md"] = before_first["CONTROL.md"].replace(TASK.encode(), b"NONE")
    assert snapshot(first.mutations_dir.parent) == before_first
    assert snapshot(second.mutations_dir.parent) == before_second
    first.subprocess_runner.run_command.assert_not_called()
    assert_gateway_call(second, script)
    assert first.run_once()["status"] == "idle"
    assert snapshot(first.mutations_dir.parent) == before_first
    assert snapshot(second.mutations_dir.parent) == before_second
