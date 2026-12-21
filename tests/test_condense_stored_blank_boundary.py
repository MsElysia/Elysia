"""Regression coverage for blank text produced at condensation storage bounds."""

from __future__ import annotations

import ast
import builtins
import copy
import importlib.util
import json
import logging
import sys
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace


_ROOT = Path(__file__).parents[1]
_WHITESPACE = (" ", "\t", "\u2003")
_PREFIX_LENGTHS = (1999, 2000, 2001, 2048)


def _load_helpers():
    path = _ROOT / "project_guardian" / "memory_condense_helpers.py"
    spec = importlib.util.spec_from_file_location(
        "_condense_stored_blank_helpers_for_test", path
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
        return self._replies[start].pop(0), None


def _reply(*items):
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def _valid_item(label):
    return {"thought": label, "category": "consensus", "priority": 0.8}


class CondenseStoredBlankBoundaryTests(unittest.TestCase):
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

    def _replies_with_chunk(self, chunk_start, reply):
        return {
            start: [
                reply
                if start == chunk_start
                else _reply(_valid_item(f"summary-{start}"))
            ]
            for start in (0, 2, 4)
        }

    def _assert_failed_chunk_and_tail(self, system, failed_start):
        actual = system.guardian.memory.memory_log
        expected = []
        for start in (0, 2, 4):
            if start == failed_start:
                expected.extend(self.entries[start : start + 2])
            else:
                expected.append(f"summary-{start}")
        expected.extend(self.entries[6:])
        self.assertEqual(len(actual), len(expected))
        for entry, expected_entry in zip(actual, expected):
            if isinstance(expected_entry, dict):
                self.assertIs(entry, expected_entry)
            else:
                self.assertEqual(entry["thought"], expected_entry)
        self.assertTrue(all(entry["thought"].strip() for entry in actual))

    def test_1999_to_2048_prefix_boundary_for_thought_and_content(self):
        for whitespace in _WHITESPACE:
            for prefix_length in _PREFIX_LENGTHS:
                for field in ("thought", "content"):
                    with self.subTest(
                        whitespace=ord(whitespace),
                        prefix_length=prefix_length,
                        field=field,
                    ):
                        value = whitespace * prefix_length + "x"
                        reply = _reply(
                            {field: value, "category": "consensus", "priority": 0.8}
                        )
                        result, system, _ = self._run(self._replies_with_chunk(0, reply))
                        self.assertTrue(result)
                        self.assertEqual(system.guardian.memory.save_count, 1)
                        if prefix_length == 1999:
                            stored = system.guardian.memory.memory_log[0]["thought"]
                            self.assertEqual(stored, value)
                            self.assertEqual(len(stored), 2000)
                            self.assertTrue(stored.strip())
                        else:
                            self._assert_failed_chunk_and_tail(system, 0)

    def test_blank_bounded_item_refuses_whole_chunk_across_order_and_workers(self):
        for whitespace in _WHITESPACE:
            for field in ("thought", "content"):
                invalid = {
                    field: whitespace * 2000 + "DO_NOT_LEAK",
                    "category": "consensus",
                    "priority": 0.8,
                }
                for invalid_item in (0, 1):
                    items = [_valid_item("healthy-inside-rejected-chunk")] * 2
                    items[invalid_item] = invalid
                    reply = _reply(*items)
                    for failed_start in (0, 2, 4):
                        for max_workers in (1, 3):
                            with self.subTest(
                                whitespace=ord(whitespace),
                                field=field,
                                invalid_item=invalid_item,
                                failed_start=failed_start,
                                max_workers=max_workers,
                            ):
                                result, system, _ = self._run(
                                    self._replies_with_chunk(failed_start, reply),
                                    max_workers=max_workers,
                                )
                                self.assertTrue(result)
                                self.assertCountEqual(system.calls, [0, 2, 4])
                                self.assertEqual(system.guardian.memory.save_count, 1)
                                self._assert_failed_chunk_and_tail(system, failed_start)

    def test_all_stored_blank_leaves_exact_original_list_unsaved(self):
        for whitespace in _WHITESPACE:
            for field in ("thought", "content"):
                with self.subTest(whitespace=ord(whitespace), field=field):
                    private_value = whitespace * 2048 + "DO_NOT_LEAK_PRIVATE"
                    replies = {
                        start: [
                            _reply(
                                {
                                    field: private_value,
                                    "category": "consensus",
                                    "priority": 0.8,
                                }
                            )
                        ]
                        for start in (0, 2, 4)
                    }
                    with self.assertLogs(__name__, level="WARNING") as captured:
                        result, system, original_log = self._run(replies, max_workers=3)
                    self.assertFalse(result)
                    self.assertIs(system.guardian.memory.memory_log, original_log)
                    for actual, expected in zip(
                        system.guardian.memory.memory_log, self.entries
                    ):
                        self.assertIs(actual, expected)
                    self.assertEqual(system.guardian.memory.save_count, 0)
                    logged = "\n".join(captured.output)
                    self.assertIn("Invalid condensed memory text", logged)
                    self.assertNotIn("DO_NOT_LEAK_PRIVATE", logged)

    def test_unusable_bounded_thought_falls_back_to_valid_bounded_content(self):
        for whitespace in _WHITESPACE:
            for max_workers in (1, 3):
                with self.subTest(
                    whitespace=ord(whitespace), max_workers=max_workers
                ):
                    fallback = "fallback" + ("z" * 2200)
                    reply = _reply(
                        {
                            "thought": whitespace * 2000 + "hidden",
                            "content": fallback,
                            "category": "consensus",
                            "priority": 0.8,
                        }
                    )
                    result, system, _ = self._run(
                        self._replies_with_chunk(2, reply), max_workers=max_workers
                    )
                    self.assertTrue(result)
                    stored = system.guardian.memory.memory_log[1]["thought"]
                    self.assertEqual(stored, fallback[:2000])
                    self.assertEqual(len(stored), 2000)
                    self.assertTrue(stored.strip())

    def test_unusable_bounded_thought_bounds_nonstring_content_fallback(self):
        for container in (list, dict):
            for payload_length in (2001, 4096):
                payload = "q" * payload_length
                content = [payload] if container is list else {"payload": payload}
                expected_fallback = str(content)[:2000]
                for fallback_index in (0, 1):
                    items = [_valid_item("healthy-inside-chunk") for _ in range(2)]
                    items[fallback_index] = {
                        "thought": " " * 2000 + "hidden",
                        "content": content,
                        "category": "consensus",
                        "priority": 0.8,
                    }
                    reply = _reply(*items)
                    for chunk_start in (0, 2, 4):
                        for max_workers in (1, 3):
                            with self.subTest(
                                container=container.__name__,
                                payload_length=payload_length,
                                fallback_index=fallback_index,
                                chunk_start=chunk_start,
                                max_workers=max_workers,
                            ):
                                result, system, _ = self._run(
                                    self._replies_with_chunk(chunk_start, reply),
                                    max_workers=max_workers,
                                )
                                self.assertTrue(result)
                                self.assertCountEqual(system.calls, [0, 2, 4])
                                self.assertEqual(system.guardian.memory.save_count, 1)
                                chunk_label = f"{chunk_start}-{chunk_start + 2}"
                                stored_chunk = [
                                    entry
                                    for entry in system.guardian.memory.memory_log
                                    if entry.get("metadata", {}).get("chunk")
                                    == chunk_label
                                ]
                                expected = ["healthy-inside-chunk"] * 2
                                expected[fallback_index] = expected_fallback
                                self.assertEqual(
                                    [entry["thought"] for entry in stored_chunk],
                                    expected,
                                )
                                self.assertEqual(
                                    len(stored_chunk[fallback_index]["thought"]),
                                    2000,
                                )
                                self.assertTrue(
                                    stored_chunk[fallback_index]["thought"].strip()
                                )
                                self.assertIs(
                                    system.guardian.memory.memory_log[-2],
                                    self.entries[6],
                                )
                                self.assertIs(
                                    system.guardian.memory.memory_log[-1],
                                    self.entries[7],
                                )

    def test_direct_oversized_nonstring_legacy_admission_is_unchanged(self):
        for field in ("thought", "content"):
            for container in (list, dict):
                for payload_length in (2001, 4096):
                    payload = "q" * payload_length
                    value = [payload] if container is list else {"payload": payload}
                    with self.subTest(
                        field=field,
                        container=container.__name__,
                        payload_length=payload_length,
                    ):
                        reply = _reply(
                            {
                                field: value,
                                "category": "consensus",
                                "priority": 0.8,
                            }
                        )
                        result, system, _ = self._run(
                            self._replies_with_chunk(0, reply)
                        )
                        self.assertTrue(result)
                        stored = system.guardian.memory.memory_log[0]["thought"]
                        self.assertEqual(stored, str(value))
                        self.assertGreater(len(stored), 2000)
                        self.assertEqual(system.guardian.memory.save_count, 1)
                        self.assertIs(
                            system.guardian.memory.memory_log[-2], self.entries[6]
                        )
                        self.assertIs(
                            system.guardian.memory.memory_log[-1], self.entries[7]
                        )

    def test_nonblank_controls_preserve_existing_bounded_text(self):
        controls = (
            " " * 1999 + "x",
            "x" + (" " * 2048),
            "\u2003" * 1999 + "x",
            "x" + ("\u2003" * 2048),
        )
        for field in ("thought", "content"):
            for value in controls:
                with self.subTest(field=field, starts_nonblank=bool(value[:1].strip())):
                    reply = _reply(
                        {field: value, "category": "consensus", "priority": 0.8}
                    )
                    result, system, _ = self._run(self._replies_with_chunk(0, reply))
                    self.assertTrue(result)
                    self.assertEqual(
                        system.guardian.memory.memory_log[0]["thought"], value[:2000]
                    )
                    self.assertTrue(
                        system.guardian.memory.memory_log[0]["thought"].strip()
                    )

    def test_legacy_metadata_only_and_falsey_pair_stringification_is_unchanged(self):
        legacy_items = ({}, {"thought": False, "content": 0})
        for item in legacy_items:
            with self.subTest(item=item):
                reply = _reply(item)
                replies = {start: [reply] for start in (0, 2, 4)}
                result, system, _ = self._run(replies)
                self.assertTrue(result)
                self.assertEqual(
                    [entry["thought"] for entry in system.guardian.memory.memory_log[:3]],
                    [str(item)] * 3,
                )
                self.assertEqual(system.guardian.memory.save_count, 1)

    def test_method_loader_does_not_leak_project_package_state(self):
        names = ("project_guardian", "project_guardian.memory_condense_helpers")
        before = {name: sys.modules.get(name) for name in names}
        loaded = _load_condense_method()
        after = {name: sys.modules.get(name) for name in names}
        self.assertTrue(callable(loaded))
        for name in names:
            self.assertIs(after[name], before[name])


if __name__ == "__main__":
    unittest.main()
