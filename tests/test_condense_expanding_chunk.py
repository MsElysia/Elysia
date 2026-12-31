"""Regression tests for rejecting model output that expands a memory chunk."""

from __future__ import annotations

import ast
import builtins
import copy
import importlib.util
import json
import logging
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).parents[1]


def _load_helpers():
    path = ROOT / "project_guardian" / "memory_condense_helpers.py"
    spec = importlib.util.spec_from_file_location("condense_expanding_helpers", path)
    if spec is None or spec.loader is None:
        raise ImportError("unable to load condensation helpers")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HELPERS = _load_helpers()


def _load_condense_method():
    source_path = ROOT / "elysia.py"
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
    real_import = builtins.__import__

    def isolated_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "project_guardian.memory_condense_helpers":
            return HELPERS
        return real_import(name, globals, locals, fromlist, level)

    isolated_builtins = dict(vars(builtins))
    isolated_builtins["__import__"] = isolated_import
    namespace = {
        "__builtins__": isolated_builtins,
        "ThreadPoolExecutor": ThreadPoolExecutor,
        "as_completed": as_completed,
        "CancelledError": CancelledError,
        "datetime": datetime,
        "logger": logging.getLogger(__name__),
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["condense_memory_with_ai"]


CONDENSE_MEMORY_WITH_AI = _load_condense_method()


def _reply(*thoughts):
    return json.dumps(
        [{"thought": thought, "category": "consensus", "priority": 0.8} for thought in thoughts],
        separators=(",", ":"),
    )


class _Memory:
    def __init__(self, entries):
        self.memory_log = list(entries)
        self.save_count = 0

    def _save(self):
        self.save_count += 1


class _System:
    condense_memory_with_ai = CONDENSE_MEMORY_WITH_AI

    def __init__(self, entries, replies):
        self.guardian = SimpleNamespace(memory=_Memory(entries))
        self.replies = {start: list(values) for start, values in replies.items()}
        self.calls = []

    def _autonomy_llm_completion(self, _messages, **kwargs):
        task_text = kwargs["prompt_extra"]["task_text"]
        start = next(index for index in (0, 2, 4) if f"item-{index}" in task_text)
        self.calls.append(start)
        outcome = self.replies[start].pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome, None


class CondenseExpandingChunkTests(unittest.TestCase):
    def setUp(self):
        self.entries = [
            {
                "time": f"2026-01-01T00:00:0{index}",
                "thought": f"item-{index}",
                "category": "synthetic",
                "priority": 0.5,
            }
            for index in range(8)
        ]

    def _run(self, replies, max_workers=1):
        system = _System(self.entries, replies)
        original_log = system.guardian.memory.memory_log
        result = system.condense_memory_with_ai(
            memory_threshold=2,
            chunk_size=2,
            max_to_condense=6,
            max_workers=max_workers,
        )
        return result, system, original_log

    def test_strict_expansion_is_rejected_without_retry(self):
        for max_workers in (1, 3):
            with self.subTest(max_workers=max_workers):
                replies = {
                    0: [_reply("summary-0a", "summary-0b", "summary-0c")],
                    2: [_reply("summary-2a", "summary-2b")],
                    4: [_reply("summary-4a", "summary-4b")],
                }
                result, system, _ = self._run(replies, max_workers=max_workers)
                self.assertTrue(result)
                self.assertEqual(system.calls.count(0), 1)
                self.assertEqual(
                    [entry["thought"] for entry in system.guardian.memory.memory_log],
                    ["item-0", "item-1", "summary-2a", "summary-2b", "summary-4a", "summary-4b", "item-6", "item-7"],
                )

    def test_ignored_non_dict_items_do_not_trigger_false_expansion(self):
        replies = {
            0: [json.dumps([
                {"thought": "summary-0a", "category": "consensus", "priority": 0.8},
                "ignored non-dict item",
                {"thought": "summary-0b", "category": "consensus", "priority": 0.8},
            ], separators=(",", ":"))],
            2: [_reply("summary-2a", "summary-2b")],
            4: [_reply("summary-4a", "summary-4b")],
        }
        result, system, _ = self._run(replies, max_workers=1)
        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log],
            ["summary-0a", "summary-0b", "summary-2a", "summary-2b", "summary-4a", "summary-4b", "item-6", "item-7"],
        )

    def test_all_expanding_chunks_leave_original_log_and_skip_save(self):
        for max_workers in (1, 3):
            with self.subTest(max_workers=max_workers):
                replies = {start: [_reply(f"{start}-a", f"{start}-b", f"{start}-c")] for start in (0, 2, 4)}
                result, system, original_log = self._run(replies, max_workers=max_workers)
                self.assertFalse(result)
                self.assertIs(system.guardian.memory.memory_log, original_log)
                self.assertEqual(system.guardian.memory.save_count, 0)
                self.assertEqual(system.calls.count(0), 1)
                self.assertEqual(system.calls.count(2), 1)
                self.assertEqual(system.calls.count(4), 1)

    def test_mixed_smaller_expanding_and_failed_chunks_preserve_order(self):
        replies = {
            0: [_reply("expand-a", "expand-b", "expand-c")],
            2: [_reply("smaller")],
            4: [RuntimeError("synthetic failed chunk")],
        }
        result, system, _ = self._run(replies, max_workers=3)
        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log],
            ["item-0", "item-1", "smaller", "item-4", "item-5", "item-6", "item-7"],
        )
        self.assertEqual(system.calls.count(0), 1)
        self.assertEqual(system.guardian.memory.save_count, 1)

    def test_equal_size_output_keeps_legacy_replacement(self):
        replies = {start: [_reply(f"summary-{start}a", f"summary-{start}b")] for start in (0, 2, 4)}
        result, system, _ = self._run(replies, max_workers=1)
        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log],
            ["summary-0a", "summary-0b", "summary-2a", "summary-2b", "summary-4a", "summary-4b", "item-6", "item-7"],
        )
        self.assertEqual(system.guardian.memory.save_count, 1)

    def test_permission_and_cancellation_still_propagate(self):
        for failure in (PermissionError("synthetic permission"), CancelledError()):
            with self.subTest(failure=type(failure).__name__):
                replies = {
                    0: [_reply("summary-0")],
                    2: [failure],
                    4: [_reply("summary-4")],
                }
                with self.assertRaises(type(failure)):
                    self._run(replies, max_workers=3)


if __name__ == "__main__":
    unittest.main()
