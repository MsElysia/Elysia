"""Contained legacy actions cannot reach state or providers; all fixtures are inert."""
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from test_control_panel_restricted_runtime import _auth, _panel


LEGACY = [
    "/api/operator/ack-question", "/api/control/pause", "/api/control/resume",
    "/api/memory/snapshot", "/api/memory/rebuild-vector", "/api/prompts/evolve",
    "/api/wallet/accounts", "/api/harvest-report", "/api/research-proposal",
    "/api/speak", "/api/tasks/submit", "/api/gaps/create",
]
PRIVILEGED = ["/api/autonomy/execute-cycle", "/api/control/dream-cycle", "/api/learning/start"]
HANDLERS = [
    "pauseLoop", "resumeLoop", "ackOperatorQuestion", "speakMessage", "submitTask",
    "addWalletAccount", "runHarvestReport", "runResearchProposal", "runPromptEvolution",
    "triggerDreamCycle", "startLearning", "toggleAutonomy",
]


@pytest.mark.parametrize("contained", [True, False])
def test_inert_loop_boundary(contained):
    panel = _panel(None, config={"contained_startup": contained})
    calls = []
    panel.orchestrator.elysia_loop = SimpleNamespace(
        pause=lambda: calls.append("pause"), resume=lambda: calls.append("resume"))
    client = panel.app.test_client()
    for action in ("pause", "resume"):
        response = client.post("/api/control/" + action)
        assert response.status_code == (403 if contained else 200)
    assert calls == ([] if contained else ["pause", "resume"])


@pytest.mark.parametrize("path", LEGACY + PRIVILEGED)
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("host,peer,auth", [
    ("127.0.0.1", "127.0.0.1", "missing"),
    ("127.0.0.1", "127.0.0.1", "valid"),
    ("127.0.0.1", "127.0.0.1", "wrong"),
    ("127.0.0.1", "192.0.2.5", "valid"),
    ("0.0.0.0", "127.0.0.1", "valid"),
])
def test_contained_denial_before_payload_or_state(monkeypatch, path, enabled, host, peer, auth):
    from flask import Request

    panel = _panel(None, host=host, config={"contained_startup": True,
                                         "autonomy_config": {"enabled": enabled}})
    headers = {} if auth == "missing" else _auth(panel)
    if auth == "wrong":
        headers["X-Elysia-Token"] = "incorrect"

    def forbidden(*args, **kwargs):
        pytest.fail("disabled operation accessed payload, autonomy configuration or state")

    class ConfigOnly:
        config = panel.orchestrator.config

        def __getattr__(self, name):
            forbidden(name)

    panel.orchestrator = ConfigOnly()
    monkeypatch.setattr(panel, "_autonomy_execute_enabled", forbidden)
    monkeypatch.setattr(Request, "get_json", forbidden)
    response = panel.app.test_client().post(
        path, data="not-json", content_type="application/json", headers=headers,
        environ_overrides={"REMOTE_ADDR": peer})
    assert response.status_code == 403
    body = response.get_json()
    assert body["error"] == ("contained_unavailable" if path in LEGACY else "autonomy_disabled")
    assert body["success"] is False and body["executed"] is False


def test_contained_ping_still_available():
    panel = _panel(None, config={"contained_startup": True})
    response = panel.app.test_client().get("/api/ping")
    assert response.status_code == 200 and response.get_json()["ok"] is True


def test_rendered_controls_and_direct_handlers(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for rendered UI behavior")
    panel = _panel(None, config={"contained_startup": True})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    for handler in HANDLERS:
        if handler in ("ackOperatorQuestion", "toggleAutonomy"):
            continue
        button = re.search(r'<button[^>]*onclick="' + handler + r'\(\)"[^>]*>', html)
        assert button and "disabled" in button.group()
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    helper = re.search(r"        function containedLegacyUnavailable\(\) \{.*?\n        \}", script, re.S)
    assert helper
    parts = [helper.group()]
    for handler in HANDLERS:
        fn = re.search(r"        window\." + handler + r" = function\(.*?\n        \};", script, re.S)
        assert fn, handler
        parts.append(fn.group())
    parts.append("for (const name of " + repr(HANDLERS) + ") window[name]();")
    source = tmp_path / "legacy.js"
    source.write_text(
        "const window = {}; const CONTAINED_DASHBOARD = true;\n"
        "let logs = 0; function addLog() { logs++; }\n"
        "function fetch() { throw new Error('unexpected fetch'); }\n"
        + "\n".join(parts) + "\nif (logs !== " + str(len(HANDLERS)) + ") throw new Error('missing feedback');",
        encoding="utf-8")
    subprocess.run([node, str(source)], check=True)
