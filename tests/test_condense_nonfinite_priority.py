"""Regression coverage for nonfinite memory-condensation priorities."""

from __future__ import annotations

import ast
import builtins
import copy
import importlib.util
import logging
import math
import sys
import types
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace


_ROOT = Path(__file__).parents[1]
_MISSING = object()
_INVALID_PRIORITIES = (
    "NaN",
    "Infinity",
    "-Infinity",
    "1e999",
    "-1e999",
    '"NaN"',
    '" inf "',
    '"-INF"',
)
_HUGE_PRIORITIES = (
    "9" * 400,
    "-" + ("9" * 400),
)


def _load_helpers():
    path = _ROOT / "project_guardian" / "memory_condense_helpers.py"
    spec = importlib.util.spec_from_file_location(
        "_condense_nonfinite_helpers_for_test", path
    )
    if spec is None or spec.loader is None:
        raise ImportError("unable to load condensation helpers")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HELPERS = _load_helpers()


def _load_condense_method():
    """Compile the production method and intercept only its helper import."""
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
        start = next(index for index in (0, 2, 4, 5) if f"item-{index}" in task_text)
        self.calls.append(start)
        reply = self._replies[start].pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply, None


def _valid_reply(label, priority="0.8"):
    return (
        '[{"thought":"'
        + label
        + '","category":"consensus","priority":'
        + priority
        + "}]"
    )


def _invalid_reply(priority, invalid_item=0):
    items = [
        '{"thought":"first","category":"consensus","priority":0.4}',
        '{"thought":"second","category":"consensus","priority":0.6}',
    ]
    label = "first" if invalid_item == 0 else "second"
    items[invalid_item] = (
        '{"thought":"'
        + label
        + '","category":"consensus","priority":'
        + priority
        + "}"
    )
    return "[" + ",".join(items) + "]"


