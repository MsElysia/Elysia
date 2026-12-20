"""Check that a verified search receipt refers to current source bytes."""
import hashlib
import sys
import types
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if 'project_guardian' not in sys.modules:
    package = types.ModuleType('project_guardian')
    package.__path__ = [str(_ROOT / 'project_guardian')]
    sys.modules['project_guardian'] = package

from project_guardian import local_documents_search as docs


def change_before_verification(monkeypatch, change):
    # The search allocates its receipt ID after collecting matches and before
    # verifying them. Mutate only a disposable fixture at this boundary.
    calls = []
    def receipt_id():
        calls.append(True)
        change()
        return uuid.uuid4()
    monkeypatch.setattr(docs, 'uuid', types.SimpleNamespace(uuid4=receipt_id))
    return calls


@pytest.mark.parametrize('name,body,query,new_body', [
    ('needle.txt', b'old value', 'needle', b'new value'),
    ('needle.txt', b'old value', 'needle', None),
    ('source.txt', b'needle price 10', 'needle', b'needle price 20'),
    ('source.txt', b'alpha\n1\n2\n3\n4\n5\n6\nbeta price 10', 'alpha beta',
     b'alpha\n1\n2\n3\n4\n5\n6\nbeta price 20'),
    ('needle.txt', b'12345678', 'needle', b'123456789'),
    ('source.txt', b'needle!!', 'needle', b'needle!!x'),
])
def test_changed_source_cannot_receive_verified_receipt(tmp_path, monkeypatch, name, body, query, new_body):
    source = tmp_path / name
    source.write_bytes(body)
    def change():
        if new_body is None:
            source.unlink()
        else:
            source.write_bytes(new_body)
    calls = change_before_verification(monkeypatch, change)
    limits = docs.SearchLimits(max_file_bytes=8 if len(body) == 8 else 64)
    with pytest.raises(docs.DocumentSearchError, match='source|verify'):
        docs.search_local_documents(str(tmp_path), query, authorize_search=True, limits=limits)
    assert calls == [True]


@pytest.mark.parametrize('name,body,query,kinds', [
    ('needle.txt', b'other content', 'needle', {'filename'}),
    ('source.txt', b'needle price 10\r\nneedle price 20\r\n', 'needle', {'text'}),
    ('source.txt', b'alpha price 10 beta', 'alpha beta', {'token_and'}),
    ('needle.txt', b'needle price 10', 'needle', {'filename', 'text'}),
    ('needle.txt', b'12345678', 'needle', {'filename'}),
])
def test_unchanged_receipt_matches_full_source(tmp_path, name, body, query, kinds):
    source = tmp_path / name
    source.write_bytes(body)
    result = docs.search_local_documents(str(tmp_path), query, authorize_search=True,
                                         limits=docs.SearchLimits(max_file_bytes=len(body)))
    assert {m['match_kind'] for m in result['matches']} == kinds
    assert all(m['source_sha256'] == hashlib.sha256(body).hexdigest() for m in result['matches'])
    assert result['receipt']['verified'] is True
    assert result['receipt']['verified_excerpts'] == result['match_count'] == len(result['matches'])
    assert result['bytes_read'] == len(body)
    checked = docs.verify_document_matches(str(tmp_path), result['matches'], authorize_search=True)
    assert checked['verified_count'] == result['match_count']


