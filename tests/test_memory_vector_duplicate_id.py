import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

import numpy as np


def _load_memory_vector_search(source_path=None):
    package_name = "project_guardian"
    package_dir = Path(__file__).resolve().parents[1] / package_name
    module_name = f"{package_name}.memory_vector_search_duplicate_id_test"
    package_prefix = f"{package_name}."
    previous_modules = {
        name: module
        for name, module in sys.modules.items()
        if name == package_name or name.startswith(package_prefix)
    }

    try:
        if package_name not in sys.modules:
            package = types.ModuleType(package_name)
            package.__path__ = [str(package_dir)]
            sys.modules[package_name] = package

        spec = importlib.util.spec_from_file_location(
            module_name,
            source_path or package_dir / "memory_vector_search.py",
        )
        if spec is None or spec.loader is None:
            raise ImportError("unable to load memory_vector_search test module")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        for name in list(sys.modules):
            if (
                name == package_name or name.startswith(package_prefix)
            ) and name not in previous_modules:
                sys.modules.pop(name, None)
        sys.modules.update(previous_modules)


class _IndexFlatL2:
    def __init__(self, dimension):
        self.dimension = dimension
        self.rows = []
        self.fail_next_add = False
        self.search_limits = []

    @property
    def ntotal(self):
        return len(self.rows)

    def add(self, values):
        if self.fail_next_add:
            self.fail_next_add = False
            raise RuntimeError("synthetic add failure")
        self.rows.extend(np.asarray(values, dtype=np.float32))

    def search(self, queries, limit):
        if limit <= 0:
            raise AssertionError("IndexFlatL2.search requires a positive limit")
        self.search_limits.append(limit)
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


def _expected_results(search, query_vector, limit, threshold):
    ranked = []
    query = np.asarray(query_vector, dtype=np.float32)
    for index, memory_id in search.index_to_memory_id.items():
        row = search.index.rows[index]
        distance = float(np.sum((row - query) ** 2))
        similarity = 1.0 / (1.0 + distance)
        if similarity >= threshold:
            ranked.append((distance, index, memory_id))
    ranked.sort()
    return [(memory_id, distance) for distance, _, memory_id in ranked[:limit]]


def _project_guardian_modules():
    return {
        name: module
        for name, module in sys.modules.items()
        if name == "project_guardian" or name.startswith("project_guardian.")
    }


