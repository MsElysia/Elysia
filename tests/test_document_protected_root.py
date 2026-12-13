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
