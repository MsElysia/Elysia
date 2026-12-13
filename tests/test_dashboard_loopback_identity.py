"""Exercise exact dashboard peer identity policy and real denial rendering."""
import ast
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient


@pytest.fixture
def panel():
    ui = Path(__file__).resolve().parents[1] / 'project_guardian/ui'
    tree = ast.parse((ui / 'app.py').read_text(encoding='utf-8'))
    names = {'_render_template', 'is_loopback', 'local_only_middleware'}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    app = FastAPI()
    calls = []
    scope = dict(app=app, templates=Jinja2Templates(directory=str(ui / 'templates')),
                 FASTAPI_AVAILABLE=True, Request=Request, HTMLResponse=HTMLResponse, Dict=Dict, Any=Any)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ui / 'app.py'), 'exec'), scope)

    @app.get('/probe')
    async def probe():
        calls.append('reached')
        return HTMLResponse('local handler reached')

    return app, scope['is_loopback'], calls


@pytest.mark.parametrize('host, allowed', [
    ('127.0.0.1', True), ('::1', True), ('localhost', True),
    ('192.0.2.3', False), ('2001:db8::3', False), ('0.0.0.0', False),
    ('127.0.0.2', False), ('::ffff:127.0.0.1', False),
    ('127.0.0.1:8000', False), ('localhost:garbage', False),
    ('[::1]:8000', False), ('127.0.0.1:evil', False),
    (' 127.0.0.1 ', False), ('LOCALHOST', False), ('', False), (None, False),
])
def test_exact_peer_identity(panel, host, allowed):
    app, guard, calls = panel

    async def peer(scope, receive, send):
        if scope['type'] == 'http':
            scope = dict(scope, client=None if host is None else (host, 12345))
        await app(scope, receive, send)

    with TestClient(peer) as client:
        response = client.get('/probe', headers={'Host': 'localhost', 'X-Forwarded-For': '127.0.0.1',
                                                  'X-Real-IP': '::1', 'Forwarded': 'for=127.0.0.1'})
    if allowed:
        assert response.status_code == 200
        assert calls == ['reached']
    else:
        assert response.status_code == 403
        assert 'remote access denied' in response.text
        assert 'Status Code: 403' in response.text
        assert calls == []
    assert guard(host) is allowed
