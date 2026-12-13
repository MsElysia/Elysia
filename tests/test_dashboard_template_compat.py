"""Exercise the real control-panel render callers without initializing live stores."""
import ast
import inspect
import json
import os
import warnings
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from fastapi.templating import Jinja2Templates


@pytest.fixture(params=['installed', 'request_first', 'name_first', 'variadic'])
def panel(tmp_path, request):
    ui = Path(__file__).resolve().parents[1] / 'project_guardian/ui'
    renderer = Jinja2Templates(directory=str(ui / 'templates'))
    original = renderer.TemplateResponse
    # Exercise both explicit API signatures and a variadic forwarder, backed by
    # the installed real Jinja/Starlette renderer (not a response spy).
    parameters = inspect.signature(original).parameters
    def render(req, name, context, status_code):
        kwargs = dict(name=name, context=context, status_code=status_code)
        if 'request' in parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            kwargs['request'] = req
        return original(**kwargs)
    def request_first(request, name, context=None, status_code=200):
        if not isinstance(request, Request):
            raise TypeError('request-first API requires a Request')
        return render(request, name, context, status_code)
    def name_first(name, context, status_code=200):
        return render(context['request'], name, context, status_code)
    def variadic(*args, **kwargs):
        return request_first(*args, **kwargs)
    if request.param != 'installed':
        renderer.TemplateResponse = {'request_first': request_first, 'name_first': name_first,
                                     'variadic': variadic}[request.param]
    tree = ast.parse((ui / 'app.py').read_text(encoding='utf-8'))
    names = {'_render_template', 'is_loopback', 'local_only_middleware', 'status_dashboard',
             'task_builder', 'mutation_builder', 'view_acceptance_log', 'history_run_once_detail'}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    app = FastAPI()
    scope = dict(app=app, templates=renderer, FASTAPI_AVAILABLE=True, Request=Request,
                 HTMLResponse=HTMLResponse, HTTPException=HTTPException, inspect=inspect,
                 Dict=dict, Any=object, os=os, json=json, datetime=datetime, Path=Path,
                 project_root=tmp_path, review_queue=SimpleNamespace(list_pending=lambda: []),
                 _read_control_md=lambda: {'current_task': '<synthetic>'},
                 _read_eai_safety_status=lambda: {},
                 _read_eai_summary=lambda **kw: {'events': {'decisions': {}}, 'alerts': {}},
                 _read_eai_alerts=lambda **kw: {}, _read_eai_audit=lambda **kw: {})
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ui / 'app.py'), 'exec'), scope)
    return SimpleNamespace(app=app, scope=scope, root=tmp_path, renderer=renderer)


def client_for(app, host):
    # TestClient(client=...) is not available in older supported Starlette.
    async def with_peer(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope, client=(host, 12345))
        await app(scope, receive, send)
    return TestClient(with_peer)


def test_real_pages_and_escaping(panel):
    with client_for(panel.app, '127.0.0.1') as client:
        # Legacy positional warnings are errors, even on transitional Starlette.
        with warnings.catch_warnings():
            warnings.filterwarnings('error', category=DeprecationWarning, module=r'starlette\.templating')
            task = client.get('/tasks/new')
            assert task.status_code == 200
            assert 'action="/tasks/create"' in task.text and 'name="activate_now"' in task.text
            dashboard = client.get('/')
            assert dashboard.status_code == 200 and 'href="/tasks/new"' in dashboard.text
            assert '&lt;synthetic&gt;' in dashboard.text
            mutation = client.get('/mutations/new')
            assert mutation.status_code == 200 and 'action="/mutations/create"' in mutation.text
            missing = client.get('/acceptance-log')
            assert missing.status_code == 200 and 'Acceptance log not found' in missing.text
            reports = panel.root / 'REPORTS'
            reports.mkdir()
            (reports / 'acceptance_last.log').write_text('<script>synthetic</script>', encoding='utf-8')
            log = client.get('/acceptance-log')
            assert log.status_code == 200 and '&lt;script&gt;synthetic&lt;/script&gt;' in log.text
            assert client.get('/history/run-once/invalid').status_code == 400
            assert client.get('/history/run-once/missing.json').status_code == 404


def test_remote_denial_ignores_forwarded_header(panel):
    with client_for(panel.app, '192.0.2.3') as client:
        response = client.get('/tasks/new', headers={'X-Forwarded-For': '127.0.0.1'})
        assert response.status_code == 403
        assert 'remote access denied' in response.text and 'Status Code: 403' in response.text
        assert 'action="/tasks/create"' not in response.text


def test_render_error_is_not_retried(panel):
    calls = []
    def fail(request, name, context, status_code=200):
        calls.append(name)
        raise TypeError('synthetic renderer error')
    panel.renderer.TemplateResponse = fail
    with client_for(panel.app, '127.0.0.1') as client:
        with pytest.raises(TypeError, match='synthetic renderer error'):
            client.get('/tasks/new')
    assert calls == ['task_builder.html']
