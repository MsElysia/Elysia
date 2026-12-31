"""Standalone regression tests for blank vector path overrides."""

import tempfile
import unittest
from pathlib import Path

from project_guardian.memory_paths import resolve_memory_paths


class VectorPathBlankOverrideTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def _paths(self, config):
        out = resolve_memory_paths(config, self.root)
        vector = out["vector_memory_config"]
        expected_dir = self.root / "vectors"
        return out, vector, expected_dir

    def test_blank_index_override_uses_derived_path(self):
        out, vector, expected_dir = self._paths({
            "memory_filepath": "guardian_memory.json",
            "vector_memory_config": {"index_path": "   ", "metadata_path": "custom/meta.json"},
        })
        self.assertEqual(vector["index_path"], str((expected_dir / "index.faiss")))
        self.assertEqual(vector["metadata_path"], "custom/meta.json")
        self.assertTrue(out["memory_filepath"].endswith("guardian_memory.json"))

    def test_blank_metadata_override_uses_derived_path(self):
        _, vector, expected_dir = self._paths({
            "memory_filepath": "guardian_memory.json",
            "vector_memory_config": {"index_path": "custom/index.faiss", "metadata_path": "\u2003\u00a0"},
        })
        self.assertEqual(vector["index_path"], "custom/index.faiss")
        self.assertEqual(vector["metadata_path"], str((expected_dir / "metadata.json")))

    def test_both_blank_overrides_use_derived_paths(self):
        _, vector, expected_dir = self._paths({
            "memory_filepath": "guardian_memory.json",
            "vector_memory_config": {"index_path": "\t\n", "metadata_path": "\u2003"},
        })
        self.assertEqual(vector["index_path"], str((expected_dir / "index.faiss")))
        self.assertEqual(vector["metadata_path"], str((expected_dir / "metadata.json")))

    def test_absent_overrides_still_derive_paths(self):
        _, vector, expected_dir = self._paths({"memory_filepath": "guardian_memory.json"})
        self.assertEqual(vector["index_path"], str((expected_dir / "index.faiss")))
        self.assertEqual(vector["metadata_path"], str((expected_dir / "metadata.json")))

    def test_valid_relative_and_absolute_overrides_are_preserved(self):
        absolute = str(self.root / "absolute.faiss")
        _, vector, _ = self._paths({
            "memory_filepath": "guardian_memory.json",
            "vector_memory_config": {"index_path": "relative.faiss", "metadata_path": absolute},
        })
        self.assertEqual(vector["index_path"], "relative.faiss")
        self.assertEqual(vector["metadata_path"], absolute)

    def test_nonstring_values_and_disabled_flag_are_preserved(self):
        _, vector, expected_dir = self._paths({
            "memory_filepath": "guardian_memory.json",
            "unrelated": {"keep": True},
            "vector_memory_config": {"enabled": False, "index_path": None, "metadata_path": 0},
        })
        self.assertFalse(vector["enabled"])
        self.assertIsNone(vector["index_path"])
        self.assertEqual(vector["metadata_path"], 0)
        self.assertIn("unrelated", {"unrelated": {"keep": True}})

    def test_input_config_is_not_mutated(self):
        config = {
            "memory_filepath": "guardian_memory.json",
            "vector_memory_config": {"index_path": " ", "metadata_path": "valid.json"},
        }
        original = dict(config["vector_memory_config"])
        resolve_memory_paths(config, self.root)
        self.assertEqual(config["vector_memory_config"], original)


if __name__ == "__main__":
    unittest.main()
