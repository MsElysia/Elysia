"""Real Flask routes; configuration, network, and accounts are entirely inert."""
import builtins
import contextlib
import io
import json
from pathlib import Path
import socket
import subprocess
from types import SimpleNamespace

import pytest

from project_guardian.ui_control_panel import UIControlPanel
from project_guardian import auto_learning


ROUTES = [
    ("/api/learning/settings", {"use_headless_browser": False}, "use_headless_browser", False),
    ("/api/learning/link-facebook", {"token": ""}, "facebook_access_token", ""),
    ("/api/learning/link-twitter", {"token": ""}, "twitter_bearer_token", ""),
]


def _panel(tmp_path, contained, host):
    owner = SimpleNamespace(config={
        "contained_startup": contained,
        "disposable_root": str(tmp_path),
        "autonomy_config": {"enabled": False},
    })
    return UIControlPanel(orchestrator=owner, host=host, port=5000)


def _headers(panel, identity):
    if identity == "missing":
        return {}
    return {
        "X-Elysia-Identity": "wrong-identity" if identity == "wrong_identity" else "dashboard-operator",
        "X-Elysia-Token": "invalid" if identity == "wrong_token" else panel._dashboard_operator_token(),
    }


@pytest.fixture
def inert_config(monkeypatch):
    """Intercept config access without reading a real account token or writing a file."""
    calls = []
    initial = {
        "use_headless_browser": True,
        "facebook_access_token": "inert-placeholder-facebook",
        "twitter_bearer_token": "inert-placeholder-twitter",
        "other_setting": "preserved",
    }
    config = Path(__file__).resolve().parents[1] / "config" / "auto_learning.json"
    original_open = builtins.open
    original_path_open = Path.open

    def load():
        calls.append(("load",))
        return dict(initial)

    @contextlib.contextmanager
    def file_buffer():
        out = io.StringIO()
        yield out
        calls.append(("write", json.loads(out.getvalue())))

    def opens(file, mode="r", *args, **kwargs):
        if isinstance(file, (str, Path)) and Path(file) == config:
            calls.append(("open", mode))
            assert mode == "w"
            return file_buffer()
        if any(c in mode for c in "wax+"):
            calls.append(("unexpected_write",))
            raise AssertionError("unexpected file write")
        return original_open(file, mode, *args, **kwargs)

    def path_open(path, mode="r", *args, **kwargs):
        if path == config or any(c in mode for c in "wax+"):
            return opens(path, mode, *args, **kwargs)
        return original_path_open(path, mode, *args, **kwargs)

    def mkdir(path, *args, **kwargs):
        calls.append(("mkdir", path))
        assert path == config.parent
        # No actual directory creation.

    def forbidden(*args, **kwargs):
        calls.append(("external_action",))
        raise AssertionError("no network or process execution")

    monkeypatch.setattr(auto_learning, "load_learning_config", load)
    monkeypatch.setattr(builtins, "open", opens)
    monkeypatch.setattr(Path, "open", path_open)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket.socket, "bind", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    return calls, initial


@pytest.mark.parametrize("route,payload,key,value", ROUTES)
@pytest.mark.parametrize("contained,host,peer,identity,expected,error", [
    (True, "127.0.0.1", "127.0.0.1", "missing", 401, "unauthorized"),
    (True, "127.0.0.1", "127.0.0.1", "wrong_token", 401, "unauthorized"),
    (True, "127.0.0.1", "127.0.0.1", "wrong_identity", 401, "unauthorized"),
    (True, "127.0.0.1", "127.0.0.1", "valid", 403, "contained_immutable"),
    (False, "127.0.0.1", "127.0.0.1", "missing", 401, "unauthorized"),
    (False, "127.0.0.1", "127.0.0.1", "wrong_token", 401, "unauthorized"),
    (False, "127.0.0.1", "127.0.0.1", "wrong_identity", 401, "unauthorized"),
    (False, "127.0.0.1", "192.0.2.3", "valid", 403, "forbidden"),
    (True, "127.0.0.1", "192.0.2.3", "valid", 403, "forbidden"),
    (False, "0.0.0.0", "127.0.0.1", "valid", 403, "forbidden"),
])
def test_blocked_learning_change_never_accesses_config(
    tmp_path, inert_config, route, payload, key, value, contained, host, peer, identity, expected, error
):
    panel = _panel(tmp_path, contained, host)
    calls, _ = inert_config
    calls.clear()
    headers = {**_headers(panel, identity), "X-Forwarded-For": "127.0.0.1", "X-Real-IP": "::1"}
    response = panel.app.test_client().post(
        route, json=payload, headers=headers, environ_base={"REMOTE_ADDR": peer}
    )
    assert calls == [], "blocked request reached configuration or external action"
    assert response.status_code == expected
    assert response.get_json()["error"] == error
    assert response.get_json()["success"] is False


