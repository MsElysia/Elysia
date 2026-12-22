"""Regression coverage for recoverable JSON decoder failures in condensation."""

from __future__ import annotations

import ast
import builtins
import copy
import importlib.util
import json
import logging
import math
import sys
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


_ROOT = Path(__file__).parents[1]


def _load_helpers():
    path = _ROOT / "project_guardian" / "memory_condense_helpers.py"
    spec = importlib.util.spec_from_file_location(
        "_condense_json_decoder_failure_helpers_for_test", path
    )
    if spec is None or spec.loader is None:
        raise ImportError("unable to load condensation helpers")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HELPERS = _load_helpers()


def _load_condense_method():
    """Compile the real caller while intercepting only its helper import."""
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


def _integer_digit_limit():
    getter = getattr(sys, "get_int_max_str_digits", None)
    return getter() if getter else 0


def _oversized_reply(marker="PRIVATE_OVERSIZED_INTEGER"):
    limit = _integer_digit_limit()
    if not limit:
        raise unittest.SkipTest("runtime has no active integer conversion digit limit")
    return (
        '[{"thought":"'
        + marker
        + '","category":"consensus","priority":9'
        + ("8" * limit)
        + "}]"
    )


def _valid_reply(label):
    return json.dumps(
        [{"thought": label, "category": "consensus", "priority": 0.8}],
        separators=(",", ":"),
    )


class _Memory:
    def __init__(self, entries):
        self.memory_log = list(entries)
        self.save_count = 0

    def _save(self):
        self.save_count += 1


class _System:
    condense_memory_with_ai = _CONDENSE_MEMORY_WITH_AI

    def __init__(self, entries, replies):
        self.guardian = SimpleNamespace(memory=_Memory(entries))
        self._replies = {start: list(values) for start, values in replies.items()}
        self.calls = []

    def _autonomy_llm_completion(self, _messages, **kwargs):
        task_text = kwargs["prompt_extra"]["task_text"]
        start = next(index for index in range(0, 6, 2) if f"item-{index}" in task_text)
        self.calls.append(start)
        outcome = self._replies[start].pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome, None


