"""Privacy regression coverage for condensation persistence diagnostics."""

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


_ROOT = Path(__file__).parents[1]
_SAFE_SAVE_WARNING = "[Condense] Save after condensation failed"


def _load_helpers():
    path = _ROOT / "project_guardian" / "memory_condense_helpers.py"
    spec = importlib.util.spec_from_file_location(
        "_condense_save_diagnostic_helpers_for_test", path
    )
    if spec is None or spec.loader is None:
        raise ImportError("unable to load condensation helpers")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HELPERS = _load_helpers()


def _load_condense_method():
    """Compile the production caller while intercepting only its helper import."""
    source_path = _ROOT / "elysia.py"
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
            return _HELPERS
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


_CONDENSE_MEMORY_WITH_AI = _load_condense_method()


class _PrivateStringError(Exception):
    def __str__(self):
        return "PRIVATE_MEMORY_SENTINEL\nC:\\private\\memory.json\nrecord=user-42"


class _Memory:
    def __init__(self, entries, save_error=None):
        self.memory_log = list(entries)
        self.save_count = 0
        self.save_error = save_error

    def _save(self):
        self.save_count += 1
        if self.save_error is not None:
            raise self.save_error


class _System:
    condense_memory_with_ai = _CONDENSE_MEMORY_WITH_AI

    def __init__(self, entries, replies, save_error=None):
        self.guardian = SimpleNamespace(
            memory=_Memory(entries, save_error=save_error)
        )
        self._replies = {start: list(values) for start, values in replies.items()}
        self.calls = []

    def _autonomy_llm_completion(self, _messages, **kwargs):
        task_text = kwargs["prompt_extra"]["task_text"]
        start = next(index for index in range(0, 6, 2) if f"item-{index}" in task_text)
        self.calls.append(start)
        return self._replies[start].pop(0), None


def _reply(*items):
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def _valid_reply(label):
    return _reply(
        {"thought": label, "category": "consensus", "priority": 0.8}
    )


class CondenseSaveDiagnosticTests(unittest.TestCase):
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

    def _run(self, save_error=None, replies=None):
        if replies is None:
            replies = {
                start: [_valid_reply(f"summary-{start}")]
                for start in (0, 2, 4)
            }
        system = _System(self.entries, replies, save_error=save_error)
        original_log = system.guardian.memory.memory_log
        result = system.condense_memory_with_ai(
            memory_threshold=2,
            chunk_size=2,
            max_to_condense=6,
            max_workers=3,
        )
        return result, system, original_log

    def _assert_success_state_is_unchanged(self, result, system, original_log):
        self.assertTrue(result)
        self.assertIsNot(system.guardian.memory.memory_log, original_log)
        self.assertEqual(system.guardian.memory.save_count, 1)
        self.assertCountEqual(system.calls, [0, 2, 4])
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log[:3]],
            ["summary-0", "summary-2", "summary-4"],
        )
        self.assertIs(system.guardian.memory.memory_log[-2], self.entries[6])
        self.assertIs(system.guardian.memory.memory_log[-1], self.entries[7])

    def test_save_failure_warning_is_fixed_and_omits_exception_details(self):
        private_message = (
            "PRIVATE_MEMORY_SENTINEL\n"
            "C:\\private\\memory.json\n"
            "record=user-42"
        )
        errors = (
            RuntimeError(private_message),
            OSError(private_message),
            PermissionError(private_message),
            _PrivateStringError(),
        )
        forbidden = (
            "PRIVATE_MEMORY_SENTINEL",
            "C:\\private\\memory.json",
            "record=user-42",
        )

        for error in errors:
            with self.subTest(error_type=type(error).__name__):
                with self.assertLogs(__name__, level="WARNING") as captured:
                    result, system, original_log = self._run(save_error=error)

                self._assert_success_state_is_unchanged(
                    result, system, original_log
                )
                warnings = [
                    record
                    for record in captured.records
                    if record.levelno >= logging.WARNING
                ]
                self.assertEqual(len(warnings), 1)
                self.assertEqual(warnings[0].getMessage(), _SAFE_SAVE_WARNING)
                formatted = "\n".join(captured.output)
                for value in forbidden:
                    self.assertNotIn(value, formatted)
                self.assertNotIn(str(error), formatted)

    def test_successful_save_emits_no_save_failure_warning(self):
        with self.assertNoLogs(__name__, level="WARNING"):
            result, system, original_log = self._run()
        self._assert_success_state_is_unchanged(result, system, original_log)

    def test_all_invalid_output_does_not_attempt_save(self):
        private_value = " " * 2000 + "PRIVATE_MEMORY_SENTINEL"
        replies = {
            start: [
                _reply(
                    {
                        "thought": private_value,
                        "category": "consensus",
                        "priority": 0.8,
                    }
                )
            ]
            for start in (0, 2, 4)
        }
        with self.assertLogs(__name__, level="WARNING") as captured:
            result, system, original_log = self._run(
                save_error=RuntimeError("must not be raised"), replies=replies
            )

        self.assertFalse(result)
        self.assertIs(system.guardian.memory.memory_log, original_log)
        self.assertEqual(system.guardian.memory.save_count, 0)
        self.assertCountEqual(system.calls, [0, 2, 4])
        formatted = "\n".join(captured.output)
        self.assertIn("Invalid condensed memory text", formatted)
        self.assertNotIn(_SAFE_SAVE_WARNING, formatted)
        self.assertNotIn("PRIVATE_MEMORY_SENTINEL", formatted)


if __name__ == "__main__":
    unittest.main()
