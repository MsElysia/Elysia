"""Run with python -m scripts.benchmark_citation_coverage from the repository root."""
from statistics import median
from time import perf_counter_ns

from project_guardian import local_memory_chat as chat
from project_guardian.restricted_runtime_adapter import SEMANTIC_LINKS_FIELD, _prepare_semantic_links

QUESTION = "Which boathouse door color?"


def snapshot(size, scenario):
    """Detached synthetic current rows. No disk, dashboard or model calls."""
    if size < 2 or scenario not in ("plain", "sparse", "dense", "conflict"):
        raise ValueError("invalid benchmark case")
    rows = []
    for i in range(size):
        text = f"Archive inventory entry {i}."
        if i == 0:
            text = "Boathouse door color is teal."
        elif scenario == "dense":
            text = f"Boathouse door hardware entry {i}."
        row = dict(fact_id=f"fact_{i:016x}", revision=1, statement=text, actor="fixture")
        if i == size - 1 and scenario != "plain":
            alias = "boathouse door color" if scenario == "conflict" else "archive index"
            row[SEMANTIC_LINKS_FIELD] = _prepare_semantic_links(
                [{"concept": "fixture_record", "aliases": [alias], "state": "selected_existing"}],
                **row)
        rows.append(row)
    return rows


def measure(size, scenario, repeats=7):
    rows = snapshot(size, scenario)
    evidence = [{"source_id": rows[0]["fact_id"]}]
    samples = []
    for trial in range(repeats + 1):
        start = perf_counter_ns()
        try:
            chat.verify_cited_phrase_coverage(rows, QUESTION, evidence, evidence)
        except chat.ChatBoundaryError as exc:
            if scenario != "conflict" or "matching facts together" not in str(exc):
                raise
        else:
            if scenario == "conflict":
                raise AssertionError("missed competing approval")
        elapsed = perf_counter_ns() - start
        if trial:
            samples.append(elapsed / 1_000_000)
    return median(samples)


if __name__ == "__main__":
    print("facts,scenario,median_ms")
    for count in (100, 1000, 5000):
        for case in ("plain", "sparse", "dense", "conflict"):
            print(f"{count},{case},{measure(count, case):.3f}")
