"""Standalone regressions for whitespace-only memory path aliases."""

from __future__ import annotations

import importlib.util
import logging
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "memory_paths.py"


def _load_memory_paths():
    spec = importlib.util.spec_from_file_location("memory_paths_blank_alias_under_test", MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MemoryPathBlankAliasTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_memory_paths()
        self.module._compat_logged.clear()
        self.root = Path(tempfile.mkdtemp())

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.root)

    def resolve(self, config):
        return self.module.resolve_memory_paths(config, self.root)

    def test_blank_canonical_uses_first_valid_legacy(self):
        out = self.resolve({"memory_filepath": " \t ", "memory_file": "valid.json", "memory_path": "later.json"})
        self.assertEqual(out["memory_filepath"], str((self.root / "valid.json").resolve()))

    def test_blank_canonical_uses_second_valid_legacy(self):
        out = self.resolve({"memory_filepath": "\n", "memory_file": " \t ", "memory_path": "valid.json"})
        self.assertEqual(out["memory_filepath"], str((self.root / "valid.json").resolve()))

    def test_blank_first_legacy_uses_second(self):
        out = self.resolve({"memory_file": "  ", "memory_path": "nested/valid.json"})
        self.assertEqual(out["memory_filepath"], str((self.root / "nested/valid.json").resolve()))

    def test_all_blank_values_use_existing_default(self):
        out = self.resolve({"memory_filepath": " ", "memory_file": "\t", "memory_path": "\n"})
        self.assertEqual(out["memory_filepath"], str((self.root / "guardian_memory.json").resolve()))

    def test_none_empty_whitespace_and_path_inputs(self):
        path = self.root / "explicit.json"
        out = self.resolve({"memory_filepath": None, "memory_file": "", "memory_path": path})
        self.assertEqual(out["memory_filepath"], str(path.resolve()))

    def test_padded_valid_path_is_trimmed(self):
        out = self.resolve({"memory_filepath": "  padded.json  "})
        self.assertEqual(out["memory_filepath"], str((self.root / "padded.json").resolve()))

    def test_canonical_conflict_still_wins_and_vector_override_preserved(self):
        out = self.resolve({
            "memory_filepath": " canonical.json ",
            "memory_file": "legacy.json",
            "vector_memory_config": {
                "index_path": "custom.faiss",
                "metadata_path": "custom.json",
                "metric": "cosine",
            },
        })
        self.assertEqual(out["memory_filepath"], str((self.root / "canonical.json").resolve()))
        self.assertEqual(out["vector_memory_config"], {
            "index_path": "custom.faiss",
            "metadata_path": "custom.json",
            "metric": "cosine",
        })

    def test_wrapper_parity(self):
        config = {"memory_path": "valid.json"}
        self.assertEqual(self.module.get_memory_file_path(config, self.root), self.resolve(config)["memory_filepath"])

    def test_diagnostics_do_not_include_sentinel_values(self):
        handler = logging.Handler()
        messages = []
        handler.emit = lambda record: messages.append(record.getMessage())
        previous_level = self.module.logger.level
        self.module.logger.addHandler(handler)
        self.module.logger.setLevel(logging.DEBUG)
        try:
            self.resolve({"memory_file": "valid.json"})
            self.assertTrue(any("legacy memory_file" in msg for msg in messages))
            self.assertNotIn("valid.json", messages[0])
        finally:
            self.module.logger.removeHandler(handler)
            self.module.logger.setLevel(previous_level)


if __name__ == "__main__":
    unittest.main()

