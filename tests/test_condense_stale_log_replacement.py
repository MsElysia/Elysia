"""Regression tests for stale condensation results after memory reload/clear."""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import logging
import threading
import time
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).parents[1]


def _load_helpers():
    path = ROOT / "project_guardian" / "memory_condense_helpers.py"
    spec = importlib.util.spec_from_file_location("stale_condense_helpers", path)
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
    namespace = {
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
        self._save_file_lock = threading.RLock()
        self.save_count = 0

    def _save(self):
        self.save_count += 1


class _System:
    condense_memory_with_ai = CONDENSE_MEMORY_WITH_AI

    def __init__(self, entries, reply, replacement=None, delay=0.0):
        self.guardian = SimpleNamespace(memory=_Memory(entries))
        self.reply = reply
        self.replacement = replacement
        self.delay = delay
        self.started = threading.Event()

    def _autonomy_llm_completion(self, _messages, **kwargs):
        self.started.set()
        if self.replacement is not None:
            time.sleep(self.delay)
            with self.guardian.memory._save_file_lock:
                self.guardian.memory.memory_log = list(self.replacement)
        return json.dumps(self.reply, separators=(",", ":")), None

    def _run(self, **kwargs):
        return self.condense_memory_with_ai(**kwargs)


def _entries(prefix, count=4):
    return [
        {"thought": f"{prefix}-{i}", "category": "synthetic", "priority": 0.5}
        for i in range(count)
    ]


class CondenseStaleLogReplacementTests(unittest.TestCase):
    def test_base_style_replacement_is_skipped_and_not_saved(self):
        original = _entries("old")
        replacement = _entries("reloaded")
        system = _System(
            original,
            [{"thought": "stale-summary", "category": "consensus", "priority": 0.8}],
            replacement=replacement,
            delay=0.01,
        )
        result = system._run(memory_threshold=1, chunk_size=2, max_to_condense=2, max_workers=1)
        self.assertFalse(result)
        self.assertEqual([x["thought"] for x in system.guardian.memory.memory_log], [x["thought"] for x in replacement])
        self.assertEqual(system.guardian.memory.save_count, 0)

    def test_empty_reload_is_preserved(self):
        system = _System(
            _entries("old"),
            [{"thought": "stale-summary", "category": "consensus", "priority": 0.8}],
            replacement=[],
            delay=0.01,
        )
        result = system._run(memory_threshold=1, chunk_size=2, max_to_condense=2, max_workers=1)
        self.assertFalse(result)
        self.assertEqual(system.guardian.memory.memory_log, [])
        self.assertEqual(system.guardian.memory.save_count, 0)

    def test_unchanged_list_still_reduces_normally(self):
        entries = _entries("old")
        system = _System(
            entries,
            [{"thought": "summary", "category": "consensus", "priority": 0.8}],
        )
        result = system._run(memory_threshold=1, chunk_size=2, max_to_condense=2, max_workers=1)
        self.assertTrue(result)
        self.assertEqual(system.guardian.memory.memory_log[0]["thought"], "summary")
        self.assertEqual(system.guardian.memory.save_count, 1)

    def test_parallel_replacement_skips_stale_publication(self):
        original = _entries("old", 8)
        replacement = _entries("cleared", 1)
        system = _System(
            original,
            [{"thought": "stale-summary", "category": "consensus", "priority": 0.8}],
            replacement=replacement,
            delay=0.01,
        )
        result = system._run(memory_threshold=2, chunk_size=2, max_to_condense=6, max_workers=3)
        self.assertFalse(result)
        self.assertEqual(system.guardian.memory.memory_log, replacement)
        self.assertEqual(system.guardian.memory.save_count, 0)


if __name__ == "__main__":
    unittest.main()
