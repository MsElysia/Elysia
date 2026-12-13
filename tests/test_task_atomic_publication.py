"""Exercise the actual task-create HTTP handler on disposable filesystem paths."""
import ast
import os
import re
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient


@pytest.fixture
def endpoint(tmp_path):
    source = Path(__file__).resolve().parents[1] / 'project_guardian/ui/app.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    handler = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'create_task')
    app = FastAPI()
    calls = []
    def activate(task_id):
        target = tmp_path / 'TASKS' / (task_id + '.md')
        calls.append((task_id, target.read_text()))
        return True
    scope = dict(app=app, Form=Form, HTTPException=HTTPException, JSONResponse=JSONResponse,
                 os=os, re=re, Path=Path, tempfile=tempfile, project_root=tmp_path,
                 _write_control_md=activate)
    exec(compile(ast.Module(body=[handler], type_ignores=[]), str(source), 'exec'), scope)
    def post(task_type='RUN_ACCEPTANCE', activate_now='false', **kw):
        with TestClient(app) as client:
            return client.post('/tasks/create', data=dict(task_id='TASK-SYNTHETIC',
                task_type=task_type, activate_now=activate_now, **kw))
    directory = tmp_path / 'TASKS'
    return SimpleNamespace(post=post, scope=scope, calls=calls, directory=directory,
                           target=directory / 'TASK-SYNTHETIC.md')


def test_duplicate_preserves_bytes_and_does_not_activate(endpoint):
    ep = endpoint
    ep.directory.mkdir()
    original = b'TASK_TYPE: CLEAR_CURRENT_TASK\r\n# existing\r\n'
    ep.target.write_bytes(original)
    result = ep.post(activate_now='true')
    assert result.status_code == 409
    assert ep.target.read_bytes() == original
    assert ep.calls == []
    assert list(ep.directory.iterdir()) == [ep.target]


def test_successful_creation_then_activation(endpoint):
    ep = endpoint
    response = ep.post('APPLY_MUTATION', 'true', mutation_file='MUTATIONS/example.json',
                       request_id='fictional-request', allow_governance_mutation='false')
    assert response.status_code == 200
    expected = ('TASK_TYPE: APPLY_MUTATION\nMUTATION_FILE: MUTATIONS/example.json\n'
                'ALLOW_GOVERNANCE_MUTATION: false\nREQUEST_ID: fictional-request\n')
    assert ep.target.read_text() == expected
    assert ep.calls == [('TASK-SYNTHETIC', expected)]
    assert response.json()['status'] == 'created'
    assert response.json()['activation_status'] == 'confirmed'
    assert list(ep.directory.iterdir()) == [ep.target]


@pytest.mark.parametrize('raises', [False, True])
def test_activation_failure_keeps_published_task(endpoint, raises):
    ep = endpoint
    def fail(task_id):
        assert ep.target.read_text() == 'TASK_TYPE: RUN_ACCEPTANCE\n'
        if raises:
            raise OSError('synthetic activation error')
        return False
    ep.scope['_write_control_md'] = fail
    response = ep.post(activate_now='true')
    assert response.status_code == 200
    assert response.json()['status'] == 'created'
    assert response.json()['activation_status'] == 'unconfirmed'
    assert ep.target.read_text() == 'TASK_TYPE: RUN_ACCEPTANCE\n'
    assert ep.post().status_code == 409


def test_interrupted_stage_retry(endpoint, monkeypatch):
    ep = endpoint
    original_write = Path.write_text
    original_temp = tempfile.NamedTemporaryFile
    class Interrupted(BaseException):
        pass
    def interrupt_old(path, content, *args, **kwargs):
        if path.parent == ep.directory:
            original_write(path, content[:14], *args, **kwargs)
            raise Interrupted()
        return original_write(path, content, *args, **kwargs)
    class InterruptedStream:
        def __init__(self, stream):
            self.stream = stream
        def __enter__(self):
            self.stream.__enter__()
            return self
        def __exit__(self, *args):
            return self.stream.__exit__(*args)
        def __getattr__(self, name):
            return getattr(self.stream, name)
        def write(self, content):
            self.stream.write(content[:14])
            self.stream.flush()
            assert not ep.target.exists()
            raise Interrupted()
    with monkeypatch.context() as m:
        m.setattr(Path, 'write_text', interrupt_old)
        m.setattr(tempfile, 'NamedTemporaryFile', lambda *a, **kw: InterruptedStream(original_temp(*a, **kw)))
        # Directly exercise the same async handler so a BaseException does not
        # escape TestClient's worker loop; no actual HTTP exception is fabricated.
        with pytest.raises(Interrupted):
            ep.scope['create_task']('TASK-SYNTHETIC', 'RUN_ACCEPTANCE', '', 'false', '', 'true').send(None)
    assert not ep.target.exists()
    assert list(ep.directory.iterdir()) == []
    assert ep.calls == []
    assert ep.post().status_code == 200
    assert ep.target.read_text() == 'TASK_TYPE: RUN_ACCEPTANCE\n'


def test_concurrent_same_id_exactly_one_publishes(endpoint, monkeypatch):
    ep = endpoint
    barrier = threading.Barrier(2)
    original_link, original_replace = os.link, os.replace
    stages = []
    def race(operation):
        def wrapped(src, dst, *args, **kwargs):
            if Path(dst) == ep.target:
                stages.append(Path(src))
                barrier.wait(5)
            return operation(src, dst, *args, **kwargs)
        return wrapped
    with monkeypatch.context() as m:
        m.setattr(os, 'link', race(original_link))
        m.setattr(os, 'replace', race(original_replace))
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(ep.post, 'RUN_ACCEPTANCE', 'true')
            b = pool.submit(ep.post, 'CLEAR_CURRENT_TASK', 'true')
            results = [a.result(timeout=10), b.result(timeout=10)]
    assert sorted(r.status_code for r in results) == [200, 409]
    assert len(set(stages)) == 2
    winning_type = ['RUN_ACCEPTANCE', 'CLEAR_CURRENT_TASK'][next(i for i,r in enumerate(results) if r.status_code == 200)]
    expected = f'TASK_TYPE: {winning_type}\n'
    assert ep.target.read_text() == expected
    assert ep.calls == [('TASK-SYNTHETIC', expected)]
    assert list(ep.directory.iterdir()) == [ep.target]


def test_unsupported_publication_fails_closed(endpoint, monkeypatch):
    ep = endpoint
    def unsupported(*a, **kw):
        raise OSError('synthetic unsupported hard link')
    monkeypatch.setattr(os, 'link', unsupported)
    result = ep.post(activate_now='true')
    assert result.status_code == 500
    assert not ep.target.exists()
    assert ep.calls == []
    assert list(ep.directory.iterdir()) == []


def test_validation_precedes_publication(endpoint):
    ep = endpoint
    assert ep.post('UNKNOWN').status_code == 400
    assert ep.post('APPLY_MUTATION').status_code == 400
    assert not ep.directory.exists()
    assert ep.calls == []
