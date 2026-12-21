"""Regression coverage for ambiguous duplicate keys in condensation output."""

from __future__ import annotations

import ast
import builtins
import copy
import importlib.util
import logging
import sys
import types
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace


_ROOT = Path(__file__).parents[1]
_MISSING = object()


def _load_helpers():
    path = _ROOT / "project_guardian" / "memory_condense_helpers.py"
    spec = importlib.util.spec_from_file_location(
        "_condense_duplicate_key_helpers_for_test", path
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
        start = next(index for index in range(0, 6, 2) if f"item-{index}" in task_text)
        self.calls.append(start)
        reply = self._replies[start].pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply, None


def _valid_reply(label):
    return (
        '[{"thought":"'
        + label
        + '","category":"consensus","priority":0.8}]'
    )


def _duplicate_reply(marker="private-marker"):
    return (
        '[{"thought":"original","thought":"'
        + marker
        + '","category":"consensus","priority":0.5}]'
    )


_MALFORMED_DUPLICATE_REPLIES = (
    '[{"thought":"a","thought":"b"}] trailing',
    '```json\n[{"thought":"a","thought":"b"}] trailing\n```',
    '[{"thought":"a","thought":"b"},]',
    '[{"thought":"a","thought":"b"}',
    '[{"thought":"a","thought":"b"}] {"extra":1}',
    '[{"thought":"a","thought":"b"}]x',
    '[{"thought":"a","thought":"b"}]\nnot-json',
)

_NONLIST_DUPLICATE_REPLIES = (
    '{"thought":"a","thought":"b"}',
    '{"nested":{"unknown":1,"unknown":2}}',
)


class CondenseDuplicateJsonKeyTests(unittest.TestCase):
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

    def test_parser_rejects_duplicate_keys_at_any_object_depth(self):
        ambiguous = (
            _duplicate_reply(),
            '[{"thought":"same","thought":"same","category":"c","priority":1}]',
            '[{"thought":"a","tho\\u0075ght":"b","category":"c","priority":1}]',
            '[{"thought":"a","category":"c","priority":1,'
            '"metadata":{"unknown":1,"unknown":2}}]',
        )
        for raw in ambiguous:
            with self.subTest(raw=raw):
                value, error = _HELPERS.parse_condensed_memory_json(raw)
                self.assertIsNone(value)
                self.assertEqual(error, "Ambiguous JSON object")
                self.assertNotIn("thought", error)
                self.assertNotIn("private-marker", error)

    def test_parser_preserves_valid_and_legacy_error_contracts(self):
        raw = (
            '[{"thought":"first","category":"c","priority":1,'
            '"metadata":{"unknown":1}},'
            '{"thought":"second","category":"c","priority":0}]'
        )
        value, error = _HELPERS.parse_condensed_memory_json(raw)
        self.assertIsNone(error)
        self.assertEqual([item["thought"] for item in value], ["first", "second"])

        fenced, error = _HELPERS.parse_condensed_memory_json(f"```json\n{raw}\n```")
        self.assertIsNone(error)
        self.assertEqual(fenced, value)
        self.assertEqual(
            _HELPERS.parse_condensed_memory_json("not json"),
            (None, "JSON parse failed"),
        )
        self.assertEqual(
            _HELPERS.parse_condensed_memory_json('{"thought":"not a list"}'),
            (None, "Response not a list"),
        )
        self.assertEqual(
            _HELPERS.parse_condensed_memory_json(""),
            (None, "empty_reply"),
        )

    def test_parser_defers_duplicate_error_until_syntax_and_list_validation(self):
        for raw in _MALFORMED_DUPLICATE_REPLIES:
            with self.subTest(kind="malformed", raw=raw):
                self.assertEqual(
                    _HELPERS.parse_condensed_memory_json(raw),
                    (None, "JSON parse failed"),
                )

        for raw in _NONLIST_DUPLICATE_REPLIES:
            with self.subTest(kind="nonlist", raw=raw):
                self.assertEqual(
                    _HELPERS.parse_condensed_memory_json(raw),
                    (None, "Response not a list"),
                )

    def test_actual_caller_preserves_ambiguous_chunk_and_valid_neighbors(self):
        result, system, _ = self._run(
            {
                0: [_valid_reply("summary-0")],
                2: [_duplicate_reply()],
                4: [_valid_reply("summary-4")],
            }
        )

        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log],
            ["summary-0", "item-2", "item-3", "summary-4", "item-6", "item-7"],
        )
        self.assertIs(system.guardian.memory.memory_log[1], self.entries[2])
        self.assertIs(system.guardian.memory.memory_log[2], self.entries[3])
        self.assertEqual(system.guardian.memory.save_count, 1)
        self.assertCountEqual(system.calls, [0, 2, 4])

    def test_all_ambiguous_leaves_original_list_unsaved_and_hides_content(self):
        replies = {start: [_duplicate_reply("DO_NOT_LEAK")] for start in (0, 2, 4)}
        with self.assertLogs(__name__, level="WARNING") as captured:
            result, system, original_log = self._run(replies)

        self.assertFalse(result)
        self.assertIs(system.guardian.memory.memory_log, original_log)
        self.assertEqual(system.guardian.memory.memory_log, self.entries)
        self.assertEqual(system.guardian.memory.save_count, 0)
        self.assertCountEqual(system.calls, [0, 2, 4])
        self.assertNotIn("DO_NOT_LEAK", "\n".join(captured.output))

    def test_malformed_json_still_retries_and_stop_still_propagates(self):
        result, system, _ = self._run(
            {
                0: ["not json", _valid_reply("summary-0")],
                2: [_valid_reply("summary-2")],
                4: [_valid_reply("summary-4")],
            }
        )
        self.assertTrue(result)
        self.assertEqual(system.calls.count(0), 2)
        self.assertEqual(system.guardian.memory.save_count, 1)

        stopper = PermissionError("synthetic stop")
        system = _System(
            self.entries,
            {
                0: [stopper],
                2: [_valid_reply("summary-2")],
                4: [_valid_reply("summary-4")],
            },
        )
        original_log = system.guardian.memory.memory_log
        with self.assertRaises(PermissionError):
            system.condense_memory_with_ai(
                memory_threshold=2,
                chunk_size=2,
                max_to_condense=6,
                max_workers=1,
            )
        self.assertIs(system.guardian.memory.memory_log, original_log)
        self.assertEqual(system.guardian.memory.save_count, 0)

    def test_malformed_duplicate_json_retries_for_each_chunk_serial_and_parallel(self):
        for raw in _MALFORMED_DUPLICATE_REPLIES:
            for failed_start in (0, 2, 4):
                for max_workers in (1, 3):
                    with self.subTest(
                        raw=raw,
                        failed_start=failed_start,
                        max_workers=max_workers,
                    ):
                        replies = {
                            start: (
                                [raw, _valid_reply(f"summary-{start}")]
                                if start == failed_start
                                else [_valid_reply(f"summary-{start}")]
                            )
                            for start in (0, 2, 4)
                        }
                        result, system, _ = self._run(
                            replies,
                            max_workers=max_workers,
                        )

                        self.assertTrue(result)
                        self.assertEqual(system.calls.count(failed_start), 2)
                        self.assertEqual(system.guardian.memory.save_count, 1)
                        self.assertEqual(
                            [
                                entry["thought"]
                                for entry in system.guardian.memory.memory_log
                            ],
                            [
                                "summary-0",
                                "summary-2",
                                "summary-4",
                                "item-6",
                                "item-7",
                            ],
                        )

    def test_actual_caller_does_not_disturb_import_sentinels(self):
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
                with self.subTest(
                    package=package_state,
                    helper=helper_state,
                    attribute=attribute_state,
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

                    result, _, _ = self._run(
                        {
                            0: [_valid_reply("summary-0")],
                            2: [_valid_reply("summary-2")],
                            4: [_valid_reply("summary-4")],
                        }
                    )
                    self.assertTrue(result)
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
                            self.assertIs(package.memory_condense_helpers, attribute)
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
