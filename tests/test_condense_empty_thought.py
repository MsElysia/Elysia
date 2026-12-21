"""Regression coverage for unusable model condensation text."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import unittest


_ROOT = Path(__file__).parents[1]
_SUPPORT_PATH = _ROOT / "tests" / "test_condense_nonfinite_priority.py"
_SPEC = importlib.util.spec_from_file_location(
    "_condense_empty_thought_support",
    _SUPPORT_PATH,
)
if _SPEC is None or _SPEC.loader is None:
    raise ImportError("unable to load condensation caller test support")
_SUPPORT = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SUPPORT)

_MISSING = object()
_INVALID_ITEMS = (
    ("empty-object", {}),
    ("metadata-only", {"metadata": {"private": "DO_NOT_LEAK_METADATA"}}),
    ("empty-thought", {"thought": ""}),
    ("whitespace-thought", {"thought": "   \t"}),
)
_UNUSABLE_VALUES = (
    ("absent", _MISSING),
    ("null", None),
    ("empty-string", ""),
    ("ascii-whitespace", " \t\r\n"),
    ("unicode-whitespace", "\u2003\u2009"),
    ("false", False),
    ("integer-zero", 0),
    ("float-zero", 0.0),
    ("empty-list", []),
    ("empty-object", {}),
)
_USABLE_VALUES = (
    ("text", "meaningful"),
    ("literal-zero", "0"),
    ("literal-false", "False"),
    ("true", True),
    ("integer", 7),
    ("float", 0.25),
    ("list", [1]),
    ("object", {"key": "value"}),
)


def _reply(items):
    return json.dumps(items, separators=(",", ":"))


def _valid_item(label, priority=0.8, **extra):
    item = {
        "thought": label,
        "category": "consensus",
        "priority": priority,
    }
    item.update(extra)
    return item


def _summary_item(thought, content, *, private=False):
    item = {}
    if thought is not _MISSING:
        item["thought"] = thought
    if content is not _MISSING:
        item["content"] = content
    if private:
        item["metadata"] = {"secret": "DO_NOT_LEAK_SUMMARY"}
    return item


class CondenseEmptyThoughtTests(unittest.TestCase):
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
        system = _SUPPORT._System(self.entries, replies)
        original_log = system.guardian.memory.memory_log
        result = system.condense_memory_with_ai(
            memory_threshold=2,
            chunk_size=2,
            max_to_condense=6,
            max_workers=max_workers,
        )
        return result, system, original_log

    def assert_original_chunk(self, actual, start):
        self.assertIs(actual[start], self.entries[start])
        self.assertIs(actual[start + 1], self.entries[start + 1])

    def test_public_parser_contract_is_unchanged(self):
        for label, item in _INVALID_ITEMS:
            with self.subTest(label=label):
                value, error = _SUPPORT._HELPERS.parse_condensed_memory_json(
                    _reply([item])
                )
                self.assertIsNone(error)
                self.assertEqual(value, [item])

    def test_actual_caller_preserves_each_unusable_chunk_in_any_item_order(self):
        for label, item in _INVALID_ITEMS:
            for invalid_first in (False, True):
                same_chunk = [item, _valid_item("same-chunk-valid")]
                if not invalid_first:
                    same_chunk.reverse()
                for failed_start in (0, 2, 4):
                    for max_workers in (1, 3):
                        with self.subTest(
                            label=label,
                            invalid_first=invalid_first,
                            failed_start=failed_start,
                            max_workers=max_workers,
                        ):
                            replies = {
                                start: [
                                    _reply(same_chunk)
                                    if start == failed_start
                                    else _reply([_valid_item(f"summary-{start}")])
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

    def test_all_unusable_chunks_leave_exact_original_list_unsaved_and_private(self):
        for label, item in _INVALID_ITEMS:
            for max_workers in (1, 3):
                with self.subTest(label=label, max_workers=max_workers):
                    replies = {
                        start: [_reply([item])] for start in (0, 2, 4)
                    }
                    with self.assertLogs(
                        _SUPPORT.__name__,
                        level="WARNING",
                    ) as captured:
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
                    self.assertIn("Invalid condensed memory text", joined)
                    self.assertNotIn("DO_NOT_LEAK_METADATA", joined)

    def test_every_unusable_pair_preserves_mixed_chunk_in_both_item_orders(self):
        for thought_label, thought in _UNUSABLE_VALUES:
            for content_label, content in _UNUSABLE_VALUES:
                invalid = _summary_item(thought, content)
                for invalid_first in (False, True):
                    same_chunk = [invalid, _valid_item("same-chunk-valid")]
                    if not invalid_first:
                        same_chunk.reverse()
                    for failed_start in (0, 2, 4):
                        for max_workers in (1, 3):
                            with self.subTest(
                                thought=thought_label,
                                content=content_label,
                                invalid_first=invalid_first,
                                failed_start=failed_start,
                                max_workers=max_workers,
                            ):
                                replies = {
                                    start: [
                                        _reply(same_chunk)
                                        if start == failed_start
                                        else _reply(
                                            [_valid_item(f"summary-{start}")]
                                        )
                                    ]
                                    for start in (0, 2, 4)
                                }
                                result, system, _ = self._run(
                                    replies,
                                    max_workers=max_workers,
                                )

                                self.assertTrue(result)
                                actual = system.guardian.memory.memory_log
                                expected = []
                                for start in (0, 2, 4):
                                    if start == failed_start:
                                        expected.extend(
                                            [f"item-{start}", f"item-{start + 1}"]
                                        )
                                    else:
                                        expected.append(f"summary-{start}")
                                expected.extend(["item-6", "item-7"])
                                self.assertEqual(
                                    [entry["thought"] for entry in actual],
                                    expected,
                                )
                                original_position = failed_start // 2
                                self.assertIs(
                                    actual[original_position],
                                    self.entries[failed_start],
                                )
                                self.assertIs(
                                    actual[original_position + 1],
                                    self.entries[failed_start + 1],
                                )
                                self.assertEqual(
                                    system.calls.count(failed_start),
                                    1,
                                )
                                self.assertCountEqual(system.calls, [0, 2, 4])
                                self.assertEqual(
                                    system.guardian.memory.save_count,
                                    1,
                                )

    def test_every_unusable_pair_leaves_all_invalid_log_unsaved_and_private(self):
        for thought_label, thought in _UNUSABLE_VALUES:
            for content_label, content in _UNUSABLE_VALUES:
                for max_workers in (1, 3):
                    with self.subTest(
                        thought=thought_label,
                        content=content_label,
                        max_workers=max_workers,
                    ):
                        invalid = _summary_item(
                            thought,
                            content,
                            private=True,
                        )
                        replies = {
                            start: [_reply([invalid])] for start in (0, 2, 4)
                        }
                        with self.assertLogs(
                            _SUPPORT.__name__,
                            level="WARNING",
                        ) as captured:
                            result, system, original_log = self._run(
                                replies,
                                max_workers=max_workers,
                            )

                        self.assertFalse(result)
                        self.assertIs(
                            system.guardian.memory.memory_log,
                            original_log,
                        )
                        self.assertEqual(
                            system.guardian.memory.memory_log,
                            self.entries,
                        )
                        self.assertEqual(system.guardian.memory.save_count, 0)
                        self.assertCountEqual(system.calls, [0, 2, 4])
                        joined = "\n".join(captured.output)
                        self.assertIn("Invalid condensed memory text", joined)
                        self.assertNotIn("DO_NOT_LEAK_SUMMARY", joined)

    def test_usable_thought_precedence_and_content_fallback_for_all_types(self):
        cases = []
        for thought_label, thought in _USABLE_VALUES:
            for content_label, content in _UNUSABLE_VALUES + _USABLE_VALUES:
                cases.append(
                    (
                        f"thought-{thought_label}-content-{content_label}",
                        thought,
                        content,
                        str(thought),
                    )
                )
        for thought_label, thought in _UNUSABLE_VALUES:
            for content_label, content in _USABLE_VALUES:
                cases.append(
                    (
                        f"thought-{thought_label}-content-{content_label}",
                        thought,
                        content,
                        str(content),
                    )
                )

        for label, thought, content, expected in cases:
            with self.subTest(label=label):
                item = _summary_item(thought, content)
                item["priority"] = 0.5
                result, system, _ = self._run(
                    {
                        0: [_reply([item])],
                        2: [_reply([_valid_item("summary-2")])],
                        4: [_reply([_valid_item("summary-4")])],
                    }
                )
                self.assertTrue(result)
                self.assertEqual(
                    system.guardian.memory.memory_log[0]["thought"],
                    expected,
                )
                self.assertEqual(system.calls.count(0), 1)
                self.assertEqual(system.guardian.memory.save_count, 1)

    def test_blank_thought_uses_valid_legacy_content_fallback(self):
        fallback_items = [
            {"content": "missing-thought fallback", "priority": 0.2},
            {"thought": "", "content": "empty fallback", "priority": "0.4"},
            {"thought": "  ", "content": "space fallback"},
        ]
        result, system, _ = self._run(
            {
                0: [_reply(fallback_items)],
                2: [_reply([_valid_item("summary-2")])],
                4: [_reply([_valid_item("summary-4")])],
            }
        )

        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log],
            [
                "missing-thought fallback",
                "empty fallback",
                "space fallback",
                "summary-2",
                "summary-4",
                "item-6",
                "item-7",
            ],
        )
        self.assertEqual(
            [entry["priority"] for entry in system.guardian.memory.memory_log[:3]],
            [0.2, 0.4, 0.5],
        )
        self.assertEqual(system.guardian.memory.save_count, 1)

    def test_valid_thought_preserves_metadata_and_priority_behavior(self):
        items = [
            _valid_item("finite", 0.25, metadata={"source": "model"}),
            _valid_item("string", "0.75"),
            _valid_item("high", 1.5),
            _valid_item("low", -0.5),
            _valid_item("bool", True),
            {"thought": "default"},
        ]
        result, system, _ = self._run(
            {
                0: [_reply(items)],
                2: [_reply([_valid_item("summary-2")])],
                4: [_reply([_valid_item("summary-4")])],
            }
        )

        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log[:6]],
            ["finite", "string", "high", "low", "bool", "default"],
        )
        self.assertEqual(
            [entry["priority"] for entry in system.guardian.memory.memory_log[:6]],
            [0.25, 0.75, 1.0, 0.0, 1.0, 0.5],
        )

    def test_unrelated_nonstring_and_nonobject_handling_is_unchanged(self):
        items = [
            "ignored",
            {"thought": 123, "priority": 0.3},
            {"content": 456, "priority": 0.4},
        ]
        result, system, _ = self._run(
            {
                0: [_reply(items)],
                2: [_reply([_valid_item("summary-2")])],
                4: [_reply([_valid_item("summary-4")])],
            }
        )

        self.assertTrue(result)
        self.assertEqual(
            [entry["thought"] for entry in system.guardian.memory.memory_log[:2]],
            ["123", "456"],
        )


if __name__ == "__main__":
    unittest.main()
