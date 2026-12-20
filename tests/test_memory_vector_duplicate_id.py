import importlib.util
import sys
import types
import unittest
from pathlib import Path

import numpy as np


def _load_memory_vector_search():
    package_name = "project_guardian"
    package_dir = Path(__file__).resolve().parents[1] / package_name
    if package_name not in sys.modules:
        package = types.ModuleType(package_name)
        package.__path__ = [str(package_dir)]
        sys.modules[package_name] = package

    module_name = f"{package_name}.memory_vector_search_duplicate_id_test"
    spec = importlib.util.spec_from_file_location(
        module_name,
        package_dir / "memory_vector_search.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _IndexFlatL2:
    def __init__(self, dimension):
        self.dimension = dimension
        self.rows = []
        self.fail_next_add = False

    @property
    def ntotal(self):
        return len(self.rows)

    def add(self, values):
        if self.fail_next_add:
            self.fail_next_add = False
            raise RuntimeError("synthetic add failure")
        self.rows.extend(np.asarray(values, dtype=np.float32))

    def search(self, queries, limit):
        query = np.asarray(queries, dtype=np.float32)[0]
        ranked = sorted(
            (float(np.sum((row - query) ** 2)), index)
            for index, row in enumerate(self.rows)
        )[:limit]
        return (
            np.asarray([[distance for distance, _ in ranked]], dtype=np.float32),
            np.asarray([[index for _, index in ranked]], dtype=np.int64),
        )


class _FakeFaiss:
    IndexFlatL2 = _IndexFlatL2


def _vector_module():
    module = _load_memory_vector_search()
    module.HAS_SENTENCE_TRANSFORMERS = False
    module.SentenceTransformer = None
    module.HAS_FAISS = True
    module.faiss = _FakeFaiss()
    return module


def _faiss_search(vector_module, vectors):
    search = vector_module.MemoryVectorSearch(
        embedding_dimension=2,
        use_faiss=True,
    )
    search._get_embedding = lambda text: vectors[text]
    return search


class MemoryVectorDuplicateIdTests(unittest.TestCase):
    def setUp(self):
        self.vector_module = _vector_module()

    def test_faiss_replacement_and_removal_retire_old_reverse_mapping(self):
        old_text = "old vector text remains closest to the query"
        current_text = "current vector text replaces the old memory entry"
        query = "deterministic replacement query text"
        search = _faiss_search(
            self.vector_module,
            {
                old_text: [0.0, 0.0],
                current_text: [10.0, 0.0],
                query: [0.0, 0.0],
            },
        )

        search.add_memory("same-id", old_text)
        search.add_memory("same-id", current_text)

        results = search.search_similar(query, limit=10)
        self.assertEqual([result[0] for result in results], ["same-id"])
        self.assertAlmostEqual(results[0][2]["distance"], 100.0)
        self.assertEqual(search.memory_id_to_index, {"same-id": 1})
        self.assertEqual(search.index_to_memory_id, {1: "same-id"})

        search.remove_memory("same-id")

        self.assertEqual(search.search_similar(query, limit=10), [])
        self.assertEqual(search.memory_id_to_index, {})
        self.assertEqual(search.index_to_memory_id, {})

    def test_failed_faiss_replacement_keeps_prior_valid_mapping(self):
        original_text = "original memory remains valid after replacement failure"
        replacement_text = "replacement memory triggers a synthetic index failure"
        query = "query for the original valid vector"
        search = _faiss_search(
            self.vector_module,
            {
                original_text: [0.0, 0.0],
                replacement_text: [5.0, 0.0],
                query: [0.0, 0.0],
            },
        )
        search.add_memory("stable-id", original_text)
        search.index.fail_next_add = True

        with self.assertRaisesRegex(RuntimeError, "synthetic add failure"):
            search.add_memory("stable-id", replacement_text)

        self.assertEqual(search.memory_id_to_index, {"stable-id": 0})
        self.assertEqual(search.index_to_memory_id, {0: "stable-id"})
        results = search.search_similar(query, limit=1, threshold=1.0)
        self.assertEqual([result[0] for result in results], ["stable-id"])

    def test_repeated_faiss_updates_preserve_distinct_ids_limits_and_readd(self):
        texts = {
            "version one memory text for repeated replacement": [0.0, 0.0],
            "version two memory text for repeated replacement": [1.0, 0.0],
            "version three memory text for repeated replacement": [2.0, 0.0],
            "distinct memory text remains independently searchable": [3.0, 0.0],
            "readded memory text after explicit removal": [4.0, 0.0],
            "query close to the latest replacement vector": [2.0, 0.0],
            "query close to the readded replacement vector": [4.0, 0.0],
        }
        search = _faiss_search(self.vector_module, texts)

        search.add_memory("repeated-id", "version one memory text for repeated replacement")
        search.add_memory("repeated-id", "version two memory text for repeated replacement")
        search.add_memory("repeated-id", "version three memory text for repeated replacement")
        search.add_memory("distinct-id", "distinct memory text remains independently searchable")

        latest = search.search_similar(
            "query close to the latest replacement vector",
            limit=1,
            threshold=1.0,
        )
        self.assertEqual([result[0] for result in latest], ["repeated-id"])
        self.assertEqual(
            set(search.index_to_memory_id.values()),
            {"repeated-id", "distinct-id"},
        )

        search.remove_memory("repeated-id")
        search.add_memory("repeated-id", "readded memory text after explicit removal")

        readded = search.search_similar(
            "query close to the readded replacement vector",
            limit=2,
            threshold=0.5,
        )
        self.assertEqual(
            [result[0] for result in readded],
            ["repeated-id", "distinct-id"],
        )
        self.assertEqual(
            list(search.index_to_memory_id.values()).count("repeated-id"),
            1,
        )

    def test_in_memory_fallback_still_replaces_only_requested_id(self):
        first_text = "first fallback memory text with enough substantive detail"
        replacement_text = "replacement fallback memory text with enough detail"
        distinct_text = "distinct fallback memory text remains stored independently"
        query = "fallback query near replacement"
        vectors = {
            first_text: [1.0, 0.0],
            replacement_text: [0.0, 1.0],
            distinct_text: [1.0, 0.0],
            query: [0.0, 1.0],
        }
        search = self.vector_module.MemoryVectorSearch(
            embedding_dimension=2,
            use_faiss=False,
        )
        search._get_embedding = lambda text: vectors[text]

        search.add_memory("same-id", first_text)
        search.add_memory("distinct-id", distinct_text)
        search.add_memory("same-id", replacement_text)

        self.assertEqual(set(search.vectors), {"same-id", "distinct-id"})
        self.assertEqual(search.memory_texts["same-id"], replacement_text)
        results = search.search_similar(query, limit=1, threshold=1.0)
        self.assertEqual([result[0] for result in results], ["same-id"])


if __name__ == "__main__":
    unittest.main()
