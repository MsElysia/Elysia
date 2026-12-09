"""The dashboard labels a failed acceptance run from the real API body."""

import base64
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import textwrap
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import uvicorn
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape
from websocket import create_connection

ROOT = Path(__file__).resolve().parents[1]
CHROME = shutil.which("google-chrome") or shutil.which("google-chrome-stable")

STUB = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import sys
    from pathlib import Path
    args = sys.argv[1:]
    if "-File" not in args:
        sys.stderr.write("missing -File\\n")
        raise SystemExit(99)
    script = Path(args[args.index("-File") + 1])
    code = 0
    for line in script.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if low.startswith("exit "):
            code = int(stripped.split()[1])
        elif low.startswith("stderr:"):
            sys.stderr.write(stripped.split(":", 1)[1].strip() + "\\n")
        elif stripped and not stripped.startswith("#"):
            sys.stdout.write(stripped + "\\n")
    raise SystemExit(code)
    """
)


def _load_dashboard_app():
    """Load the real FastAPI app without importing GuardianCore."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    if "project_guardian.ui.app" in sys.modules:
        return sys.modules["project_guardian.ui.app"].app
    try:
        from project_guardian.ui.app import app
        return app
    except ImportError as exc:
        if "module_activity" not in str(exc):
            raise
    pkg = sys.modules.get("project_guardian")
    if pkg is None:
        pkg = types.ModuleType("project_guardian")
        pkg.__path__ = [str(ROOT / "project_guardian")]
        sys.modules["project_guardian"] = pkg
    elif not getattr(pkg, "__path__", None):
        pkg.__path__ = [str(ROOT / "project_guardian")]
    from project_guardian.ui.app import app
    return app


def _install_powershell(tmp_path, monkeypatch):
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "powershell"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(stub_dir) + os.pathsep + os.environ.get("PATH", ""))
    return stub_dir


def _seed_script(tmp_path, script_text):
    scripts = tmp_path / "scripts"
    scripts.mkdir(exist_ok=True)
    script = scripts / "acceptance.ps1"
    script.write_text(script_text, encoding="utf-8")
    return script


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _render_dashboard():
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "project_guardian" / "ui" / "templates")),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template("dashboard.html")
    return template.render(
        current_task="NONE",
        pending_count=0,
        last_acceptance=None,
        acceptance_status=None,
        acceptance_exit_code=None,
        last_run_once=None,
        run_once_status=None,
        eai_safety={
            "enabled": False,
            "autonomous_deployment_policy": "deny",
            "review_threshold": 0,
            "deny_threshold": 0,
            "lineage_records": 0,
            "audit_events": 0,
        },
        eai_summary={
            "events": {
                "total": 0,
                "decisions": {"deny": 0, "review": 0},
                "high_risk": 0,
            },
            "alerts": {"new_or_updated": 0, "resolved_in_window": 0},
            "top_flags": [],
            "top_actors": [],
        },
        eai_alerts={"alerts": []},
        eai_audit={"events": []},
        bind_host_warning=False,
        bind_host="127.0.0.1",
    )


class _Proxy(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, html, upstream):
        self.html = html.encode("utf-8")
        self.upstream = upstream
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        if self.path.split("?", 1)[0] != "/":
            self.send_error(404)
            return
        body = self.server.html
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        payload = self.rfile.read(length)
        request = urllib.request.Request(
            self.server.upstream + self.path,
            data=payload,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read()
                status = response.status
                content_type = response.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as exc:
            body = exc.read()
            status = exc.code
            content_type = exc.headers.get("Content-Type", "application/json")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Chrome:
    def __init__(self, tmp_path):
        if not CHROME:
            raise RuntimeError("google-chrome is not installed")
        self.port = _free_port()
        self.profile = tmp_path / "chrome-profile"
        self.proc = subprocess.Popen(
            [
                CHROME,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--remote-allow-origins=*",
                f"--remote-debugging-port={self.port}",
                f"--user-data-dir={self.profile}",
                "--window-size=1280,900",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.ws = None

    def close(self):
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(timeout=5)

    def _ready(self):
        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/json/version", timeout=1
        ) as response:
            return response.status == 200

    def connect(self, url):
        for _ in range(50):
            try:
                if self._ready():
                    break
            except Exception:
                pass
            if self.proc.poll() is not None:
                raise RuntimeError("chrome exited before the debug port opened")
            time.sleep(0.1)
        else:
            raise RuntimeError("chrome debug port did not open")
        encoded = urllib.parse.quote(url, safe="")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/json/new?{encoded}",
            method="PUT",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            target = json.loads(response.read().decode("utf-8"))
        self.ws = create_connection(target["webSocketDebuggerUrl"], timeout=20)
        self._msg_id = 0
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("Page.navigate", {"url": url})
        for _ in range(50):
            state = self.evaluate("document.readyState")
            if state == "complete" and self.evaluate(
                "!!document.querySelector('button[onclick=\"runAcceptance()\"]')"
            ):
                return
            time.sleep(0.1)
        raise RuntimeError("dashboard page did not finish loading")

    def call(self, method, params=None):
        self._msg_id += 1
        message_id = self._msg_id
        self.ws.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") == message_id:
                if "error" in message:
                    raise RuntimeError(message["error"])
                return message.get("result", {})

    def evaluate(self, expression, await_promise=False):
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
            },
        )
        if result.get("exceptionDetails"):
            raise RuntimeError(result["exceptionDetails"])
        return result.get("result", {}).get("value")

    def click_acceptance(self):
        text = self.evaluate(
            """
            (async () => {
              const button = document.querySelector('button[onclick="runAcceptance()"]');
              button.click();
              const output = document.getElementById('output-content');
              const started = Date.now();
              while (Date.now() - started < 8000) {
                const text = output.textContent || '';
                if (text && !text.startsWith('Running acceptance')) {
                  document.getElementById('acceptance-output').scrollIntoView({block: 'center'});
                  return {
                    heading: document.querySelector('#acceptance-output h2').textContent,
                    text
                  };
                }
                await new Promise(resolve => setTimeout(resolve, 50));
              }
              return {
                heading: document.querySelector('#acceptance-output h2').textContent,
                text: output.textContent
              };
            })()
            """,
            await_promise=True,
        )
        return text

    def screenshot(self, path):
        image = self.call("Page.captureScreenshot", {"format": "png"})
        path.write_bytes(base64.b64decode(image["data"]))


