"""Regression coverage for preserving failed memory-condensation chunks."""

from __future__ import annotations

import ast
import copy
from contextlib import contextmanager
import importlib.util
import json
import logging
import sys
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace


def _load_condense_helpers_without_package_side_effects():
    """Load the real helper module without executing project_guardian.__init__."""
    root = Path(__file__).parents[1]
    package_path = root / "project_guardian"
    spec = importlib.util.spec_from_file_location(
        "_condense_helpers_for_test", package_path / "memory_condense_helpers.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return package_path, module


_PACKAGE_PATH, _CONDENSE_HELPERS = _load_condense_helpers_without_package_side_effects()


@contextmanager
def _isolated_condense_helper_import():
    """Temporarily satisfy the production method's local import."""
    package_name = "project_guardian"
    helper_name = f"{package_name}.memory_condense_helpers"
    old_package = sys.modules.get(package_name)
    old_helper = sys.modules.get(helper_name)
    package = types.ModuleType(package_name)
    package.__path__ = [str(_PACKAGE_PATH)]
    sys.modules[package_name] = package
    sys.modules[helper_name] = _CONDENSE_HELPERS
    try:
        yield
    finally:
        if old_package is None:
            sys.modules.pop(package_name, None)
        else:
            sys.modules[package_name] = old_package
        if old_helper is None:
            sys.modules.pop(helper_name, None)
        else:
            sys.modules[helper_name] = old_helper


def _load_condense_method():
    """Compile the production method without importing the full Elysia runtime."""
    source_path = Path(__file__).parents[1] / "elysia.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    method = next(
        node
        for parent in ast.walk(tree)
        if isinstance(parent, ast.ClassDef)
        for node in parent.body
        if isinstance(node, ast.FunctionDef) and node.name == "condense_memory_with_ai"
    )
    module = ast.Module(body=[copy.deepcopy(method)], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {
        "ThreadPoolExecutor": ThreadPoolExecutor,
        "as_completed": as_completed,
        "datetime": datetime,
        "logger": logging.getLogger(__name__),
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["condense_memory_with_ai"]


CONDENSE_MEMORY_WITH_AI = _load_condense_method()


class _Memory:
    def __init__(self, entries):
        self.memory_log = list(entries)
        self.save_count = 0

    def _save(self):
        self.save_count += 1


class _System:
    condense_memory_with_ai = CONDENSE_MEMORY_WITH_AI

    def __init__(self, entries, outcomes, delays=None):
        self.guardian = SimpleNamespace(memory=_Memory(entries))
        self._outcomes = outcomes
        self._delays = delays or {}

    def _autonomy_llm_completion(self, _messages, **kwargs):
        task_text = kwargs["prompt_extra"]["task_text"]
        chunk_start = next(
            index for index in range(0, 6, 2) if f"item-{index}" in task_text
        )
        time.sleep(self._delays.get(chunk_start, 0))
        outcome = self._outcomes[chunk_start]
        if outcome == "fail":
            return "", "synthetic failure"
        if outcome == "empty":
            return "", None
        reply = json.dumps(
            [{"thought": outcome, "category": "consensus", "priority": 0.8}]
        )
        return reply, None


class CondenseFailedTailTests(unittest.TestCase):
    def setUp(self):
        self.entries = [
            {
                "time": f"2026-01-01T00:00:0{i}",
                "thought": f"item-{i}",
                "category": "synthetic",
                "priority": 0.5,
            }
            for i in range(8)
        ]

    def _run(self, outcomes, delays=None):
        system = _System(self.entries, outcomes, delays)
        with _isolated_condense_helper_import():
            result = system.condense_memory_with_ai(
                memory_threshold=2,
                chunk_size=2,
                max_to_condense=6,
                max_workers=3,
            )
        return result, system.guardian.memory

    def assert_originals(self, actual, expected_indexes):
        self.assertEqual(len(actual), len(expected_indexes))
        for entry, index in zip(actual, expected_indexes):
            self.assertIs(entry, self.entries[index])

    def test_preserves_multiple_failed_chunks_after_last_success(self):
        result, memory = self._run({0: "summary-0", 2: "fail", 4: "fail"})

        self.assertTrue(result)
        self.assertEqual(memory.memory_log[0]["thought"], "summary-0")
        self.assert_originals(memory.memory_log[1:], range(2, 8))
        self.assertEqual(memory.save_count, 1)

    def test_preserves_empty_final_reply_and_untouched_suffix(self):
        result, memory = self._run({0: "summary-0", 2: "summary-2", 4: "empty"})

        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in memory.memory_log[:2]],
            ["summary-0", "summary-2"],
        )
        self.assert_originals(memory.memory_log[2:], range(4, 8))

    def test_preserves_leading_interior_and_trailing_failures_out_of_order(self):
        result, memory = self._run(
            {0: "fail", 2: "summary-2", 4: "fail"},
            delays={0: 0.02, 2: 0, 4: 0.01},
        )

        self.assertTrue(result)
        self.assert_originals(memory.memory_log[:2], range(0, 2))
        self.assertEqual(memory.memory_log[2]["thought"], "summary-2")
        self.assert_originals(memory.memory_log[3:], range(4, 8))

    def test_all_fail_leaves_memory_unchanged_and_unsaved(self):
        result, memory = self._run({0: "fail", 2: "empty", 4: "fail"})

        self.assertFalse(result)
        self.assert_originals(memory.memory_log, range(8))
        self.assertEqual(memory.save_count, 0)

    def test_all_success_replaces_each_chunk_and_keeps_suffix(self):
        result, memory = self._run(
            {0: "summary-0", 2: "summary-2", 4: "summary-4"},
            delays={0: 0.02, 2: 0.01, 4: 0},
        )

        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in memory.memory_log[:3]],
            ["summary-0", "summary-2", "summary-4"],
        )
        self.assert_originals(memory.memory_log[3:], range(6, 8))


if __name__ == "__main__":
    unittest.main()
