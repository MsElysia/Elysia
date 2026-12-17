"""Bounded public search and verification reads, including stale size metadata."""
import hashlib
import sys
import types
from contextlib import contextmanager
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


@pytest.fixture
def reads(monkeypatch, tmp_path):
    original_open = Path.open
    calls = []

    class Stream:
        def __init__(self, path, stream):
            self.path = path
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def read(self, size=-1):
            calls.append((self.path.name, size))
            # Never perform an unbounded read, even in the RED run.
            assert size >= 0, 'unbounded source read'
            return self.stream.read(size)

        def __getattr__(self, name):
            return getattr(self.stream, name)

    def recording_open(path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get('mode', 'r')
        if path.parent == tmp_path and mode == 'rb':
            return Stream(path, stream)
        return stream

    monkeypatch.setattr(Path, 'open', recording_open)
    return calls


def stale_stat(monkeypatch, sizes):
    original_scandir = docs.os.scandir

    class Entry:
        def __init__(self, entry):
            self.entry = entry

        def __getattr__(self, name):
            return getattr(self.entry, name)

        def stat(self, **kwargs):
            if self.entry.name in sizes:
                return types.SimpleNamespace(st_size=sizes[self.entry.name])
            return self.entry.stat(**kwargs)

    @contextmanager
    def scan(path):
        with original_scandir(path) as entries:
            yield [Entry(e) for e in sorted(entries, key=lambda e: e.name)]

    monkeypatch.setattr(docs, 'os', types.SimpleNamespace(
        **{**vars(docs.os), 'scandir': scan}
    ))


def test_initial_read_and_final_verification_exact_limit(tmp_path, reads):
    (tmp_path / 'needle.txt').write_bytes(b'12345678')
    result = docs.search_local_documents(str(tmp_path), 'needle', authorize_search=True,
                                         limits=docs.SearchLimits(max_file_bytes=8, max_total_bytes=8))
    assert reads == [('needle.txt', 9), ('needle.txt', 9)]
    assert result['bytes_read'] == result['receipt']['bytes_read'] == 8
    assert result['matches'][0]['source_sha256'] == hashlib.sha256(b'12345678').hexdigest()
    assert result['receipt']['verified_excerpts'] == result['match_count'] == 1


@pytest.mark.parametrize('file_cap,total_cap,reason', [(8, 20, 'oversized'), (20, 8, 'total_byte_cap')])
def test_growth_after_stat_rejected_without_partial_match(tmp_path, monkeypatch, reads, file_cap, total_cap, reason):
    (tmp_path / 'needle.txt').write_bytes(b'12345678901234567890')
    stale_stat(monkeypatch, {'needle.txt': 4})
    result = docs.search_local_documents(str(tmp_path), 'needle', authorize_search=True,
                                         limits=docs.SearchLimits(max_file_bytes=file_cap, max_total_bytes=total_cap))
    assert reads == [('needle.txt', 9)]
    assert result['matches'] == []
    assert result['bytes_read'] == result['receipt']['bytes_read'] == 0
    assert result['files_examined'] == 1
    assert result['skipped'] == [{'path': 'needle.txt', 'reason': reason}]


def test_remaining_aggregate_cap_and_rejected_probe_accounting(tmp_path, monkeypatch, reads):
    (tmp_path / 'a.txt').write_bytes(b'needle')
    (tmp_path / 'b-needle.txt').write_bytes(b'123456789')
    (tmp_path / 'c.txt').write_bytes(b'1234')
    (tmp_path / 'd.txt').write_bytes(b'x')
    stale_stat(monkeypatch, {'b-needle.txt': 1})
    result = docs.search_local_documents(str(tmp_path), 'needle', authorize_search=True,
                                         limits=docs.SearchLimits(max_file_bytes=20, max_total_bytes=10))
    assert reads == [('a.txt', 11), ('b-needle.txt', 5), ('c.txt', 5), ('a.txt', 21)]
    assert result['bytes_read'] == result['receipt']['bytes_read'] == 10
    assert result['files_examined'] == 3
    assert [m['relative_path'] for m in result['matches']] == ['a.txt']
    assert result['receipt']['verified_excerpts'] == 1
    assert result['skipped'] == [{'path': 'b-needle.txt', 'reason': 'total_byte_cap'},
                                 {'path': 'd.txt', 'reason': 'total_byte_cap'}]


def test_standalone_verification_rejects_oversized_prefix(tmp_path, reads):
    prefix = b'x' * docs.DEFAULT_MAX_FILE_BYTES
    (tmp_path / 'source.txt').write_bytes(prefix + b'extra')
    with pytest.raises(docs.DocumentSearchError, match='exceeds file limit'):
        docs.verify_document_matches(str(tmp_path), [{'relative_path': 'source.txt', 'excerpt': 'x',
            'excerpt_sha256': hashlib.sha256(b'x').hexdigest(),
            'source_sha256': hashlib.sha256(prefix).hexdigest()}], authorize_search=True)
    assert reads == [('source.txt', docs.DEFAULT_MAX_FILE_BYTES + 1)]


def test_standalone_exact_default_limit(tmp_path, reads):
    body = b'x' * docs.DEFAULT_MAX_FILE_BYTES
    (tmp_path / 'source.txt').write_bytes(body)
    result = docs.verify_document_matches(str(tmp_path), [{'relative_path': 'source.txt', 'excerpt': 'x',
        'excerpt_sha256': hashlib.sha256(b'x').hexdigest(),
        'source_sha256': hashlib.sha256(body).hexdigest()}], authorize_search=True)
    assert result['verified_count'] == 1
    assert reads == [('source.txt', docs.DEFAULT_MAX_FILE_BYTES + 1)]
