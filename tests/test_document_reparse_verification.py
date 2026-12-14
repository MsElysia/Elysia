"""Lexical reparse validation at document search and verification boundaries."""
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


BODY = b'synthetic evidence'


def link(path, target, directory=False):
    try:
        path.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        pytest.skip(f'symlink creation unavailable: {exc}')


def match(relative):
    return {'relative_path': relative, 'excerpt': BODY.decode(),
            'source_sha256': hashlib.sha256(BODY).hexdigest(),
            'excerpt_sha256': hashlib.sha256(BODY).hexdigest()}


@pytest.mark.parametrize('ancestor', [False, True])
def test_standalone_rejects_in_root_links_before_read(tmp_path, monkeypatch, ancestor):
    target = tmp_path / 'target'
    target.mkdir()
    (target / 'source.txt').write_bytes(BODY)
    if ancestor:
        link(tmp_path / 'alias', target, True)
        relative = 'alias/source.txt'
    else:
        link(tmp_path / 'alias.txt', target / 'source.txt')
        relative = 'alias.txt'
    reads = []
    original = docs._read_bounded
    def read(path, limit):
        reads.append(path)
        return original(path, limit)
    monkeypatch.setattr(docs, '_read_bounded', read)
    with pytest.raises(docs.DocumentSearchError, match='reparse'):
        docs.verify_document_matches(str(tmp_path), [match(relative)], authorize_search=True)
    assert reads == []


def test_final_verification_rejects_replaced_ancestor(tmp_path, monkeypatch):
    nested = tmp_path / 'nested'
    nested.mkdir()
    (nested / 'source.txt').write_bytes(BODY)
    reads = []
    original = docs._read_bounded
    def read(path, limit):
        reads.append(path.relative_to(tmp_path).as_posix())
        return original(path, limit)
    def replace_ancestor():
        target = tmp_path / 'moved'
        nested.rename(target)
        link(nested, target, True)
        return uuid.uuid4()
    monkeypatch.setattr(docs, '_read_bounded', read)
    monkeypatch.setattr(docs, 'uuid', types.SimpleNamespace(uuid4=replace_ancestor))
    with pytest.raises(docs.DocumentSearchError, match='reparse'):
        docs.search_local_documents(str(tmp_path), 'synthetic evidence', authorize_search=True)
    assert reads == ['nested/source.txt']


@pytest.mark.parametrize('directory', [False, True])
def test_outside_link_skips_lexical_entry(tmp_path, monkeypatch, directory):
    root = tmp_path / 'docs'
    root.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'source.txt').write_bytes(BODY)
    nested = root / 'nested'
    nested.mkdir()
    name = 'alias' if directory else 'alias.txt'
    link(nested / name, outside if directory else outside / 'source.txt', directory)
    def forbidden(*args):
        pytest.fail('link target was read')
    monkeypatch.setattr(docs, '_read_bounded', forbidden)
    result = docs.search_local_documents(str(root), 'synthetic evidence', authorize_search=True)
    assert result['matches'] == []
    assert result['skipped'] == [{'path': f'nested/{name}', 'reason': 'reparse_point'}]


def test_absolute_receipt_path_rejected(tmp_path, monkeypatch):
    source = tmp_path / 'source.txt'
    source.write_bytes(BODY)
    reads = []
    original = docs._read_bounded
    def read(path, limit):
        reads.append(path)
        return original(path, limit)
    monkeypatch.setattr(docs, '_read_bounded', read)
    with pytest.raises(docs.DocumentSearchError, match='relative_path'):
        docs.verify_document_matches(str(tmp_path), [match(str(source))], authorize_search=True)
    assert reads == []


def test_regular_nested_source_round_trip(tmp_path):
    nested = tmp_path / 'nested'
    nested.mkdir()
    (nested / 'source.txt').write_bytes(BODY)
    result = docs.search_local_documents(str(tmp_path), 'synthetic evidence', authorize_search=True)
    assert result['receipt']['verified'] is True
    assert result['matches'][0]['relative_path'] == 'nested/source.txt'
    checked = docs.verify_document_matches(str(tmp_path), result['matches'], authorize_search=True)
    assert checked['verified_count'] == 1
    assert checked['matches'][0]['relative_path'] == 'nested/source.txt'
    assert checked['matches'][0]['source_sha256'] == hashlib.sha256(BODY).hexdigest()