def test_verification_read_is_bounded_by_custom_limit(tmp_path, monkeypatch):
    source = tmp_path / 'needle.txt'
    source.write_bytes(b'12345678')
    verification = []
    reads = []
    change_before_verification(monkeypatch, lambda: verification.append(True))
    original_open = Path.open
    class RecordingStream:
        def __init__(self, stream):
            self.stream = stream
        def __enter__(self):
            self.stream.__enter__()
            return self
        def __exit__(self, *args):
            return self.stream.__exit__(*args)
        def read(self, size=-1):
            reads.append(size)
            assert 0 <= size <= 9, 'verification read must be bounded'
            return self.stream.read(size)
        def __getattr__(self, name):
            return getattr(self.stream, name)
    def recording_open(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        if path == source and verification:
            return RecordingStream(stream)
        return stream
    monkeypatch.setattr(Path, 'open', recording_open)
    result = docs.search_local_documents(str(tmp_path), 'needle', authorize_search=True,
                                         limits=docs.SearchLimits(max_file_bytes=8))
    assert result['receipt']['verified'] is True
    assert reads == [9]


def test_no_match_normal(tmp_path):
    (tmp_path / 'source.txt').write_text('ordinary text', encoding='utf-8')
    result = docs.search_local_documents(str(tmp_path), 'absent', authorize_search=True)
    assert result['match_count'] == result['receipt']['verified_excerpts'] == 0
    assert result['receipt']['verified'] is True


@pytest.mark.parametrize("tamper", ["wrong_line", "wrong_excerpt", "wrong_digest", "filename"])
def test_receipt_replays_matching_row_not_just_query_in_source(tmp_path, monkeypatch, tamper):
    source = tmp_path / "fixture.txt"
    source.write_text("price: FIRST 10\n" + "x" * 500 + "\nprice: SECOND 90", encoding="utf-8")
    original = docs._matches_in_source
    calls = []
    def corrupt_first_capture(*args, **kwargs):
        rows = original(*args, **kwargs)
        if not calls:
            if tamper == "wrong_line":
                rows[1]["line"] = 1
            elif tamper == "wrong_excerpt":
                rows[1]["excerpt"] = rows[0]["excerpt"]
                rows[1]["excerpt_sha256"] = rows[0]["excerpt_sha256"]
            elif tamper == "wrong_digest":
                rows[1]["excerpt_sha256"] = "0" * 64
            else:
                rows[1]["match_kind"] = "filename"
        calls.append(True)
        return rows
    monkeypatch.setattr(docs, "_matches_in_source", corrupt_first_capture)
    with pytest.raises(docs.DocumentSearchError, match="verification"):
        docs.search_local_documents(str(tmp_path), "price", authorize_search=True)


def test_tail_reconstructs_anchored_rows_and_compact_digests(tmp_path):
    source = tmp_path / "fixture.txt"
    body = "\n".join("ß" * 400 + f" price: VALUE {i:02d} " + "x" * 500 for i in range(9))
    source.write_bytes(body.encode("utf-8"))
    result = docs.search_local_documents(str(tmp_path), "price", authorize_search=True)
    rows = result["matches"]
    assert len(rows) == 9
    for i, row in enumerate(rows):
        assert f"price: VALUE {i:02d}" in row["excerpt"]
    tail = docs.reconstruct_document_tail(str(tmp_path), "price", rows[:6],
                                         [source.name], count=3, authorize_search=True)
    assert tail == rows[6:]
    compact = [docs.compact_document_excerpt({k: row[k] for k in
                ("relative_path", "line", "excerpt", "excerpt_sha256", "source_sha256")})
               for row in rows[:6]]
    reference = {"excerpt_format": docs.SHARED_EXCERPT_FORMAT,
                 "folder_label": result["folder_label"],
                 "folder_fingerprint": result["receipt"]["folder_fingerprint"],
                 "match_count": 9, "excerpts": compact}
    restored = docs.expand_document_reference_excerpts(reference)
    assert [row["excerpt"] for row in restored] == [row["excerpt"] for row in rows[:6]]
    assert docs.verify_document_matches(str(tmp_path), rows, authorize_search=True)["verified_count"] == 9
    source.write_text(body.replace("VALUE 08", "VALUE 99"), encoding="utf-8")
    with pytest.raises(docs.DocumentSearchError, match="source changed"):
        docs.verify_document_matches(str(tmp_path), tail, authorize_search=True)


@pytest.mark.parametrize("misanchored", [False, True])
def test_legacy_tail_commitment_is_not_rewritten_or_silently_certified(tmp_path, misanchored):
    from project_guardian.conversation_continuity import (
        ConversationStore, _compact_document_digest, _document_tail_digest,
    )

    source = tmp_path / "fixture.txt"
    # On the legacy writer a preceding hit within the window incorrectly
    # supplied the later row's excerpt. A sparse fixture has unchanged rows.
    separator = "\n" if misanchored else "\n" * 12
    body = separator.join(f"price: VALUE {i:02d} " + "x" * 500 for i in range(9))
    source.write_bytes(body.encode("utf-8"))
    result = docs.search_local_documents(str(tmp_path), "price", authorize_search=True)
    rows = result["matches"]
    lines = body.splitlines()
    legacy = []
    for row in rows:
        line = row["line"]
        window = "\n".join(lines[max(0, line - 5):min(len(lines), line + 5)])
        start = window.casefold().find("price")
        excerpt = docs._excerpt_around(window, start, start + len("price"),
                                       limit=docs.DEFAULT_MAX_EXCERPT_CHARS)
        legacy.append({**row, "excerpt": excerpt,
                       "excerpt_sha256": hashlib.sha256(excerpt.encode("utf-8")).hexdigest()})
    identity = result["receipt"]["folder_fingerprint"]
    label = result["folder_label"]
    paths = [source.name]

    def check(captured):
        prefix = [docs.compact_document_excerpt({k: row[k] for k in
                  ("relative_path", "line", "excerpt", "excerpt_sha256", "source_sha256")})
                  for row in captured[:6]]
        digest = _document_tail_digest(captured[6:])
        proof = _compact_document_digest([identity, label, prefix, paths, digest])
        ref = {"excerpt_format": docs.SHARED_EXCERPT_FORMAT, "folder_label": label,
               "folder_fingerprint": identity, "match_count": 9, "excerpts": prefix,
               "execution_id": "synthetic-receipt", "result": "9 verified matches"}
        history = {"execution_id": "synthetic-receipt", "verified": True,
                   "checkpoint_revision": 1, "result": ref["result"], "match_count": 9,
                   "verification_tail": [paths, digest, proof]}
        step = {"step_id": "source", "status": "completed", "verification_status": "verified",
                "execution_status": "succeeded", "execution_receipt_id": "synthetic-receipt",
                "completed_at_revision": 1, "result_reference": ref, "execution_history": [history],
                "capability": "local.documents.search", "arguments": {"query": "price", "min_matches": 9}}
        verifier = ConversationStore._current_evidence_checker(
            [step], authorize_documents_search=True, documents_folder=str(tmp_path))
        return verifier("source")

    assert check(rows)
    assert check(legacy) is (not misanchored)
    assert source.read_bytes() == body.encode("utf-8")


def _query_verify(folder, rows, query, **kwargs):
    # Exercise the real old public API on BASE, not a missing-argument error.
    import inspect
    if "query" in inspect.signature(docs.verify_document_matches).parameters:
        kwargs["query"] = query
    else:
        kwargs.pop("limits", None)
    return docs.verify_document_matches(str(folder), rows, authorize_search=True, **kwargs)


@pytest.mark.parametrize("mutation", [
    "wrong_line", "forged_kind", "forged_filename", "joined", "empty",
    "bool_line", "zero_line", "out_of_range", "missing_line",
    "duplicate", "reordered", "unrelated_query", "omitted_first", "omitted_last",
])
def test_exact_query_replay_rejects_self_consistent_wrong_rows(tmp_path, mutation):
    (tmp_path / "fixture.txt").write_text(
        "price: FIRST 10\n" + "x" * 500 + "\nprice: SECOND 90", encoding="utf-8")
    query = "price"
    rows = docs.search_local_documents(str(tmp_path), query, authorize_search=True)["matches"]
    if mutation == "wrong_line":
        rows[0]["line"] = 3
    elif mutation == "forged_kind":
        rows[0]["match_kind"] = "not_real"
    elif mutation == "forged_filename":
        rows[0]["filename"] = "unrelated.txt"
    elif mutation in {"joined", "empty"}:
        rows[0]["excerpt"] = "price: FIRST 10\nprice: SECOND 90" if mutation == "joined" else ""
        rows[0]["excerpt_sha256"] = hashlib.sha256(rows[0]["excerpt"].encode()).hexdigest()
    elif mutation in {"bool_line", "zero_line", "out_of_range"}:
        rows[0]["line"] = {"bool_line": True, "zero_line": 0, "out_of_range": 99}[mutation]
    elif mutation == "missing_line":
        rows[0].pop("line")
    elif mutation == "duplicate":
        rows.insert(0, dict(rows[0]))
    elif mutation == "reordered":
        rows.reverse()
    elif mutation == "unrelated_query":
        query = "unrelated"
    elif mutation == "omitted_first":
        rows = rows[1:]
    elif mutation == "omitted_last":
        rows = rows[:1]
    with pytest.raises(docs.DocumentSearchError):
        _query_verify(tmp_path, rows, query)


def test_exact_replay_capped_multisource_and_missing_optional_fields(tmp_path, monkeypatch):
    (tmp_path / "price.txt").write_text("price: A\nprice: B", encoding="utf-8")
    (tmp_path / "other.txt").write_text("ß" * 400 + " price: C\nprice: D\nprice: E\nprice: F", encoding="utf-8")
    lim = docs.SearchLimits(max_matches=5, max_excerpt_chars=40)
    result = docs.search_local_documents(str(tmp_path), "price", authorize_search=True, limits=lim)
    rows = result["matches"]
    assert len(rows) == 5 and len({row["relative_path"] for row in rows}) == 2
    monkeypatch.setattr(docs.os, "scandir", lambda *a, **k: pytest.fail("unexpected traversal"))
    legacy = [{k: v for k, v in row.items() if k not in {"filename", "match_kind"}} for row in rows]
    checked = _query_verify(tmp_path, legacy, "price", limits=lim)
    assert checked["verified_count"] == 5
    assert checked.get("exact_verified") is True
    assert [m["match_kind"] for m in checked["matches"]] == [m["match_kind"] for m in rows]


@pytest.mark.parametrize("name,body,query", [
    ("needle.txt", "needle price 10", "needle"),
    ("source.txt", "ß" * 400 + " material price 10\nbrand", "material brand"),
    ("source.txt", "İ" * 400 + " Straße price 10", "STRASSE"),
    ("needle.txt", "", "needle"),
])
def test_exact_query_replay_positive(tmp_path, name, body, query):
    (tmp_path / name).write_text(body, encoding="utf-8")
    rows = docs.search_local_documents(str(tmp_path), query, authorize_search=True)["matches"]
    checked = _query_verify(tmp_path, rows, query)
    assert checked["verified_count"] == len(rows) > 0
    assert checked.get("exact_verified") is True
    assert docs.verify_document_matches(str(tmp_path), rows, authorize_search=True).get("exact_verified") is False


def test_exact_replay_enforces_total_source_byte_budget(tmp_path):
    for i in range(2):
        (tmp_path / f"source{i}.txt").write_text("price " + "x" * 25, encoding="utf-8")
    rows = docs.search_local_documents(str(tmp_path), "price", authorize_search=True)["matches"]
    assert len(rows) == 2
    with pytest.raises(docs.DocumentSearchError, match="limit|budget"):
        _query_verify(tmp_path, rows, "price", limits=docs.SearchLimits(max_total_bytes=40))


def test_exact_replay_refuses_interleaved_duplicate_source(tmp_path):
    for name in ("first.txt", "second.txt"):
        (tmp_path / name).write_text("price 10\nprice 20", encoding="utf-8")
    rows = docs.search_local_documents(str(tmp_path), "price", authorize_search=True)["matches"]
    assert len(rows) == 4
    with pytest.raises(docs.DocumentSearchError):
        _query_verify(tmp_path, [rows[0], rows[2], rows[1], rows[3]], "price")


def test_exact_replay_rejects_stale_source_and_no_grant(tmp_path):
    import inspect

    source = tmp_path / "fixture.txt"
    source.write_text("price 10", encoding="utf-8")
    rows = docs.search_local_documents(str(tmp_path), "price", authorize_search=True)["matches"]
    source.write_text("price 10\nchanged", encoding="utf-8")
    with pytest.raises(docs.DocumentSearchError, match="source changed"):
        _query_verify(tmp_path, rows, "price")
    kwargs = {"query": "price"} if "query" in inspect.signature(docs.verify_document_matches).parameters else {}
    with pytest.raises(docs.DocumentSearchError, match="not authorized"):
        docs.verify_document_matches(str(tmp_path), rows, authorize_search=False, **kwargs)