class CondenseJsonDecoderFailureTests(unittest.TestCase):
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

    def test_oversized_integer_is_generic_parse_failure_without_global_change(self):
        before = _integer_digit_limit()
        if not before:
            self.skipTest("runtime has no active integer conversion digit limit")

        value, error = _HELPERS.parse_condensed_memory_json(_oversized_reply())

        self.assertIsNone(value)
        self.assertEqual(error, "JSON parse failed")
        self.assertEqual(_integer_digit_limit(), before)

    def test_actual_decoder_recursion_is_generic_parse_failure(self):
        depth = max(10000, sys.getrecursionlimit() * 10)
        raw = ("[" * depth) + "0" + ("]" * depth)
        try:
            json.loads(raw)
        except RecursionError:
            pass
        else:
            self.skipTest("runtime decoder did not raise RecursionError at tested depth")

        self.assertEqual(
            _HELPERS.parse_condensed_memory_json(raw),
            (None, "JSON parse failed"),
        )

    def test_unrelated_injected_json_exceptions_still_propagate(self):
        for exception in (
            ValueError("unrelated value failure"),
            RuntimeError("unrelated runtime failure"),
            PermissionError("unrelated permission failure"),
            MemoryError("unrelated memory failure"),
        ):
            with self.subTest(exception=type(exception).__name__):
                with mock.patch.object(_HELPERS.json, "loads", side_effect=exception):
                    with self.assertRaises(type(exception)) as captured:
                        _HELPERS.parse_condensed_memory_json("[]")
                self.assertIs(captured.exception, exception)

    def test_existing_parser_precedence_and_finite_controls_are_unchanged(self):
        valid = '[{"thought":"ok","category":"c","priority":0.25}]'
        value, error = _HELPERS.parse_condensed_memory_json(valid)
        self.assertIsNone(error)
        self.assertEqual(value[0]["priority"], 0.25)

        cases = (
            (valid + " trailing", "JSON parse failed"),
            ('{"thought":"not-list","priority":0.5}', "Response not a list"),
            (
                '[{"thought":"a","thought":"b","priority":NaN}]',
                "Ambiguous JSON object",
            ),
            (
                '[{"thought":"bad","category":"c","priority":NaN}]',
                "Invalid priority value",
            ),
        )
        for raw, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(
                    _HELPERS.parse_condensed_memory_json(raw),
                    (None, expected),
                )

        four_hundred_digits = "9" * 400
        value, error = _HELPERS.parse_condensed_memory_json(
            '[{"thought":"legacy","category":"c","priority":'
            + four_hundred_digits
            + "}]"
        )
        self.assertIsNone(error)
        self.assertEqual(value[0]["priority"], int(four_hundred_digits))
        with self.assertRaises(OverflowError):
            float(value[0]["priority"])
        self.assertTrue(math.isfinite(0.25))

    def test_actual_caller_retries_once_then_succeeds_serial_and_parallel(self):
        invalid = _oversized_reply()
        for failed_start in (0, 2, 4):
            for max_workers in (1, 3):
                with self.subTest(failed_start=failed_start, max_workers=max_workers):
                    replies = {
                        start: (
                            [invalid, _valid_reply(f"summary-{start}")]
                            if start == failed_start
                            else [_valid_reply(f"summary-{start}")]
                        )
                        for start in (0, 2, 4)
                    }
                    result, system, _ = self._run(replies, max_workers=max_workers)

                    self.assertTrue(result)
                    self.assertEqual(system.calls.count(failed_start), 2)
                    self.assertEqual(system.guardian.memory.save_count, 1)
                    self.assertEqual(
                        [entry["thought"] for entry in system.guardian.memory.memory_log],
                        ["summary-0", "summary-2", "summary-4", "item-6", "item-7"],
                    )
                    self.assertIs(system.guardian.memory.memory_log[-2], self.entries[6])
                    self.assertIs(system.guardian.memory.memory_log[-1], self.entries[7])

    def test_repeated_decoder_failure_preserves_chunk_neighbors_and_tail(self):
        invalid = _oversized_reply()
        for failed_start in (0, 2, 4):
            for max_workers in (1, 3):
                with self.subTest(failed_start=failed_start, max_workers=max_workers):
                    replies = {
                        start: (
                            [invalid, invalid]
                            if start == failed_start
                            else [_valid_reply(f"summary-{start}")]
                        )
                        for start in (0, 2, 4)
                    }
                    result, system, _ = self._run(replies, max_workers=max_workers)

                    expected = []
                    for start in (0, 2, 4):
                        if start == failed_start:
                            expected.extend([f"item-{start}", f"item-{start + 1}"])
                        else:
                            expected.append(f"summary-{start}")
                    expected.extend(["item-6", "item-7"])
                    self.assertTrue(result)
                    self.assertEqual(
                        [entry["thought"] for entry in system.guardian.memory.memory_log],
                        expected,
                    )
                    offset = failed_start // 2
                    self.assertIs(system.guardian.memory.memory_log[offset], self.entries[failed_start])
                    self.assertIs(
                        system.guardian.memory.memory_log[offset + 1],
                        self.entries[failed_start + 1],
                    )
                    self.assertEqual(system.calls.count(failed_start), 2)
                    self.assertEqual(system.guardian.memory.save_count, 1)

    def test_all_decoder_failures_leave_original_unsaved_and_logs_private(self):
        invalid = _oversized_reply("DO_NOT_LEAK_PRIVATE_REPLY")
        for max_workers in (1, 3):
            with self.subTest(max_workers=max_workers):
                replies = {start: [invalid, invalid] for start in (0, 2, 4)}
                with self.assertLogs(__name__, level="WARNING") as captured:
                    result, system, original_log = self._run(
                        replies, max_workers=max_workers
                    )

                self.assertFalse(result)
                self.assertIs(system.guardian.memory.memory_log, original_log)
                for actual, expected in zip(
                    system.guardian.memory.memory_log, self.entries
                ):
                    self.assertIs(actual, expected)
                self.assertEqual(system.guardian.memory.save_count, 0)
                self.assertEqual(system.calls.count(0), 2)
                self.assertEqual(system.calls.count(2), 2)
                self.assertEqual(system.calls.count(4), 2)
                logged = "\n".join(captured.output)
                self.assertIn("JSON parse failed", logged)
                self.assertNotIn("DO_NOT_LEAK_PRIVATE_REPLY", logged)
                self.assertNotIn("9999999999", logged)

    def test_permission_and_cancellation_fences_still_propagate(self):
        for exception in (
            PermissionError("synthetic permission fence"),
            CancelledError("synthetic cancellation fence"),
        ):
            with self.subTest(exception=type(exception).__name__):
                replies = {
                    0: [exception],
                    2: [_valid_reply("summary-2")],
                    4: [_valid_reply("summary-4")],
                }
                system = _System(self.entries, replies)
                original_log = system.guardian.memory.memory_log
                with self.assertRaises(type(exception)):
                    system.condense_memory_with_ai(
                        memory_threshold=2,
                        chunk_size=2,
                        max_to_condense=6,
                        max_workers=3,
                    )
                self.assertIs(system.guardian.memory.memory_log, original_log)
                self.assertEqual(system.guardian.memory.save_count, 0)


if __name__ == "__main__":
    unittest.main()
