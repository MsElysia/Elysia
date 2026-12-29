"""Verify work avoided without a timing threshold or a live model."""
import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.restricted_runtime_adapter import SEMANTIC_LINKS_FIELD
from scripts.benchmark_citation_coverage import QUESTION, snapshot


def unexpected(*args, **kwargs):
    pytest.fail("citation verification rebuilt prompt evidence")


def verify(rows):
    refs = [{"source_id": rows[0]["fact_id"]}]
    chat.verify_cited_phrase_coverage(rows, QUESTION, refs, refs)


@pytest.mark.parametrize("scenario", ["sparse", "dense"])
def test_citation_check_never_fits_a_second_prompt(monkeypatch, scenario):
    rows = snapshot(100, scenario)
    monkeypatch.setattr(chat, "_fit_evidence_item", unexpected)
    verify(rows)


def test_no_approvals_still_skips_ranking(monkeypatch):
    monkeypatch.setattr(chat, "_rank_context", unexpected)
    verify(snapshot(100, "plain"))


def test_last_record_is_rechecked_after_earlier_success():
    rows = snapshot(100, "dense")
    verify(rows)
    rows[-1] = snapshot(100, "conflict")[-1]
    with pytest.raises(chat.ChatBoundaryError, match="matching facts together"):
        verify(rows)


def test_distinct_projects_still_require_clarification(monkeypatch):
    rows = snapshot(100, "dense")
    for index, project in ((98, "north"), (99, "south")):
        row = snapshot(index + 1, "dense")[-1]
        row[SEMANTIC_LINKS_FIELD][0]["project_id"] = project
        rows[index] = row
    monkeypatch.setattr(chat, "_fit_evidence_item", unexpected)
    with pytest.raises(chat.ChatBoundaryError, match="Specify a project"):
        verify(rows)


@pytest.mark.parametrize("size", [2, 100])
def test_plain_competitor_beyond_first_row(size):
    rows = snapshot(size, "plain_conflict")
    assert not any(SEMANTIC_LINKS_FIELD in row for row in rows)
    with pytest.raises(chat.ChatBoundaryError, match="matching facts together"):
        verify(rows)


def test_revision_sequence_counts_every_attempt(monkeypatch):
    from scripts.benchmark_citation_coverage import measure
    observed = []
    original = chat.verify_cited_phrase_coverage

    def capture(rows, *args):
        observed.append((rows[-1]["fact_id"], rows[-1]["revision"]))
        return original(rows, *args)

    monkeypatch.setattr(chat, "verify_cited_phrase_coverage", capture)
    assert measure(10, "correction", repeats=2) >= 0
    assert len({source for source, _ in observed}) == 1
    assert [revision for _, revision in observed] == [1, 2, 3] * 3


def test_benchmark_fails_if_competitor_is_ignored(monkeypatch):
    from scripts.benchmark_citation_coverage import measure
    monkeypatch.setattr(chat, "verify_cited_phrase_coverage", lambda *args: None)
    with pytest.raises(AssertionError, match="missed competing"):
        measure(10, "correction")


def test_unexpected_refusal_is_not_a_success(monkeypatch):
    from scripts.benchmark_citation_coverage import measure

    def refuse(rows, *args):
        if rows[-1]["revision"] == 2:
            raise chat.ChatBoundaryError("unrelated failure")

    monkeypatch.setattr(chat, "verify_cited_phrase_coverage", refuse)
    with pytest.raises(chat.ChatBoundaryError, match="unrelated failure"):
        measure(10, "correction")
