from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import tempfile
import types
import unittest


_MODULE_PATH = Path(__file__).parents[1] / "project_guardian" / "memory_noise.py"
_SPEC = importlib.util.spec_from_file_location("memory_noise_actual", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
memory_noise = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(memory_noise)


def _load_memory_core():
    """Load the actual caller without executing project_guardian.__init__."""
    package_name = "_memory_noise_test_guardian"
    package = types.ModuleType(package_name)
    package.__path__ = [str(_MODULE_PATH.parent)]
    sys.modules[package_name] = package

    timeline_stub = types.ModuleType(f"{package_name}.timeline_memory")
    timeline_stub.TimelineMemory = object
    sys.modules[timeline_stub.__name__] = timeline_stub

    vector_stub = types.ModuleType(f"{package_name}.memory_vector_search")
    vector_stub.MemoryVectorSearch = None
    vector_stub.add_vector_search_to_memory_core = None
    sys.modules[vector_stub.__name__] = vector_stub

    spec = importlib.util.spec_from_file_location(
        f"{package_name}.memory", _MODULE_PATH.with_name("memory.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.MemoryCore


def _low_priority_write_would_be_skipped(text: str, priority: float = 0.25) -> bool:
    """Mirror the MemoryCore low-priority caller gate without loading providers."""
    return memory_noise.is_low_value_memory_text(
        text, min_chars_for_substantive=22
    ) and priority < 0.52


def _vector_admission_would_be_skipped(text: str) -> bool:
    """Mirror the MemoryCore/vector-search low-value admission gate."""
    return memory_noise.is_low_value_memory_text(text, min_chars_for_substantive=22)


class MemoryNoiseTests(unittest.TestCase):
    def test_important_records_override_telemetry_terms(self) -> None:
        cases = (
            "Heartbeat failure: backup verification failed",
            "Status poll error: user conversation could not be restored",
            "Polling blocked for conversation recovery",
            "Telemetry pulse critical exception during memory mutation",
        )

        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(memory_noise.thought_indicates_important_memory(text))
                self.assertFalse(
                    memory_noise.is_low_value_memory_text(
                        text, min_chars_for_substantive=22
                    )
                )
                self.assertFalse(memory_noise.is_embedding_entirely_skipped(text))

    def test_actual_caller_gates_keep_important_low_priority_records(self) -> None:
        cases = (
            "Heartbeat failure: backup verification failed",
            "Status poll error: user conversation could not be restored",
        )

        for text in cases:
            with self.subTest(text=text):
                self.assertFalse(_low_priority_write_would_be_skipped(text))
                self.assertFalse(_vector_admission_would_be_skipped(text))

    def test_memory_core_keeps_and_indexes_important_telemetry_record(self) -> None:
        memory_core = _load_memory_core()

        class VectorRecorder:
            def __init__(self) -> None:
                self.added: list[tuple[str, str, dict]] = []

            def add_memory(self, memory_id: str, text: str, metadata: dict) -> None:
                self.added.append((memory_id, text, metadata))

        with tempfile.TemporaryDirectory() as temp_dir:
            core = memory_core(
                filepath=str(Path(temp_dir) / "memory.json"),
                enable_timeline_logging=False,
            )
            recorder = VectorRecorder()
            core.vector_search = recorder
            core._embeddings_enabled = True
            core._vector_index_built = True
            core._vector_embed_batch_every = 1

            important = "Heartbeat failure: backup verification failed"
            core.remember(important, category="monitoring", priority=0.25)
            core.remember("Heartbeat OK", category="monitoring", priority=0.25)

            self.assertEqual([entry["thought"] for entry in core.memory_log], [important])
            self.assertEqual([item[1] for item in recorder.added], [important])

    def test_routine_telemetry_and_trivial_fragments_remain_filtered(self) -> None:
        cases = (
            "Heartbeat OK",
            "status poll complete",
            "polling cycle complete",
            "telemetry pulse",
            "pulse cycle complete",
            "keepalive received",
            "ping",
            "pong",
            "ok",
        )

        for text in cases:
            with self.subTest(text=text):
                self.assertFalse(memory_noise.thought_indicates_important_memory(text))
                self.assertTrue(
                    memory_noise.is_low_value_memory_text(
                        text, min_chars_for_substantive=22
                    )
                )
                self.assertTrue(_low_priority_write_would_be_skipped(text))

    def test_arbitrary_repetitive_log_is_not_indiscriminately_admitted(self) -> None:
        text = "Heartbeat sequence 42 completed without incident"

        self.assertFalse(memory_noise.thought_indicates_important_memory(text))
        self.assertTrue(memory_noise.is_low_value_memory_text(text))
        self.assertTrue(_vector_admission_would_be_skipped(text))

    def test_ordinary_substantive_text_and_existing_markers_are_preserved(self) -> None:
        cases = (
            "The customer selected the blue finish for the west wall",
            "Approved user conversation mutation for the saved estimate",
        )

        for text in cases:
            with self.subTest(text=text):
                self.assertFalse(memory_noise.is_low_value_memory_text(text))


if __name__ == "__main__":
    unittest.main()
