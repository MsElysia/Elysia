"""Regression coverage for privacy-safe memory path diagnostics."""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path
import tempfile
import unittest


MODULE_PATH = Path(__file__).resolve().parents[1] / "memory_paths.py"


def _load_memory_paths():
    spec = importlib.util.spec_from_file_location(
        "memory_paths_diagnostic_privacy_under_test", MODULE_PATH
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _RecordHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class MemoryPathConfigDiagnosticPrivacyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_memory_paths()
        self.module._compat_logged.clear()
        self.handler = _RecordHandler()
        self.module.logger.addHandler(self.handler)
        self.module.logger.setLevel(logging.DEBUG)
        self.module.logger.propagate = False
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)

    def tearDown(self) -> None:
        self.module.logger.removeHandler(self.handler)
        self.tempdir.cleanup()

    def _assert_records_hide(self, *values: object) -> None:
        rendered = [record.getMessage() for record in self.handler.records]
        raw_args = [record.args for record in self.handler.records]
        for value in values:
            marker = str(value)
            self.assertTrue(marker)
            self.assertNotIn(marker, "\n".join(rendered))
            self.assertNotIn(marker, repr(raw_args))

    def test_conflicts_prefer_canonical_without_logging_path_values(self) -> None:
        for legacy_key in self.module.LEGACY_KEYS:
            with self.subTest(legacy_key=legacy_key):
                self.handler.records.clear()
                canonical = self.root / "PRIVATE_CANONICAL_SENTINEL" / "memory.json"
                legacy = self.root / f"PRIVATE_{legacy_key.upper()}_SENTINEL" / "old.json"
                output = self.module.resolve_memory_paths(
                    {
                        self.module.MEMORY_FILEPATH_KEY: str(canonical),
                        legacy_key: str(legacy),
                    },
                    self.root,
                )

                warnings = [
                    record
                    for record in self.handler.records
                    if record.levelno == logging.WARNING
                ]
                self.assertEqual(len(warnings), 1)
                self.assertIn(self.module.MEMORY_FILEPATH_KEY, warnings[0].getMessage())
                self.assertIn(legacy_key, warnings[0].getMessage())
                self.assertIn("disagree", warnings[0].getMessage())
                self.assertEqual(
                    output[self.module.MEMORY_FILEPATH_KEY], str(canonical.resolve())
                )
                self.assertEqual(set(output), {"memory_filepath", "vector_memory_config"})
                self._assert_records_hide(canonical, legacy, self.root)

    def test_legacy_info_is_once_per_alias_and_hides_resolved_paths(self) -> None:
        expected = {}
        for legacy_key in self.module.LEGACY_KEYS:
            relative = f"PRIVATE_{legacy_key.upper()}_SENTINEL/store.json"
            config = {legacy_key: relative}
            first = self.module.resolve_memory_paths(config, self.root)
            second = self.module.resolve_memory_paths(config, self.root)
            expected[legacy_key] = str((self.root / relative).resolve())
            self.assertEqual(first, second)
            self.assertEqual(first[self.module.MEMORY_FILEPATH_KEY], expected[legacy_key])

        infos = [record for record in self.handler.records if record.levelno == logging.INFO]
        self.assertEqual(len(infos), len(self.module.LEGACY_KEYS))
        self.assertEqual(
            {key for key in self.module.LEGACY_KEYS if any(key in r.getMessage() for r in infos)},
            set(self.module.LEGACY_KEYS),
        )
        self._assert_records_hide(*expected.values(), self.root, "PRIVATE_")

    def test_non_diagnostic_resolution_cases_stay_silent_and_unchanged(self) -> None:
        same = "PRIVATE_MATCHING_SENTINEL/memory.json"
        cases = (
            (
                {
                    self.module.MEMORY_FILEPATH_KEY: same,
                    "memory_file": same,
                },
                str((self.root / same).resolve()),
            ),
            (
                {self.module.MEMORY_FILEPATH_KEY: "PRIVATE_CANONICAL_ONLY/memory.json"},
                str((self.root / "PRIVATE_CANONICAL_ONLY/memory.json").resolve()),
            ),
            ({}, str((self.root / "guardian_memory.json").resolve())),
        )

        for config, expected in cases:
            with self.subTest(config=config):
                self.handler.records.clear()
                output = self.module.resolve_memory_paths(config, self.root)
                self.assertEqual(output[self.module.MEMORY_FILEPATH_KEY], expected)
                self.assertEqual(self.handler.records, [])

    def test_vector_overrides_and_wrapper_outputs_are_preserved(self) -> None:
        relative_memory = "PRIVATE_RELATIVE_SENTINEL/memory.json"
        custom_index = "PRIVATE_VECTOR_INDEX_SENTINEL/custom.faiss"
        custom_metadata = str(
            self.root / "PRIVATE_VECTOR_METADATA_SENTINEL" / "metadata.json"
        )
        config = {
            self.module.MEMORY_FILEPATH_KEY: relative_memory,
            "vector_memory_config": {
                "index_path": custom_index,
                "metadata_path": custom_metadata,
                "metric": "cosine",
            },
        }

        output = self.module.resolve_memory_paths(config, self.root)
        self.assertEqual(
            output[self.module.MEMORY_FILEPATH_KEY],
            str((self.root / relative_memory).resolve()),
        )
        self.assertEqual(
            output["vector_memory_config"],
            {
                "index_path": custom_index,
                "metadata_path": custom_metadata,
                "metric": "cosine",
            },
        )
        self.assertEqual(
            self.module.get_memory_file_path(config, self.root),
            output[self.module.MEMORY_FILEPATH_KEY],
        )
        self.assertEqual(self.handler.records, [])

        absolute = self.root / "PRIVATE_ABSOLUTE_SENTINEL" / "memory.json"
        absolute_output = self.module.resolve_memory_paths(
            {self.module.MEMORY_FILEPATH_KEY: str(absolute)}, self.root
        )
        self.assertEqual(
            absolute_output[self.module.MEMORY_FILEPATH_KEY], str(absolute.resolve())
        )
        self.assertEqual(self.handler.records, [])


if __name__ == "__main__":
    unittest.main()
