"""Exercise the real search entry point without touching protected directories."""
import ntpath
import posixpath
import sys
import types
from contextlib import nullcontext
from pathlib import Path, PurePosixPath, PureWindowsPath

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
def synthetic_platform(monkeypatch):
    def setup(platform, *, allow_scan=False):
        base = PureWindowsPath if platform == 'nt' else PurePosixPath
        calls = []

        class SyntheticPath(base):
            def resolve(self, strict=False):
                return self

            def is_dir(self):
                return True

            def is_symlink(self):
                return False

            def read_bytes(self):
                pytest.fail('Unexpected synthetic file read')

            def read_text(self, *args, **kwargs):
                pytest.fail('Unexpected synthetic file read')

        def scan(path):
            calls.append(str(path))
            if not allow_scan:
                pytest.fail('Protected root reached enumeration')
            return nullcontext([])

        monkeypatch.setattr(docs, 'Path', SyntheticPath)
        monkeypatch.setattr(docs, '_is_reparse_point', lambda path: False)
        monkeypatch.setattr(docs, 'os', types.SimpleNamespace(
            name=platform, path=ntpath if platform == 'nt' else posixpath,
            environ={'WINDIR': r'C:\Windows', 'SYSTEMROOT': r'C:\SystemRoot'},
            scandir=scan,
        ))
        return calls
    return setup


@pytest.mark.parametrize('platform,folder', [
    ('posix', '/etc'), ('posix', '/proc/child'), ('posix', '/sys/child'),
    ('posix', '/root/child'), ('nt', r'C:\Windows'),
    ('nt', r'c:\WINDOWS\child'), ('nt', r'C:\systemroot\child'),
])
def test_protected_root_denied_before_any_enumeration(synthetic_platform, platform, folder):
    calls = synthetic_platform(platform)
    with pytest.raises(docs.DocumentSearchError, match='protected system directories'):
        docs.search_local_documents(folder, 'synthetic', authorize_search=True)
    assert calls == []


@pytest.mark.parametrize('platform,folder', [
    ('posix', '/etc-sibling'), ('nt', r'C:\Windows-sibling'),
    ('nt', r'D:\Windows'), ('posix', '/ETC'),
])
def test_unrelated_root_not_denied(synthetic_platform, platform, folder):
    calls = synthetic_platform(platform, allow_scan=True)
    result = docs.search_local_documents(folder, 'synthetic', authorize_search=True)
    assert result['match_count'] == 0
    assert len(calls) == 1


def test_unauthorized_request_never_enumerates(synthetic_platform):
    calls = synthetic_platform('posix')
    with pytest.raises(docs.DocumentSearchError, match='not authorized'):
        docs.search_local_documents('/etc-sibling', 'synthetic', authorize_search=False)
    assert calls == []


def test_real_authorized_directory(tmp_path):
    (tmp_path / 'fixture.txt').write_text('Synthetic token for authorized search', encoding='utf-8')
    result = docs.search_local_documents(str(tmp_path), 'Synthetic token', authorize_search=True)
    assert result['match_count'] == 1
    assert result['matches'][0]['relative_path'] == 'fixture.txt'
    assert result['receipt']['verified'] is True


@pytest.mark.parametrize('platform,folder,environment', [
    ('posix', '/', None),
    ('nt', 'C:\\', None),
    ('nt', 'c:\\', {'WINDIR': r'C:\WINDOWS', 'SYSTEMROOT': r'C:\SystemRoot'}),
    ('nt', r'c:\Platform', {'WINDIR': r'C:\Platform\Windows', 'SYSTEMROOT': r'C:\SystemRoot'}),
    ('nt', r'C:\Platform', {'WINDIR': r'C:\Windows', 'SYSTEMROOT': r'c:\PLATFORM\SystemRoot'}),
])
@pytest.mark.parametrize('operation', ['search', 'fingerprint', 'verify'])
def test_protected_ancestor_denied(synthetic_platform, platform, folder, environment, operation):
    calls = synthetic_platform(platform)
    if environment is not None:
        docs.os.environ = environment
    with pytest.raises(docs.DocumentSearchError, match='select a narrower folder'):
        if operation == 'search':
            docs.search_local_documents(folder, 'synthetic', authorize_search=True)
        elif operation == 'fingerprint':
            docs.folder_fingerprint(folder)
        else:
            docs.verify_document_matches(folder, [
                {'relative_path': 'synthetic.txt', 'excerpt': 'synthetic'},
            ], authorize_search=True)
    assert calls == []


def test_unrelated_nested_root_and_other_drive(synthetic_platform):
    calls = synthetic_platform('nt', allow_scan=True)
    docs.os.environ = {'WINDIR': r'C:\Platform\Windows', 'SYSTEMROOT': r'C:\SystemRoot'}
    for folder in (r'C:\Platform\Windows-sibling', r'C:\Platform-sibling', 'D:\\'):
        assert docs.search_local_documents(folder, 'synthetic', authorize_search=True)['match_count'] == 0
        assert len(docs.folder_fingerprint(folder)) == 16
        assert docs.verify_document_matches(folder, [], authorize_search=True)['verified_count'] == 0
    assert len(calls) == 3


def test_ancestor_unauthorized_denial_precedes_validation(synthetic_platform):
    calls = synthetic_platform('posix')
    with pytest.raises(docs.DocumentSearchError, match='not authorized'):
        docs.search_local_documents('/', 'synthetic', authorize_search=False)
    with pytest.raises(docs.DocumentSearchError, match='not authorized'):
        docs.verify_document_matches('/', [], authorize_search=False)
    assert calls == []


def test_allowed_real_folder_search_fingerprint_verification(tmp_path):
    (tmp_path / 'fixture.txt').write_text('Synthetic token for verification', encoding='utf-8')
    result = docs.search_local_documents(str(tmp_path), 'Synthetic token', authorize_search=True)
    assert result['match_count'] == 1
    fingerprint = docs.folder_fingerprint(str(tmp_path))
    verified = docs.verify_document_matches(str(tmp_path), result['matches'], authorize_search=True)
    assert verified['verified_count'] == 1
    assert verified['folder_fingerprint'] == fingerprint == result['receipt']['folder_fingerprint']
