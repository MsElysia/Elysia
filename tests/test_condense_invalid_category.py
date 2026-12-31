"""Regression tests for malformed model categories in memory condensation."""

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
    spec = importlib.util.spec_from_file_location("condense_invalid_helpers", path)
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


def _reply(category, thought="summary"):
    return json.dumps(
        [{"thought": thought, "category": category, "priority": 0.8}],
        separators=(",", ":"),
    )


class CondenseInvalidCategoryTests(unittest.TestCase):
    def setUp(self):
        self.entries = [
            {"time": f"2026-01-01T00:00:0{index}", "thought": f"item-{index}", "category": "synthetic", "priority": 0.5}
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

    def test_explicit_non_string_categories_reject_chunk_and_preserve_log(self):
        for category in (["array"], {"object": True}, None, 7, True):
            with self.subTest(category=category):
                replies = {
                    0: [_reply(category, "bad")],
                    2: [_reply("consensus", "good-2")],
                    4: [_reply("consensus", "good-4")],
                }
                result, system, original = self._run(replies, max_workers=3)
                self.assertTrue(result)
                self.assertIsNot(system.guardian.memory.memory_log, original)
                self.assertEqual(
                    [entry["thought"] for entry in system.guardian.memory.memory_log],
                    ["item-0", "item-1", "good-2", "good-4", "item-6", "item-7"],
                )
                self.assertEqual(system.guardian.memory.save_count, 1)

    def test_missing_and_string_categories_remain_valid(self):
        replies = {
            0: [json.dumps([{"thought": "missing"}], separators=(",", ":"))],
            2: [_reply("ordinary", "string")],
            4: [_reply("consensus", "tail")],
        }
        result, system, _ = self._run(replies)
        self.assertTrue(result)
        self.assertEqual(
            [(entry["thought"], entry["category"]) for entry in system.guardian.memory.memory_log],
            [("missing", "consensus"), ("string", "ordinary"), ("tail", "consensus"), ("item-6", "synthetic"), ("item-7", "synthetic")],
        )

    def test_mixed_chunk_is_rejected_while_other_chunks_commit(self):
        replies = {
            0: [json.dumps([{"thought": "valid"}, {"thought": "bad", "category": {"x": 1}}], separators=(",", ":"))],
            2: [_reply("consensus", "good")],
            4: [_reply("consensus", "also-good")],
        }
        result, system, _ = self._run(replies)
        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log],
            ["item-0", "item-1", "good", "also-good", "item-6", "item-7"],
        )


if __name__ == "__main__":
    unittest.main()