class CondenseNonfinitePriorityTests(unittest.TestCase):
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

    def _run_finite_fixture(self, replies):
        system = _System(self.entries, replies)
        result = system.condense_memory_with_ai(
            memory_threshold=2,
            chunk_size=5,
            max_to_condense=6,
            max_workers=1,
        )
        return result, system

    def test_parser_rejects_all_nonfinite_priority_forms_generically(self):
        for priority in _INVALID_PRIORITIES:
            with self.subTest(priority=priority):
                value, error = _HELPERS.parse_condensed_memory_json(
                    _invalid_reply(priority)
                )
                self.assertIsNone(value)
                self.assertEqual(error, "Invalid priority value")
                self.assertNotIn(priority.strip('" '), error)

    def test_parser_preserves_syntax_list_duplicate_and_conversion_precedence(self):
        cases = (
            (
                '[{"thought":"x","category":"c","priority":NaN}] trailing',
                "JSON parse failed",
            ),
            (
                '{"thought":"x","priority":NaN}',
                "Response not a list",
            ),
            (
                '[{"thought":"x","thought":"y","priority":NaN}]',
                "Ambiguous JSON object",
            ),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(
                    _HELPERS.parse_condensed_memory_json(raw),
                    (None, expected),
                )

        nonnumeric = '[{"thought":"x","category":"c","priority":"high"}]'
        value, error = _HELPERS.parse_condensed_memory_json(nonnumeric)
        self.assertIsNone(error)
        self.assertEqual(value[0]["priority"], "high")

        nested = (
            '[{"thought":"x","category":"c","priority":0.5,'
            '"metadata":{"priority":NaN}}]'
        )
        value, error = _HELPERS.parse_condensed_memory_json(nested)
        self.assertIsNone(error)
        self.assertTrue(math.isnan(value[0]["metadata"]["priority"]))

    def test_parser_preserves_unconvertible_huge_integer_contract(self):
        for priority in _HUGE_PRIORITIES:
            with self.subTest(priority_sign=priority[0]):
                raw = _invalid_reply(priority)
                value, error = _HELPERS.parse_condensed_memory_json(raw)
                self.assertIsNone(error)
                self.assertEqual(value[0]["priority"], int(priority))

                mixed_finite = (
                    '[{"thought":"finite","category":"c","priority":0.25},'
                    + raw[1:]
                )
                value, error = _HELPERS.parse_condensed_memory_json(mixed_finite)
                self.assertIsNone(error)
                self.assertEqual(value[0]["priority"], 0.25)
                self.assertEqual(value[1]["priority"], int(priority))

    def test_parser_rejects_nonfinite_regardless_of_unconvertible_item_order(self):
        for priority in _HUGE_PRIORITIES:
            huge = (
                '{"thought":"huge","category":"c","priority":'
                + priority
                + "}"
            )
            nonfinite = '{"thought":"bad","category":"c","priority":NaN}'
            for items in ((huge, nonfinite), (nonfinite, huge)):
                with self.subTest(priority_sign=priority[0], order=items[0][:25]):
                    value, error = _HELPERS.parse_condensed_memory_json(
                        "[" + ",".join(items) + "]"
                    )
                    self.assertIsNone(value)
                    self.assertEqual(error, "Invalid priority value")

    def test_actual_caller_preserves_each_invalid_chunk_serial_and_parallel(self):
        for priority in _INVALID_PRIORITIES:
            for failed_start in (0, 2, 4):
                for invalid_item in (0, 1):
                    for max_workers in (1, 3):
                        with self.subTest(
                            priority=priority,
                            failed_start=failed_start,
                            invalid_item=invalid_item,
                            max_workers=max_workers,
                        ):
                            replies = {
                                start: [
                                    _invalid_reply(priority, invalid_item)
                                    if start == failed_start
                                    else _valid_reply(f"summary-{start}")
                                ]
                                for start in (0, 2, 4)
                            }
                            result, system, _ = self._run(
                                replies,
                                max_workers=max_workers,
                            )

                            expected = []
                            for start in (0, 2, 4):
                                if start == failed_start:
                                    expected.extend(
                                        [f"item-{start}", f"item-{start + 1}"]
                                    )
                                else:
                                    expected.append(f"summary-{start}")
                            expected.extend(["item-6", "item-7"])

                            self.assertTrue(result)
                            self.assertEqual(
                                [
                                    entry["thought"]
                                    for entry in system.guardian.memory.memory_log
                                ],
                                expected,
                            )
                            self.assertEqual(system.calls.count(failed_start), 1)
                            self.assertCountEqual(system.calls, [0, 2, 4])
                            self.assertEqual(system.guardian.memory.save_count, 1)

    def test_all_invalid_leaves_original_list_unsaved_and_hides_content(self):
        for priority in _INVALID_PRIORITIES:
            for max_workers in (1, 3):
                with self.subTest(priority=priority, max_workers=max_workers):
                    replies = {
                        start: [_invalid_reply(priority)] for start in (0, 2, 4)
                    }
                    with self.assertLogs(__name__, level="WARNING") as captured:
                        result, system, original_log = self._run(
                            replies,
                            max_workers=max_workers,
                        )

                    self.assertFalse(result)
                    self.assertIs(system.guardian.memory.memory_log, original_log)
                    self.assertEqual(system.guardian.memory.memory_log, self.entries)
                    self.assertEqual(system.guardian.memory.save_count, 0)
                    self.assertCountEqual(system.calls, [0, 2, 4])
                    joined = "\n".join(captured.output)
                    self.assertIn("Invalid priority value", joined)
                    self.assertNotIn("first", joined)
                    self.assertNotIn("second", joined)

    def test_finite_numeric_string_default_and_clamp_behavior_is_unchanged(self):
        finite = (
            '[{"thought":"quarter","category":"c","priority":0.25},'
            '{"thought":"string","category":"c","priority":"0.75"},'
            '{"thought":"high","category":"c","priority":1.5},'
            '{"thought":"low","category":"c","priority":-0.5},'
            '{"thought":"default","category":"c"}]'
        )
        result, system = self._run_finite_fixture(
            {
                0: [finite],
                5: [_valid_reply("summary-5")],
            }
        )

        self.assertTrue(result)
        self.assertEqual(
            [entry["priority"] for entry in system.guardian.memory.memory_log[:5]],
            [0.25, 0.75, 1.0, 0.0, 0.5],
        )
        self.assertEqual(system.guardian.memory.save_count, 1)

    def test_nonnumeric_priority_keeps_existing_no_retry_failure_path(self):
        result, system, _ = self._run(
            {
                0: ['[{"thought":"bad","category":"c","priority":"high"}]'],
                2: [_valid_reply("summary-2")],
                4: [_valid_reply("summary-4")],
            }
        )

        self.assertTrue(result)
        self.assertEqual(system.calls.count(0), 1)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log],
            ["item-0", "item-1", "summary-2", "summary-4", "item-6", "item-7"],
        )
        self.assertEqual(system.guardian.memory.save_count, 1)

    def test_huge_integer_keeps_existing_no_retry_caller_failure_path(self):
        for priority in _HUGE_PRIORITIES:
            for failed_start in (0, 2, 4):
                for invalid_item in (0, 1):
                    for max_workers in (1, 3):
                        with self.subTest(
                            priority_sign=priority[0],
                            failed_start=failed_start,
                            invalid_item=invalid_item,
                            max_workers=max_workers,
                        ):
                            replies = {
                                start: [
                                    _invalid_reply(priority, invalid_item)
                                    if start == failed_start
                                    else _valid_reply(f"summary-{start}")
                                ]
                                for start in (0, 2, 4)
                            }
                            result, system, _ = self._run(
                                replies,
                                max_workers=max_workers,
                            )

                            expected = []
                            for start in (0, 2, 4):
                                if start == failed_start:
                                    expected.extend(
                                        [f"item-{start}", f"item-{start + 1}"]
                                    )
                                else:
                                    expected.append(f"summary-{start}")
                            expected.extend(["item-6", "item-7"])

                            self.assertTrue(result)
                            self.assertEqual(
                                [
                                    entry["thought"]
                                    for entry in system.guardian.memory.memory_log
                                ],
                                expected,
                            )
                            self.assertEqual(system.calls.count(failed_start), 1)
                            self.assertCountEqual(system.calls, [0, 2, 4])
                            self.assertEqual(system.guardian.memory.save_count, 1)

    def test_actual_caller_rejects_nonfinite_beside_huge_integer_in_any_order(self):
        for priority in _HUGE_PRIORITIES:
            huge = (
                '{"thought":"private-huge","category":"c","priority":'
                + priority
                + "}"
            )
            nonfinite = (
                '{"thought":"private-nonfinite","category":"c","priority":NaN}'
            )
            for reversed_order in (False, True):
                items = (nonfinite, huge) if reversed_order else (huge, nonfinite)
                invalid = "[" + ",".join(items) + "]"
                for failed_start in (0, 2, 4):
                    for max_workers in (1, 3):
                        with self.subTest(
                            priority_sign=priority[0],
                            reversed_order=reversed_order,
                            failed_start=failed_start,
                            max_workers=max_workers,
                        ):
                            replies = {
                                start: [
                                    invalid
                                    if start == failed_start
                                    else _valid_reply(f"summary-{start}")
                                ]
                                for start in (0, 2, 4)
                            }
                            result, system, _ = self._run(
                                replies,
                                max_workers=max_workers,
                            )

                            expected = []
                            for start in (0, 2, 4):
                                if start == failed_start:
                                    expected.extend(
                                        [f"item-{start}", f"item-{start + 1}"]
                                    )
                                else:
                                    expected.append(f"summary-{start}")
                            expected.extend(["item-6", "item-7"])

                            self.assertTrue(result)
                            self.assertEqual(
                                [
                                    entry["thought"]
                                    for entry in system.guardian.memory.memory_log
                                ],
                                expected,
                            )
                            self.assertEqual(system.calls.count(failed_start), 1)
                            self.assertEqual(system.guardian.memory.save_count, 1)

    def test_all_huge_integer_chunks_leave_original_list_unsaved(self):
        for priority in _HUGE_PRIORITIES:
            for max_workers in (1, 3):
                with self.subTest(
                    priority_sign=priority[0],
                    max_workers=max_workers,
                ):
                    replies = {
                        start: [_invalid_reply(priority)] for start in (0, 2, 4)
                    }
                    result, system, original_log = self._run(
                        replies,
                        max_workers=max_workers,
                    )

                    self.assertFalse(result)
                    self.assertIs(system.guardian.memory.memory_log, original_log)
                    self.assertEqual(system.guardian.memory.memory_log, self.entries)
                    self.assertEqual(system.guardian.memory.save_count, 0)
                    self.assertCountEqual(system.calls, [0, 2, 4])

    def test_all_mixed_huge_nonfinite_chunks_are_private_and_unsaved(self):
        for priority in _HUGE_PRIORITIES:
            huge = (
                '{"thought":"private-huge","category":"c","priority":'
                + priority
                + "}"
            )
            nonfinite = (
                '{"thought":"private-nonfinite","category":"c","priority":NaN}'
            )
            for reversed_order in (False, True):
                items = (nonfinite, huge) if reversed_order else (huge, nonfinite)
                invalid = "[" + ",".join(items) + "]"
                for max_workers in (1, 3):
                    with self.subTest(
                        priority_sign=priority[0],
                        reversed_order=reversed_order,
                        max_workers=max_workers,
                    ):
                        replies = {start: [invalid] for start in (0, 2, 4)}
                        with self.assertLogs(__name__, level="WARNING") as captured:
                            result, system, original_log = self._run(
                                replies,
                                max_workers=max_workers,
                            )

                        self.assertFalse(result)
                        self.assertIs(system.guardian.memory.memory_log, original_log)
                        self.assertEqual(system.guardian.memory.memory_log, self.entries)
                        self.assertEqual(system.guardian.memory.save_count, 0)
                        self.assertCountEqual(system.calls, [0, 2, 4])
                        joined = "\n".join(captured.output)
                        self.assertIn("Invalid priority value", joined)
                        self.assertNotIn("private-huge", joined)
                        self.assertNotIn("private-nonfinite", joined)

    def test_malformed_nonfinite_retries_but_duplicate_nonfinite_does_not(self):
        malformed = '[{"thought":"bad","category":"c","priority":NaN}] trailing'
        result, system, _ = self._run(
            {
                0: [malformed, _valid_reply("summary-0")],
                2: [_valid_reply("summary-2")],
                4: [_valid_reply("summary-4")],
            }
        )
        self.assertTrue(result)
        self.assertEqual(system.calls.count(0), 2)

        duplicate = (
            '[{"thought":"first","thought":"second",'
            '"category":"c","priority":NaN}]'
        )
        result, system, _ = self._run(
            {
                0: [duplicate],
                2: [_valid_reply("summary-2")],
                4: [_valid_reply("summary-4")],
            }
        )
        self.assertTrue(result)
        self.assertEqual(system.calls.count(0), 1)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log[:4]],
            ["item-0", "item-1", "summary-2", "summary-4"],
        )

    def test_parser_state_is_local_under_concurrency(self):
        valid = _valid_reply("valid", "0.5")
        invalid = _invalid_reply("NaN")

        def parse(index):
            raw = invalid if index % 2 else valid
            return index, _HELPERS.parse_condensed_memory_json(raw)

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(parse, range(400)))

        for index, (value, error) in results:
            with self.subTest(index=index):
                if index % 2:
                    self.assertIsNone(value)
                    self.assertEqual(error, "Invalid priority value")
                else:
                    self.assertIsNone(error)
                    self.assertEqual(value[0]["thought"], "valid")

    def test_actual_caller_does_not_disturb_import_sentinels_on_success_or_error(self):
        package_name = "project_guardian"
        helper_name = f"{package_name}.memory_condense_helpers"
        outer_package = sys.modules.get(package_name, _MISSING)
        outer_helper = sys.modules.get(helper_name, _MISSING)
        try:
            for package_state, helper_state, attribute_state in (
                ("absent", "absent", "unavailable"),
                ("none", "none", "unavailable"),
                ("module", "absent", "absent"),
                ("module", "none", "none"),
                ("module", "module", "object"),
            ):
                for invalid in (False, True):
                    with self.subTest(
                        package=package_state,
                        helper=helper_state,
                        attribute=attribute_state,
                        invalid=invalid,
                    ):
                        if package_state == "absent":
                            sys.modules.pop(package_name, None)
                            package = _MISSING
                        elif package_state == "none":
                            sys.modules[package_name] = None
                            package = None
                        else:
                            package = types.ModuleType(package_name)
                            package.__path__ = []
                            if attribute_state == "none":
                                package.memory_condense_helpers = None
                            elif attribute_state == "object":
                                package.memory_condense_helpers = object()
                            sys.modules[package_name] = package

                        if helper_state == "absent":
                            sys.modules.pop(helper_name, None)
                            helper = _MISSING
                        elif helper_state == "none":
                            sys.modules[helper_name] = None
                            helper = None
                        else:
                            helper = types.ModuleType(helper_name)
                            sys.modules[helper_name] = helper

                        package_present = package_name in sys.modules
                        helper_present = helper_name in sys.modules
                        had_attribute = isinstance(package, types.ModuleType) and hasattr(
                            package, "memory_condense_helpers"
                        )
                        attribute = (
                            package.memory_condense_helpers if had_attribute else _MISSING
                        )

                        reply = _invalid_reply("NaN") if invalid else _valid_reply("ok")
                        result, _, _ = self._run(
                            {start: [reply] for start in (0, 2, 4)}
                        )
                        self.assertEqual(result, not invalid)
                        self.assertEqual(package_name in sys.modules, package_present)
                        if package_present:
                            self.assertIs(sys.modules[package_name], package)
                        self.assertEqual(helper_name in sys.modules, helper_present)
                        if helper_present:
                            self.assertIs(sys.modules[helper_name], helper)
                        if isinstance(package, types.ModuleType):
                            self.assertEqual(
                                hasattr(package, "memory_condense_helpers"), had_attribute
                            )
                            if had_attribute:
                                self.assertIs(
                                    package.memory_condense_helpers,
                                    attribute,
                                )
        finally:
            if outer_package is _MISSING:
                sys.modules.pop(package_name, None)
            else:
                sys.modules[package_name] = outer_package
            if outer_helper is _MISSING:
                sys.modules.pop(helper_name, None)
            else:
                sys.modules[helper_name] = outer_helper


if __name__ == "__main__":
    unittest.main()