def _replace_project_guardian_modules(replacements):
    for name in list(sys.modules):
        if name == "project_guardian" or name.startswith("project_guardian."):
            sys.modules.pop(name, None)
    sys.modules.update(replacements)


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

    def test_retired_row_matrix_preserves_complete_live_ranking(self):
        query_text = "deterministic query for retired row ranking matrix"
        thresholds = (0.0, 0.1, 0.2, 0.5, 1.0)
        limits = (1, 2, 10)
        comparisons = 0
        reverse_map_checks = 0

        for retired_count in range(9):
            for scenario in (
                "replacement",
                "replacement_removed",
                "replacement_removed_readded",
                "distinct_removed",
            ):
                vectors = {query_text: [0.0, 0.0]}
                search = _faiss_search(self.vector_module, vectors)

                if scenario == "distinct_removed":
                    for number in range(retired_count):
                        text = f"substantive retired distinct memory row number {number}"
                        memory_id = f"retired-{number}"
                        vectors[text] = [number / 16.0, 0.0]
                        search.add_memory(memory_id, text)
                        search.remove_memory(memory_id)
                else:
                    for number in range(retired_count):
                        text = f"substantive retired replacement memory row number {number}"
                        vectors[text] = [number / 16.0, 0.0]
                        search.add_memory("A", text)

                current_a = "substantive current live memory row for identifier A"
                current_b = "substantive current live memory row for identifier B"
                current_c = "substantive current live memory row for identifier C"
                vectors.update(
                    {
                        current_a: [1.0, 0.0],
                        current_b: [2.0, 0.0],
                        current_c: [3.0, 0.0],
                    }
                )
                search.add_memory("A", current_a)
                search.add_memory("B", current_b)
                search.add_memory("C", current_c)

                if scenario in {"replacement_removed", "replacement_removed_readded"}:
                    search.remove_memory("A")
                if scenario == "replacement_removed_readded":
                    readded_a = "substantive readded live memory row for identifier A"
                    vectors[readded_a] = [1.0, 0.0]
                    search.add_memory("A", readded_a)

                self.assertEqual(
                    search.index_to_memory_id,
                    {
                        index: memory_id
                        for memory_id, index in search.memory_id_to_index.items()
                    },
                )
                reverse_map_checks += 1

                for limit in limits:
                    for threshold in thresholds:
                        with self.subTest(
                            retired_count=retired_count,
                            scenario=scenario,
                            limit=limit,
                            threshold=threshold,
                        ):
                            expected = _expected_results(
                                search,
                                vectors[query_text],
                                limit,
                                threshold,
                            )
                            before_calls = len(search.index.search_limits)
                            actual = [
                                (memory_id, metadata["distance"])
                                for memory_id, _, metadata in search.search_similar(
                                    query_text,
                                    limit=limit,
                                    threshold=threshold,
                                )
                            ]
                            self.assertEqual(actual, expected)
                            self.assertEqual(
                                len(search.index.search_limits),
                                before_calls + 1,
                            )
                            requested = search.index.search_limits[-1]
                            self.assertGreater(requested, 0)
                            self.assertLessEqual(requested, search.index.ntotal)
                            self.assertEqual(len({item[0] for item in actual}), len(actual))
                            comparisons += 1

        self.assertEqual(comparisons, 540)
        self.assertEqual(reverse_map_checks, 36)

    def test_empty_and_removed_only_faiss_indexes_do_not_search_with_zero_k(self):
        query = "substantive query for empty and removed only indexes"
        text = "substantive memory row removed before the query executes"
        search = _faiss_search(
            self.vector_module,
            {query: [0.0, 0.0], text: [1.0, 0.0]},
        )

        for limit in (1, 2, 10):
            self.assertEqual(search.search_similar(query, limit=limit), [])
        self.assertEqual(search.index.search_limits, [])

        search.add_memory("removed-id", text)
        search.remove_memory("removed-id")
        for limit in (1, 2, 10):
            self.assertEqual(search.search_similar(query, limit=limit), [])
        self.assertEqual(search.index.search_limits, [])

    def test_loader_restores_absent_package_across_repeated_loads(self):
        previous = _project_guardian_modules()
        try:
            _replace_project_guardian_modules({})
            first = _load_memory_vector_search()
            second = _load_memory_vector_search()
            self.assertIsNot(first, second)
            self.assertEqual(_project_guardian_modules(), {})
        finally:
            _replace_project_guardian_modules(previous)

    def test_loader_restores_existing_package_and_children(self):
        previous = _project_guardian_modules()
        package = types.ModuleType("project_guardian")
        package.__path__ = [str(Path(__file__).resolve().parents[1] / "project_guardian")]
        sentinel = types.ModuleType("project_guardian.sentinel")
        try:
            _replace_project_guardian_modules(
                {"project_guardian": package, "project_guardian.sentinel": sentinel}
            )
            loaded = _load_memory_vector_search()
            self.assertTrue(hasattr(loaded, "MemoryVectorSearch"))
            self.assertIs(sys.modules["project_guardian"], package)
            self.assertIs(sys.modules["project_guardian.sentinel"], sentinel)
            self.assertEqual(
                set(_project_guardian_modules()),
                {"project_guardian", "project_guardian.sentinel"},
            )
        finally:
            _replace_project_guardian_modules(previous)

    def test_loader_restores_module_state_when_execution_fails(self):
        previous = _project_guardian_modules()
        bad_path = None
        try:
            _replace_project_guardian_modules({})
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".py",
                encoding="utf-8",
                delete=False,
            ) as handle:
                handle.write("this is not valid python !")
                bad_path = Path(handle.name)
            with self.assertRaises(SyntaxError):
                _load_memory_vector_search(bad_path)
            self.assertEqual(_project_guardian_modules(), {})
        finally:
            if bad_path is not None:
                bad_path.unlink(missing_ok=True)
            _replace_project_guardian_modules(previous)


if __name__ == "__main__":
    unittest.main()
