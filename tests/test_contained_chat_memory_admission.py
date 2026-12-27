"""Contained dashboard admission tests using only disposable synthetic memory."""
import pytest

from test_control_panel_restricted_runtime import (
    _auth, _memory, _panel, ORIGINAL, CORRECTED, OTHER_WORDING,
)


@pytest.mark.parametrize("path,body", [
    ("/api/chat", {"message": OTHER_WORDING}),
    ("/api/chat", {"message": OTHER_WORDING, "saved_facts_only": True}),
    ("/api/chat", {"message": OTHER_WORDING, "use_local_model": True,
                   "allow_calculator": True, "allow_documents_search": True}),
    ("/api/chat", None),
    ("/api/memory/search", None),
])
@pytest.mark.parametrize("bind,peer,identity,status", [
    ("127.0.0.1", "127.0.0.1", "missing", 401),
    ("127.0.0.1", "127.0.0.1", "bad_token", 401),
    ("127.0.0.1", "127.0.0.1", "bad_identity", 401),
    ("127.0.0.1", "192.0.2.3", "valid", 403),
    ("0.0.0.0", "127.0.0.1", "valid", 403),
])
def test_denial_precedes_memory_and_model(tmp_path, monkeypatch, path, body,
                                           bind, peer, identity, status):
    class Owner:
        config = {"contained_startup": True}
        @property
        def memory(self):
            pytest.fail("denied request accessed memory")
    from project_guardian.ui_control_panel import UIControlPanel
    panel = UIControlPanel(Owner(), host=bind)
    def forbidden(*args, **kwargs):
        pytest.fail("denied request reached protected state")
    monkeypatch.setattr(panel, "_restricted_adapter", forbidden)
    monkeypatch.setattr(panel, "_contained_local_model_chat", forbidden)
    monkeypatch.setattr(panel, "_conversation_store", forbidden)
    headers = {} if identity == "missing" else _auth(panel)
    if identity == "bad_token":
        headers["X-Elysia-Token"] = "incorrect"
    if identity == "bad_identity":
        headers["X-Elysia-Identity"] = "incorrect"
    headers.update({"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "::1"})
    client = panel.app.test_client()
    opts = {"headers": headers, "environ_overrides": {"REMOTE_ADDR": peer}}
    if path.endswith("search"):
        response = client.get(path, query_string={"q": "synthetic"}, **opts)
    elif body is None:
        response = client.post(path, data="not json", content_type="application/json", **opts)
    else:
        response = client.post(path, json=body, **opts)
    assert response.status_code == status
    assert response.get_json()["success"] is False


@pytest.mark.parametrize("bind,peer,host,allowed", [
    ("127.0.0.1", "127.0.0.1", "localhost", True),
    ("::1", "::1", "[::1]:5000", True),
    ("127.0.0.1", "192.0.2.3", "localhost", False),
    ("0.0.0.0", "127.0.0.1", "localhost", False),
    ("127.0.0.1", "127.0.0.1", "example.invalid", False),
])
def test_bootstrap_restricts_token_delivery(tmp_path, bind, peer, host, allowed):
    panel = _panel(_memory(tmp_path / "memory.json"), host=bind,
                   config={"contained_startup": True})
    token = panel._dashboard_operator_token()
    result = panel.app.test_client().get("/", headers={
        "Host": host, "X-Forwarded-For": "127.0.0.1", "X-Forwarded-Host": "localhost",
    }, environ_overrides={"REMOTE_ADDR": peer})
    assert result.status_code == (200 if allowed else 403)
    assert (token in result.get_data(as_text=True)) is allowed
    if allowed:
        assert "no-store" in result.headers["Cache-Control"]


def test_authenticated_reads_keep_corrected_history_and_durable_bytes(tmp_path, monkeypatch):
    path = tmp_path / "memory.json"
    config = {"contained_startup": True, "memory_filepath": str(path)}
    panel = _panel(_memory(path), config=config)
    client = panel.app.test_client()
    headers = _auth(panel)
    saved = client.post("/api/restricted/v1/facts", headers=headers,
                        json={"statement": ORIGINAL})
    assert saved.status_code == 201
    fact_id = saved.get_json()["fact"]["fact_id"]
    assert client.post(f"/api/restricted/v1/facts/{fact_id}/corrections", headers=headers,
                       json={"statement": CORRECTED}).status_code == 200
    before = path.read_bytes()
    panel = _panel(_memory(path), config=config)
    client = panel.app.test_client()
    headers = _auth(panel)
    for payload in ({"message": OTHER_WORDING},
                    {"message": OTHER_WORDING, "saved_facts_only": True}):
        response = client.post("/api/chat", headers=headers, json=payload)
        assert response.status_code == 200
        assert response.get_json()["matches"][0]["statement"] == CORRECTED
        assert ORIGINAL not in response.get_json()["reply"]
    response = client.get("/api/memory/search", headers=headers,
                          query_string={"q": "Glasshaven"})
    assert response.status_code == 200
    assert "Glasshaven" in response.get_data(as_text=True)
    history = client.get(f"/api/restricted/v1/facts/{fact_id}/history", headers=headers)
    assert [r["statement"] for r in history.get_json()["revisions"]] == [ORIGINAL, CORRECTED]
    assert path.read_bytes() == before


def test_legacy_browser_handlers_send_operator_headers(tmp_path):
    import re
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    panel = _panel(_memory(tmp_path / "memory.json"), config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    functions = []
    for name in ("sendApiChat", "searchMemories", "clearChatToolGrants", "chatToolsOpen", "sendLocalModelChat"):
        functions.append(re.search(
            r"^        window\." + name + r" = function\(\) \{.*?^        \};",
            html, re.S | re.M).group())
    for name in ("restrictedHeaders", "restrictedReady"):
        functions.append(re.search(
            r"^        function " + name + r"\(\) \{.*?^        \}",
            html, re.S | re.M).group())
    harness = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const requests = [];
const elements = {'api-chat-message': {value: 'synthetic'}, 'memory-search': {value: 'synthetic'}};
const c = {window: {}, document: {getElementById: id => elements[id] || null}, addLog() {},
    CONTAINED_DASHBOARD: true, RESTRICTED_IDENTITY: 'dashboard-operator', RESTRICTED_TOKEN: '',
    fetch: (url, opts) => { requests.push({url, opts}); return new Promise(() => {}); }};
vm.runInNewContext(fs.readFileSync(0, 'utf8'), c);
for (const fn of ['sendApiChat', 'searchMemories', 'sendLocalModelChat']) c.window[fn]();
assert.equal(requests.length, 0);
c.RESTRICTED_TOKEN = 'synthetic-credential';
for (const fn of ['sendApiChat', 'searchMemories', 'sendLocalModelChat']) c.window[fn]();
assert.deepEqual(requests.map(r => r.url), ['/api/chat', '/api/memory/search?q=synthetic', '/api/chat']);
for (const r of requests) {
    assert.equal(r.opts.headers['X-Elysia-Identity'], 'dashboard-operator');
    assert.equal(r.opts.headers['X-Elysia-Token'], 'synthetic-credential');
}
"""
    result = subprocess.run([node, "-e", harness], input="\n".join(functions),
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("script,helper", [
    ("authorized_task_execution", "_http"), ("conversation_continuity", "_http"),
    ("operator_task_control", "_http"), ("local_documents_search", "_http"),
    ("document_task_execution", "_http"), ("multi_tool_estimate", "_http"),
    ("task_step_completion", "_http"), ("dashboard_plan_progress", "http"),
    ("local_intel", "http_json"), ("capability_awareness", "http_json"),
    ("execution_evidence", "http_json"),
])
def test_disposable_windows_acceptance_chat_request_headers(monkeypatch, script, helper):
    import runpy
    import urllib.request
    from pathlib import Path
    scope = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" /
                               f"accept_{script}_windows.py"))
    seen = []
    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return b"{}"
    def offline(req, **kwargs):
        seen.append(req)
        return Response()
    monkeypatch.setattr(urllib.request, "urlopen", offline)
    assert scope[helper]("POST", "/api/chat", {"message": "synthetic"})[0] == 200
    assert scope[helper]("GET", "/api/ping")[0] == 200
    assert seen[0].get_header("X-elysia-identity") == "dashboard-operator"
    assert seen[0].get_header("X-elysia-token") == scope["TOKEN"]
    assert seen[1].get_header("X-elysia-token") is None