def test_acceptance_label_uses_live_result(tmp_path, monkeypatch):
    app = _load_dashboard_app()
    module = sys.modules["project_guardian.ui.app"]
    monkeypatch.setattr(module, "project_root", tmp_path)
    stub_dir = _install_powershell(tmp_path, monkeypatch)
    script = _seed_script(
        tmp_path,
        "api_key: fictional-secret-value\nstderr: fictional acceptance failed\nexit 3\n",
    )
    client = TestClient(app, client=("127.0.0.1", 50000))
    preview = client.post("/control/run-acceptance")
    assert preview.status_code == 200
    preview_body = preview.json()
    assert preview_body["status"] == "completed"
    assert preview_body["success"] is False
    assert preview_body["exit_code"] == 3
    assert "fictional-secret-value" not in preview_body["stdout"]
    assert "api_key: [REDACTED]" in preview_body["stdout"]

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if getattr(server, "started", False):
                break
            thread.join(0.05)
        assert server.started
        api_port = server.servers[0].sockets[0].getsockname()[1]
        proxy = _Proxy(_render_dashboard(), f"http://127.0.0.1:{api_port}")
        proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        proxy_thread.start()
        page = f"http://127.0.0.1:{proxy.server_address[1]}/"
        chrome = _Chrome(tmp_path)
        try:
            chrome.connect(page)
            failed = chrome.click_acceptance()
            assert failed["heading"] == "Acceptance failed"
            assert failed["text"].startswith("Acceptance failed\n")
            assert "Acceptance completed" not in failed["text"]
            assert "Exit Code: 3" in failed["text"]
            assert "fictional acceptance failed" in failed["text"]
            assert "fictional-secret-value" not in failed["text"]
            assert "api_key: [REDACTED]" in failed["text"]
            assert failed["text"] != (
                "Exit Code: 3\n\nSTDOUT:\napi_key: [REDACTED]\n\nSTDERR:\nfictional acceptance failed\n"
            )
            artifact_dir = Path(os.environ.get("ACCEPTANCE_LABEL_ARTIFACTS", tmp_path))
            artifact_dir.mkdir(parents=True, exist_ok=True)
            chrome.screenshot(artifact_dir / "acceptance-failed.png")

            script.write_text("exit 0\n", encoding="utf-8")
            passed = chrome.click_acceptance()
            assert passed["heading"] == "Acceptance completed"
            assert passed["text"].startswith("Acceptance completed\n")
            assert "Acceptance failed" not in passed["text"]
            assert "Exit Code: 0" in passed["text"]
            assert passed["text"] != failed["text"]
            chrome.screenshot(artifact_dir / "acceptance-completed.png")

            monkeypatch.setenv(
                "PATH",
                os.pathsep.join(
                    part for part in os.environ.get("PATH", "").split(os.pathsep) if part != str(stub_dir)
                ),
            )
            missing_binary = chrome.click_acceptance()
            assert missing_binary["heading"] == "Acceptance failed"
            assert missing_binary["text"].startswith("Acceptance failed\n")
            assert "powershell" in missing_binary["text"]
            assert "Acceptance completed" not in missing_binary["text"]

            script.unlink()
            monkeypatch.setenv("PATH", str(stub_dir) + os.pathsep + os.environ.get("PATH", ""))
            missing_script = chrome.click_acceptance()
            assert missing_script["heading"] == "Acceptance failed"
            assert "acceptance.ps1 not found" in missing_script["text"]

            # The route's timeout is 300 seconds. This calls the page function with
            # that response shape instead of waiting out a live timeout.
            timeout_text = chrome.evaluate(
                "acceptanceResultText({status: 'timeout', message: 'Acceptance script timed out after 5 minutes'})"
            )
            assert timeout_text.startswith("Acceptance failed\n")
            assert "Acceptance script timed out after 5 minutes" in timeout_text
            assert "Acceptance completed" not in timeout_text
            assert "Exit Code:" not in timeout_text
        finally:
            chrome.close()
            proxy.shutdown()
    finally:
        server.should_exit = True
        thread.join(2)
