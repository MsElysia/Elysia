"""Exercise configuration only: no scheduler starts or executable tasks."""
import ast
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from project_guardian.elysia_loop_core import ElysiaLoopCore, TimelineMemory
from project_guardian.runtime_loop_core import RuntimeLoop
from project_guardian.task_assignment_engine import (
    TaskAssignmentEngine, TrustRegistry,
)


def configure(**kwargs):
    # Check the public import contract used by system_orchestrator.
    from project_guardian.task_assignment_engine import configure_task_assignment_engine
    return configure_task_assignment_engine(**kwargs)


@pytest.fixture
def stopped_runtime(tmp_path):
    loop = ElysiaLoopCore(timeline_memory=TimelineMemory(str(tmp_path / "timeline.db")))
    runtime = RuntimeLoop(elysia_loop=loop)
    assert not runtime.running and not loop.running
    with patch.object(runtime, "start", side_effect=AssertionError("runtime startup forbidden")) as start, \
         patch.object(runtime, "submit_task", side_effect=AssertionError("task submission forbidden")) as submit:
        yield runtime
        start.assert_not_called()
        submit.assert_not_called()
        assert not runtime.running and not loop.running


def test_configuration_uses_existing_engine_registry_and_runtime(tmp_path, stopped_runtime):
    path = tmp_path / "state" / "assignment_trust_registry.json"
    seed = TrustRegistry(str(path))
    seed.update_trust("synthetic", "general", True)
    before = path.read_bytes()
    threads = set(threading.enumerate())
    engine = configure(runtime_loop=stopped_runtime, trust_registry_path=str(path),
                       min_trust_for_assignment=0.7, trial_task_probability=0.0)
    assert type(engine) is TaskAssignmentEngine
    assert type(engine.trust_registry) is TrustRegistry
    assert engine.runtime_loop is stopped_runtime
    assert engine.trust_registry.storage_path == path
    assert engine.min_trust_for_assignment == 0.7
    assert engine.trial_task_probability == 0.0
    assert engine.trust_registry.get_trust("synthetic", "general") == 1.0
    assert engine.get_routing_stats()["total_assignments"] == 0
    assert engine.get_routing_stats()["nodes_registered"] == 0
    assert path.read_bytes() == before
    assert set(threading.enumerate()) == threads


def test_disabled_runtime_and_empty_registry_no_execution(tmp_path):
    path = tmp_path / "assignments" / "registry.json"
    before = set(threading.enumerate())
    engine = configure(runtime_loop=None, trust_registry_path=str(path))
    assert engine.runtime_loop is None
    assert engine.nodes == {}
    assert engine.assignment_history == []
    # The real routing method must return no assignment when no nodes exist.
    assert engine.assign_task(task_func=lambda: pytest.fail("must not execute")) is None
    assert not path.exists()
    assert set(threading.enumerate()) == before


@pytest.mark.parametrize("key,value", [
    ("min_trust_for_assignment", float("nan")),
    ("min_trust_for_assignment", -0.01),
    ("trial_task_probability", float("inf")),
    ("trial_task_probability", 1.01),
    ("trial_task_probability", True),
])
def test_invalid_configuration_rejected_before_storage(tmp_path, key, value):
    path = tmp_path / "not-created" / "registry.json"
    with pytest.raises(ValueError, match=key):
        configure(runtime_loop=None, trust_registry_path=str(path), **{key: value})
    assert not path.parent.exists()


def test_exact_orchestrator_configuration_block(tmp_path, stopped_runtime):
    # The full orchestrator may have subsequent independent import blockers.
    # Execute only its exact preexisting assignment initialization block, not
    # the entire component setup that can construct execution surfaces.
    source = Path(__file__).resolve().parents[1] / "project_guardian/system_orchestrator.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    blocks = [node for node in ast.walk(tree) if isinstance(node, ast.If)
              and "self.task_assignment_engine is None" in ast.unparse(node.test)
              and "enable_task_assignment_engine" in ast.unparse(node.test)]
    assert len(blocks) == 1
    from project_guardian.task_assignment_engine import configure_task_assignment_engine
    block = compile(ast.Module(body=blocks, type_ignores=[]), str(source), "exec")
    owner = SimpleNamespace(task_assignment_engine=None, runtime_loop=stopped_runtime,
                            config={"enable_task_assignment_engine": False})
    scope = dict(self=owner, storage_root=tmp_path / "state",
                 configure_task_assignment_engine=configure_task_assignment_engine,
                 logger=logging.getLogger(__name__))
    exec(block, scope)
    assert owner.task_assignment_engine is None
    assert not scope["storage_root"].exists()
    owner.config.update(enable_task_assignment_engine=True,
                        task_assignment_min_trust=0.8,
                        task_assignment_trial_probability=0.02)
    exec(block, scope)
    created = owner.task_assignment_engine
    assert type(created) is TaskAssignmentEngine
    assert created.runtime_loop is stopped_runtime
    assert created.trust_registry.storage_path == scope["storage_root"] / "assignment_trust_registry.json"
    assert created.min_trust_for_assignment == 0.8
    assert created.trial_task_probability == 0.02
    assert created.nodes == {} and created.assignment_history == []
    exec(block, scope)
    assert owner.task_assignment_engine is created
