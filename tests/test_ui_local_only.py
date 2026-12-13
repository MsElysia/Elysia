"""Local-only dashboard acceptance using explicit ASGI peer identities."""
import importlib
import json

import pytest

pytest.importorskip('fastapi')
from fastapi.testclient import TestClient

# Do not disguise a broken application import as a missing optional framework.
ui = importlib.import_module('project_guardian.ui.app')


@pytest.fixture
def panel(tmp_path, monkeypatch):
    assert ui.FASTAPI_AVAILABLE, getattr(ui, 'FASTAPI_IMPORT_ERROR', None)
    reports = tmp_path / 'REPORTS'
    reports.mkdir()
    (tmp_path / 'config').mkdir()
    (tmp_path / 'CONTROL.md').write_text('CURRENT_TASK: TASK-SYNTHETIC\n', encoding='utf-8')
    (reports / 'acceptance_last.json').write_text(json.dumps({
        'status': 'pass', 'exit_code': 0, 'timestamp': '2026-01-01T00:00:00Z'
    }), encoding='utf-8')
    monkeypatch.setattr(ui, 'project_root', tmp_path)
    monkeypatch.setattr(ui.review_queue, 'queue_file', reports / 'review_queue.jsonl')
    monkeypatch.setattr(ui.approval_store, 'store_file', reports / 'approval_store.json')
    # Isolate unrelated EAI data readers, while exercising actual route bodies,
    # control/report reads, middleware and Jinja templates.
    monkeypatch.setattr(ui, '_read_eai_safety_status', lambda: {})
    monkeypatch.setattr(ui, '_read_eai_summary', lambda **kw: {'events': {'decisions': {}}, 'alerts': {}})
    monkeypatch.setattr(ui, '_read_eai_alerts', lambda **kw: {})
    monkeypatch.setattr(ui, '_read_eai_audit', lambda **kw: {})
    monkeypatch.setenv('UI_BIND_HOST', '127.0.0.1')
    return ui.app


def client_for(app, host):
    # ASGI scope override works even on versions without TestClient(client=...).
    async def with_peer(scope, receive, send):
        if scope['type'] == 'http':
            scope = dict(scope, client=None if host is None else (host, 12345))
        await app(scope, receive, send)
    return TestClient(with_peer)


@pytest.mark.parametrize('host, expected', [
    ('127.0.0.1', True), ('::1', True), ('localhost', True),
    ('127.0.0.1:8000', False), ('[::1]:8000', False), ('localhost:8000', False),
    ('192.168.1.5', False), ('10.0.0.2', False), ('172.16.0.1', False),
    ('8.8.8.8', False), ('', False), (None, False),
])
def test_loopback_guard(host, expected):
    assert ui.is_loopback(host) is expected


@pytest.mark.parametrize('host', ['127.0.0.1', '::1', 'localhost'])
def test_allowed_peer_dashboard_and_status(panel, host):
    with client_for(panel, host) as client:
        dashboard = client.get('/')
        assert dashboard.status_code == 200
        assert 'Local-only UI is enforced' in dashboard.text
        assert 'TASK-SYNTHETIC' in dashboard.text
        assert 'href="/tasks/new"' in dashboard.text
        status = client.get('/api/status')
        assert status.status_code == 200
        data = status.json()
        assert data['local_only_enforced'] is True
        assert data['current_task'] == 'TASK-SYNTHETIC'
        assert data['pending_reviews'] == 0
        assert data['acceptance_status'] == 'pass'
        assert data['acceptance_exit_code'] == 0
        assert data['bind_host_warning'] is False


@pytest.mark.parametrize('bind_host, warning', [('127.0.0.1', False), ('::1', False), ('0.0.0.0', True)])
def test_bind_host_warning(panel, monkeypatch, bind_host, warning):
    monkeypatch.setenv('UI_BIND_HOST', bind_host)
    with client_for(panel, '127.0.0.1') as client:
        dashboard = client.get('/')
        assert dashboard.status_code == 200
        assert ('UI_BIND_HOST is set to' in dashboard.text) is warning
        status = client.get('/api/status')
        assert status.status_code == 200
        assert status.json()['bind_host_warning'] is warning
        assert status.json()['local_only_enforced'] is True


@pytest.mark.parametrize('host', ['192.0.2.3', '2001:db8::3', None])
def test_denied_peer_real_error_page(panel, monkeypatch, host):
    def forbidden_read():
        pytest.fail('Denied peer reached a dashboard/status handler')
    monkeypatch.setattr(ui, '_read_control_md', forbidden_read)
    headers = {'Host': 'localhost', 'X-Forwarded-For': '127.0.0.1',
               'X-Real-IP': '::1', 'Forwarded': 'for=127.0.0.1'}
    with client_for(panel, host) as client:
        for path in ('/', '/api/status'):
            response = client.get(path, headers=headers)
            assert response.status_code == 403
            assert 'text/html' in response.headers['content-type']
            assert 'Local-only UI: remote access denied' in response.text
            assert 'Status Code: 403' in response.text
            assert 'href="/"' in response.text
            assert 'TASK-SYNTHETIC' not in response.text
