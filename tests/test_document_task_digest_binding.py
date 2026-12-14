"""Require both captured digests before certifying document task evidence."""
import hashlib
import sys
import types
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


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def captured(tmp_path):
    source = tmp_path / 'source.txt'
    source.write_bytes(b'needle price 10\nother price 20\n')
    match = {'relative_path': 'source.txt', 'excerpt': 'needle price 10',
             'source_sha256': sha(source.read_bytes()),
             'excerpt_sha256': sha(b'needle price 10')}
    return source, match


@pytest.mark.parametrize('field', ['source_sha256', 'excerpt_sha256'])
@pytest.mark.parametrize('value', [None, '', 123, 'a' * 63, 'z' * 64, 'A' * 64])
def test_malformed_digest_denied_without_read(captured, monkeypatch, field, value):
    source, match = captured
    match[field] = value
    reads = []
    original = docs._read_bounded
    def read(path, limit):
        reads.append(path)
        return original(path, limit)
    monkeypatch.setattr(docs, '_read_bounded', read)
    with pytest.raises(docs.DocumentSearchError, match=field):
        docs.verify_document_matches(str(source.parent), [match], authorize_search=True)
    assert reads == []


@pytest.mark.parametrize('field', ['source_sha256', 'excerpt_sha256'])
def test_missing_digest_denied_without_read(captured, monkeypatch, field):
    source, match = captured
    del match[field]
    def forbidden(*args):
        pytest.fail('malformed evidence reached source read')
    monkeypatch.setattr(docs, '_read_bounded', forbidden)
    with pytest.raises(docs.DocumentSearchError, match=field):
        docs.verify_document_matches(str(source.parent), [match], authorize_search=True)


def test_stale_source_with_same_excerpt_denied(captured):
    source, match = captured
    source.write_bytes(b'needle price 10\nother price 30\n')
    with pytest.raises(docs.DocumentSearchError, match='source changed'):
        docs.verify_document_matches(str(source.parent), [match], authorize_search=True)


def test_altered_excerpt_still_in_source_denied(captured, monkeypatch):
    source, match = captured
    match['excerpt'] = 'other price 20'
    def forbidden(*args):
        pytest.fail('altered excerpt reached source read')
    monkeypatch.setattr(docs, '_read_bounded', forbidden)
    with pytest.raises(docs.DocumentSearchError, match='excerpt_sha256'):
        docs.verify_document_matches(str(source.parent), [match], authorize_search=True)


@pytest.mark.parametrize('name,body,query,kind', [
    ('source.txt', b'needle price 10\r\n', 'needle', 'text'),
    ('needle.txt', b'other evidence', 'needle', 'filename'),
    ('source.txt', b'alpha price 10 beta', 'alpha beta', 'token_and'),
    ('needle.txt', b'', 'needle', 'filename'),
])
def test_actual_search_evidence_roundtrip(tmp_path, name, body, query, kind):
    (tmp_path / name).write_bytes(body)
    result = docs.search_local_documents(str(tmp_path), query, authorize_search=True)
    assert result['match_count'] == 1
    match = result['matches'][0]
    assert match['match_kind'] == kind
    assert match['source_sha256'] == sha(body)
    assert match['excerpt_sha256'] == sha(match['excerpt'].encode('utf-8'))
    if not body:
        assert match['excerpt'] == ''
    verified = docs.verify_document_matches(str(tmp_path), [match], authorize_search=True)
    assert verified['verified_count'] == 1
    assert verified['matches'][0]['source_sha256'] == match['source_sha256']
    assert verified['matches'][0]['excerpt_sha256'] == match['excerpt_sha256']