@pytest.mark.parametrize("route,payload,key,value", ROUTES)
def test_authenticated_noncontained_loopback_preserves_configuration_contract(
    tmp_path, inert_config, route, payload, key, value
):
    panel = _panel(tmp_path, False, "127.0.0.1")
    calls, initial = inert_config
    calls.clear()
    response = panel.app.test_client().post(route, json=payload, headers=_headers(panel, "valid"))
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["success"] is True
    # Entire write is captured in memory; no real token, linked account or disk write.
    assert [call[0] for call in calls] == ["mkdir", "load", "open", "write"]
    expected = dict(initial)
    expected[key] = value
    assert calls[-1][1] == expected


@pytest.mark.parametrize("contained,host,disabled", [
    (True, "127.0.0.1", True),
    (False, "0.0.0.0", True),
    (False, "127.0.0.1", False),
])
def test_dashboard_learning_controls_reflect_session(tmp_path, contained, host, disabled):
    import re

    panel = _panel(tmp_path, contained, host)
    html = panel.app.test_client().get("/").get_data(as_text=True)
    for key in ("learning-headless", "link-fb-token", "link-twitter-token"):
        tag = re.search(r'<input[^>]+id="' + key + r'"[^>]*>', html).group()
        assert bool(re.search(r"\sdisabled(?:\s|>)", tag)) is disabled
    for name in ("saveLinkFacebook", "saveLinkTwitter"):
        tag = re.search(r'<button[^>]+onclick="' + name + r'\(\)"[^>]*>', html).group()
        assert bool(re.search(r"\sdisabled(?:\s|>)", tag)) is disabled


def test_browser_learning_handlers_use_existing_auth_and_do_not_submit_when_blocked():
    import re
    import shutil

    from project_guardian.ui_control_panel import CONTROL_PANEL_TEMPLATE

    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    source = CONTROL_PANEL_TEMPLATE
    functions = []
    for name in ("restrictedHeaders", "restrictedReady"):
        functions.append(re.search(r"        function " + name + r"\(\) \{.*?\n        \}", source, re.S).group())
    for name in ("saveLearningHeadless", "saveLinkFacebook", "saveLinkTwitter"):
        functions.append(re.search(r"        window\." + name + r" = function\(.*?\n        \};", source, re.S).group())
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const src = fs.readFileSync(0, 'utf8');
for (const [contained, identity, token, expected] of [
    [true, 'dashboard-operator', 'inert', 0],
    [false, '', '', 0],
    [false, 'dashboard-operator', 'inert', 3]
]) {
    const requests = [];
    const ctx = {
        CONTAINED_DASHBOARD: contained, RESTRICTED_IDENTITY: identity, RESTRICTED_TOKEN: token,
        window: {}, document: {getElementById: () => ({value: ''})},
        addLog: () => {},
        fetch: (url, opts) => {
            requests.push({url, opts});
            return Promise.resolve({json: () => Promise.resolve({success: false})});
        }
    };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    ctx.window.saveLearningHeadless(false);
    ctx.window.saveLinkFacebook();
    ctx.window.saveLinkTwitter();
    assert.equal(requests.length, expected);
    for (const {opts} of requests) {
        assert.equal(opts.headers['X-Elysia-Identity'], identity);
        assert.equal(opts.headers['X-Elysia-Token'], token);
    }
}
"""
    result = subprocess.run([node, "-e", harness], input="\n".join(functions),
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
