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


@pytest.mark.parametrize('start_at_receipt,verification_step,expected_count,expected_elapsed', [
    (0.05, 0.00, 0, 50),
    (0.00, 0.03, 2, 60),
    (0.00, 0.00, 4, 0),
])
def test_deadline_returns_only_verified_filename_prefix(
    tmp_path, monkeypatch, start_at_receipt, verification_step, expected_count, expected_elapsed
):
    for index in range(4):
        (tmp_path / f'needle-{index}.txt').write_bytes(b'x' * 64_000)

    full = docs.search_local_documents(
        str(tmp_path), 'needle', authorize_search=True,
        limits=docs.SearchLimits(deadline_seconds=1),
    )
    state = {'now': 0.0, 'verification': False, 'starts': []}
    original_uuid4 = docs.uuid.uuid4
    original_read = docs._read_bounded

    def monotonic():
        return state['now']

    def receipt_id():
        state['now'] = start_at_receipt
        state['verification'] = True
        return original_uuid4()

    def controlled_read(path, limit):
        if state['verification']:
            state['starts'].append(state['now'])
            state['now'] += verification_step
        return original_read(path, limit)

    monkeypatch.setattr(docs.time, 'monotonic', monotonic)
    monkeypatch.setattr(docs.uuid, 'uuid4', receipt_id)
    monkeypatch.setattr(docs, '_read_bounded', controlled_read)
    result = docs.search_local_documents(
        str(tmp_path), 'needle', authorize_search=True,
        limits=docs.SearchLimits(deadline_seconds=0.05),
    )

    assert result['status'] == ('deadline_reached' if expected_count < 4 else 'ok')
    assert result['matches'] == full['matches'][:expected_count]
    assert result['match_count'] == len(result['matches']) == expected_count
    assert result['receipt']['match_count'] == expected_count
    assert result['receipt']['verified_excerpts'] == expected_count
    assert result['model_facing']['match_count'] == expected_count
    assert result['model_facing']['matches'] == [
        {
            'filename': match['filename'],
            'relative_path': match['relative_path'],
            'line': match['line'],
            'match_kind': match['match_kind'],
            'excerpt': match['excerpt'],
        }
        for match in result['matches']
    ]
    assert len(state['starts']) == expected_count
    assert all(start < 0.05 for start in state['starts'])
    assert result['elapsed_ms'] == expected_elapsed


def test_deadline_during_mixed_verification_preserves_ordered_prefix(tmp_path, monkeypatch):
    (tmp_path / 'needle.txt').write_text(
        'needle one\nneedle two\nneedle three\n', encoding='utf-8'
    )
    state = {'now': 0.0, 'verification': False, 'starts': []}
    original_uuid4 = docs.uuid.uuid4
    original_read = docs._read_bounded

    monkeypatch.setattr(docs.time, 'monotonic', lambda: state['now'])

    def receipt_id():
        state['verification'] = True
        return original_uuid4()

    def controlled_read(path, limit):
        if state['verification']:
            state['starts'].append(state['now'])
            state['now'] += 0.03
        return original_read(path, limit)

    monkeypatch.setattr(docs.uuid, 'uuid4', receipt_id)
    monkeypatch.setattr(docs, '_read_bounded', controlled_read)
    result = docs.search_local_documents(
        str(tmp_path), 'needle', authorize_search=True,
        limits=docs.SearchLimits(deadline_seconds=0.05),
    )

    assert [match['match_kind'] for match in result['matches']] == ['filename', 'text']
    assert result['match_count'] == result['receipt']['verified_excerpts'] == 2
    assert result['model_facing']['match_count'] == 2
    assert state['starts'] == [0.0, 0.03]
    assert result['elapsed_ms'] == 60
