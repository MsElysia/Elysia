"""Legacy learning-test route regression with entirely inert learning functions."""
import builtins
import re
import shutil
import socket
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

from project_guardian.ui_control_panel import CONTROL_PANEL_TEMPLATE, UIControlPanel


def _panel(contained, autonomy, host="127.0.0.1"):
    owner = SimpleNamespace(config={"contained_startup": contained, "autonomy_config": autonomy})
    return UIControlPanel(orchestrator=owner, host=host, port=5000)


def _headers(panel, identity):
    if identity == "missing":
        return {}
    return {
        "X-Elysia-Identity": "wrong" if identity == "wrong_identity" else "dashboard-operator",
        "X-Elysia-Token": "wrong" if identity == "wrong_token" else panel._dashboard_operator_token(),
    }


@pytest.fixture
def inert_learning(monkeypatch):
    """Replace the module before route import; no real source/provider is accessed."""
    calls = []
    module = ModuleType("project_guardian.auto_learning")

    def fetch(topic, limit):
        calls.append(("fetch", topic, limit))
        return [{"text": "Synthetic text one"}, {"text": "Synthetic text two"}]

    def compress(text, llm, module_name):
        calls.append(("compress", text, module_name))
        assert llm is None
        return "Synthetic compression"

    module.fetch_reddit = fetch
    module.compress_with_llm = compress
    monkeypatch.setitem(sys.modules, module.__name__, module)
    original_import = builtins.__import__

    def tracked_import(name, *args, **kwargs):
        if name == module.__name__:
            calls.append(("import",))
        return original_import(name, *args, **kwargs)

    def forbidden(*args, **kwargs):
        calls.append(("external_operation",))
        raise AssertionError("external operation forbidden")

    monkeypatch.setattr(builtins, "__import__", tracked_import)
    for name in ("connect", "connect_ex", "bind"):
        monkeypatch.setattr(socket.socket, name, forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    return calls


@pytest.mark.parametrize("contained,autonomy,host,peer,identity,status,error", [
    (True, {"enabled": False}, "127.0.0.1", "127.0.0.1", "missing", 403, "contained_immutable"),
    (True, {"enabled": False}, "127.0.0.1", "127.0.0.1", "valid", 403, "contained_immutable"),
    (True, {"enabled": True}, "127.0.0.1", "127.0.0.1", "valid", 403, "contained_immutable"),
    (True, {"enabled": True}, "127.0.0.1", "127.0.0.1", "wrong_token", 403, "contained_immutable"),
    (False, {"enabled": False}, "127.0.0.1", "127.0.0.1", "valid", 403, "autonomy_disabled"),
    (False, {}, "127.0.0.1", "127.0.0.1", "valid", 403, "autonomy_state_missing_enabled"),
    (False, {"enabled": "true"}, "127.0.0.1", "127.0.0.1", "valid", 403, "autonomy_disabled"),
    (False, None, "127.0.0.1", "127.0.0.1", "valid", 403, "autonomy_state_invalid"),
    (False, {"enabled": True}, "127.0.0.1", "127.0.0.1", "missing", 401, "unauthorized"),
    (False, {"enabled": True}, "127.0.0.1", "127.0.0.1", "wrong_identity", 401, "unauthorized"),
    (False, {"enabled": True}, "127.0.0.1", "127.0.0.1", "wrong_token", 401, "unauthorized"),
    (False, {"enabled": True}, "127.0.0.1", "192.0.2.3", "valid", 403, "forbidden"),
    (False, {"enabled": True}, "0.0.0.0", "127.0.0.1", "valid", 403, "forbidden"),
])
def test_blocked_learning_test_never_imports_or_invokes_learning(
    inert_learning, contained, autonomy, host, peer, identity, status, error
):
    panel = _panel(contained, autonomy, host)
    inert_learning.clear()
    response = panel.app.test_client().post(
        "/api/learning/test-reddit",
        headers={**_headers(panel, identity), "X-Forwarded-For": "127.0.0.1", "X-Real-IP": "::1"},
        environ_base={"REMOTE_ADDR": peer},
    )
    assert inert_learning == [], "denied learning test reached import/fetch/compress"
    assert response.status_code == status
    body = response.get_json()
    assert body["success"] is False and body["error"] == error
    assert body.get("executed", False) is False


def test_explicitly_authorized_noncontained_loopback_preserves_inert_contract(inert_learning):
    panel = _panel(False, {"enabled": True})
    inert_learning.clear()
    response = panel.app.test_client().post("/api/learning/test-reddit", headers=_headers(panel, "valid"))
    assert response.status_code == 200
    body = response.get_json()
    assert body["success"] is True and body["result"]["data"]["posts_processed"] == 2
    assert inert_learning == [
        ("import",), ("fetch", "MachineLearning", 3),
        ("compress", "Synthetic text one", "summarizer"),
        ("compress", "Synthetic text two", "summarizer"),
    ]


@pytest.mark.parametrize("contained,host,disabled", [
    (True, "127.0.0.1", True),
    (False, "0.0.0.0", True),
    (False, "127.0.0.1", False),
])
def test_dashboard_button_is_disabled_when_action_unavailable(contained, host, disabled):
    panel = _panel(contained, {"enabled": True}, host)
    html = panel.app.test_client().get("/").get_data(as_text=True)
    tag = re.search(r'<button[^>]+onclick="testRedditLearning\(\)"[^>]*>', html).group()
    assert bool(re.search(r"\sdisabled(?:\s|>)", tag)) is disabled


def test_browser_handler_uses_existing_auth_and_never_submits_when_contained():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    functions = []
    for name in ("restrictedHeaders", "restrictedReady"):
        functions.append(re.search(r"        function " + name + r"\(\) \{.*?\n        \}", CONTROL_PANEL_TEMPLATE, re.S).group())
    functions.append(re.search(r"        window\.testRedditLearning = function\(.*?\n        \};", CONTROL_PANEL_TEMPLATE, re.S).group())
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const src = fs.readFileSync(0, 'utf8');
for (const [contained, identity, token, expected] of [
    [true, 'dashboard-operator', 'inert', 0],
    [false, '', '', 0],
    [false, 'dashboard-operator', 'inert', 1]
]) {
    const requests = [];
    const ctx = {
        CONTAINED_DASHBOARD: contained, RESTRICTED_IDENTITY: identity, RESTRICTED_TOKEN: token,
        window: {}, document: {getElementById: () => ({style: {}})},
        addLog: () => {},
        fetch: (url, opts) => {
            requests.push({url, opts});
            return Promise.resolve({json: () => Promise.resolve({success: false})});
        }
    };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    ctx.window.testRedditLearning();
    assert.equal(requests.length, expected);
    for (const {url,opts} of requests) {
        assert.equal(url, '/api/learning/test-reddit');
        assert.equal(opts.headers['X-Elysia-Identity'], identity);
        assert.equal(opts.headers['X-Elysia-Token'], token);
    }
}
"""
    result = subprocess.run([node, "-e", harness], input="\n".join(functions),
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


def test_containment_precedes_autonomy_config_resolution(inert_learning):
    panel = _panel(True, {"enabled": True})
    inert_learning.clear()

    def forbidden_config():
        inert_learning.append(("autonomy_config",))
        raise AssertionError("contained learning test must not consult autonomy config")

    panel.orchestrator._load_autonomy_config = forbidden_config
    response = panel.app.test_client().post("/api/learning/test-reddit", headers=_headers(panel, "valid"))
    assert response.status_code == 403
    assert response.get_json()["error"] == "contained_immutable"
    assert inert_learning == []
