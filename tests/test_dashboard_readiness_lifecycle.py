"""Real panel lifecycle with disposable state and no real server/socket."""
import threading

import pytest

from test_control_panel_restricted_runtime import _memory, _panel

from project_guardian import ui_control_panel as ui


@pytest.fixture
def panel(tmp_path, monkeypatch):
    ui.reset_dashboard_guard()
    instance = _panel(_memory(tmp_path / "memory.json"))
    monkeypatch.setattr(instance, "_check_port_available", lambda *args: True)
    # No transport unless a test supplies a synthetic response.
    def refused(*args, **kwargs):
        raise ConnectionRefusedError("synthetic no listener")
    monkeypatch.setattr(ui.socket, "create_connection", refused)
    yield instance
    instance.stop()
    thread = instance._server_thread
    assert thread is None or not thread.is_alive()
    ui.reset_dashboard_guard()


def _stall(panel, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def stalled(*args, **kwargs):
        calls.append(kwargs)
        entered.set()
        assert release.wait(10)

    monkeypatch.setattr(panel.socketio, "run", stalled)
    return entered, release, calls


def _finish(panel, release):
    release.set()
    panel._server_thread.join(timeout=2)
    assert not panel._server_thread.is_alive()


def _fast_wait(panel, monkeypatch):
    wait = panel._wait_for_server_ready
    monkeypatch.setattr(panel, "_wait_for_server_ready", lambda timeout, **kwargs: wait(0.08, **kwargs))


def test_timeout_and_server_exit_never_claim_readiness(panel, monkeypatch):
    entered, release, calls = _stall(panel, monkeypatch)
    try:
        # Exercise the real two-second timeout.
        panel.start(source="synthetic")
        assert entered.is_set()
        assert panel.running
        assert not panel.is_ready()
        assert not panel._server_ready.is_set()
        panel.start(source="duplicate")
        assert len(calls) == 1
    finally:
        _finish(panel, release)
    assert not panel.running
    assert not panel.is_ready()
    assert not panel._server_ready.is_set()
    assert not ui._dashboard_started


def test_late_verified_http_probe_and_normal_exit(panel, monkeypatch):
    entered, release, calls = _stall(panel, monkeypatch)
    _fast_wait(panel, monkeypatch)
    try:
        panel.start()
        assert entered.is_set() and not panel.is_ready()
        # No ordinary test-client ping may promote readiness or expose marker.
        client = panel.app.test_client()
        assert client.get("/api/ping").headers.get("X-Elysia-Dashboard-Attempt") is None
        assert not panel._server_ready.is_set()

        probe_headers = {"X-Elysia-Readiness-Probe": "1"}
        assert client.get("/api/ping", headers=probe_headers,
                          environ_base={"REMOTE_ADDR": "192.0.2.3"}).headers.get(
                              "X-Elysia-Dashboard-Attempt") is None
        assert client.get("/api/ping", headers=probe_headers,
                          base_url="http://example.invalid").headers.get(
                              "X-Elysia-Dashboard-Attempt") is None

        # Synthetic HTTP transport: response must originate at this instance's
        # actual local ping handler and contain the matching per-attempt marker.
        class Response:
            status = 200
            marker = "unrelated-listener"

            def getheader(self, name):
                assert name == "X-Elysia-Dashboard-Attempt"
                return self.marker

        class Connection:
            def __init__(self, host, port, timeout):
                assert host == "127.0.0.1" and port == panel.port
                assert 0 < timeout <= 0.5

            def request(self, method, path, headers):
                assert method == "GET" and path == "/api/ping"
                self.result = client.get(path, headers=headers)

            def getresponse(self):
                return Response()

            def close(self):
                pass

        monkeypatch.setattr(ui.http.client, "HTTPConnection", Connection)
        assert not panel.is_ready()  # A different service listening is not proof.
        Response.marker = None
        assert not panel.is_ready()  # A generic 200 is not proof.
        Response.status = 503
        Response.marker = panel._server_attempt
        assert not panel.is_ready()

        def own_response(connection):
            response = Response()
            response.status = connection.result.status_code
            response.marker = connection.result.headers.get("X-Elysia-Dashboard-Attempt")
            return response

        monkeypatch.setattr(Connection, "getresponse", own_response)
        assert panel.is_ready()
        assert panel._server_ready.is_set()
    finally:
        _finish(panel, release)
    assert not panel.running and not panel.is_ready()
    assert not panel._server_ready.is_set() and not ui._dashboard_started


def test_error_and_retry(panel, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("synthetic binding failure")

    monkeypatch.setattr(panel.socketio, "run", fail)
    panel.start()
    panel._server_thread.join(2)
    assert panel._server_error == "synthetic binding failure"
    assert not panel.running and not panel.is_ready()
    assert not ui._dashboard_started
    entered, release, calls = _stall(panel, monkeypatch)
    _fast_wait(panel, monkeypatch)
    try:
        panel.start()
        assert entered.is_set() and panel.running
        assert panel._server_error is None
        assert not panel.is_ready()
    finally:
        _finish(panel, release)


def test_stop_keeps_guard_until_exit_and_other_panel_cannot_release_it(panel, monkeypatch, tmp_path):
    entered, release, calls = _stall(panel, monkeypatch)
    _fast_wait(panel, monkeypatch)
    other = _panel(_memory(tmp_path / "other.json"))
    monkeypatch.setattr(other, "_check_port_available", lambda *args: True)
    try:
        panel.start()
        assert entered.is_set()
        owner = ui._dashboard_owner
        other.stop()
        assert ui._dashboard_owner == owner
        panel.stop()
        assert not panel.running and not panel.is_ready()
        assert ui._dashboard_started
        other.start()
        panel.start()
        assert other._server_thread is None
        assert len(calls) == 1
    finally:
        _finish(panel, release)
    assert not ui._dashboard_started
    _fast_wait(other, monkeypatch)
    entered2, release2, _ = _stall(other, monkeypatch)
    try:
        other.start()
        assert entered2.is_set()
        assert ui._dashboard_owner != owner
        # An old completion cannot clear the new owner.
        panel._finish_server_attempt(owner, "stale")
        assert other.running and ui._dashboard_started
    finally:
        _finish(other, release2)


def test_server_thread_start_failure_releases_guard(panel, monkeypatch):
    class FailedThread:
        def __init__(self, **kwargs):
            pass

        def start(self):
            raise RuntimeError("synthetic thread start failure")

        def is_alive(self):
            return False

    monkeypatch.setattr(ui.threading, "Thread", FailedThread)
    with pytest.raises(RuntimeError, match="synthetic thread start failure"):
        panel.start()
    assert not panel.running and not panel.is_ready()
    assert not ui._dashboard_started


def test_real_contained_core_status_and_verifier_agree(tmp_path):
    """Real core, real Flask status routes, synthetic server/probe only."""
    import os
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    state = tmp_path / "state"
    state.mkdir()
    probe = r"""
import sys, threading
from pathlib import Path
def audit(event, args):
    if event in ("socket.connect", "socket.bind", "socket.getaddrinfo",
                 "socket.gethostbyname", "subprocess.Popen", "os.system", "os.posix_spawn"):
        raise PermissionError("contained test denies " + event)
sys.addaudithook(audit)
from project_guardian.contained_startup import start_contained_guardian
from project_guardian.guardian_singleton import reset_singleton
from project_guardian.startup_verification import verify_guardian_startup
before = {t.ident for t in threading.enumerate()}
guardian, cfg = start_contained_guardian(Path(sys.argv[1]), ui_enabled=True)
panel = guardian.ui_panel
entered, release, listening = threading.Event(), threading.Event(), threading.Event()
def stalled(*args, **kwargs):
    entered.set()
    assert release.wait(15)
panel.socketio.run = stalled
panel._check_port_available = lambda *args: True
panel._probe_server_ready = lambda host, port, attempt: listening.is_set()
client = panel.app.test_client()
headers = {"X-Elysia-Identity": "dashboard-operator",
           "X-Elysia-Token": panel._dashboard_operator_token()}
def check(expected):
    assert panel.is_ready() is expected
    assert guardian.get_startup_operational_state()["dashboard_ready"] is expected
    response = client.get("/api/status", headers=headers)
    assert response.status_code == 200, response.get_json()
    detail = response.get_json()
    assert detail["system"]["operational_state"]["dashboard_ready"] is expected
    assert detail["system"]["initialized"] is guardian._initialized is True
    assert detail["system"]["running"] is guardian._running is True
    assert detail["loop"]["running"] is guardian.elysia_loop.running is False
    assert detail["loop"]["paused"] is guardian.elysia_loop.paused
    minimal = client.get("/api/status").get_json()
    assert minimal["detail_level"] == "minimal"
    assert minimal["system"] == {"initialized": True, "running": True}
    assert client.get("/api/status", headers={"X-Elysia-Identity": "dashboard-operator",
        "X-Elysia-Token": "wrong"}).status_code == 401
    summary = verify_guardian_startup(guardian)
    checks = {item["name"] for item in summary["checks"]}
    assert ("dashboard_not_ready" in checks) is (not expected), checks
try:
    check(False)
    guardian.start_ui_panel()
    assert entered.is_set() and panel.running
    check(False)
    listening.set()
    check(True)
    release.set()
    panel._server_thread.join(2)
    assert not panel._server_thread.is_alive()
    check(False)
finally:
    release.set()
    if panel._server_thread is not None:
        panel._server_thread.join(2)
    guardian.shutdown()
    reset_singleton()
assert {t.ident for t in threading.enumerate()} == before
"""
    env = {key: value for key, value in os.environ.items()
           if key in {"PATH", "SystemRoot", "SYSTEMROOT", "WINDIR",
                      "COMSPEC", "PATHEXT", "LD_LIBRARY_PATH", "PYTHONPATH"}}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), TMPDIR=str(tmp_path),
               TMP=str(tmp_path), TEMP=str(tmp_path), PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join([str(root), env.get("PYTHONPATH", "")]))
    result = subprocess.run([sys.executable, "-c", probe, str(state)], cwd=tmp_path,
                            env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr


def test_stale_positive_probe_cannot_mark_retried_attempt_ready(panel, monkeypatch):
    _fast_wait(panel, monkeypatch)
    entered, release, _ = _stall(panel, monkeypatch)
    first_probe, unblock = threading.Event(), threading.Event()
    outcomes = []

    def probe(host, port, attempt):
        if threading.current_thread().name == "stale-probe-test":
            first_probe.set()
            assert unblock.wait(5)
            return True
        return False

    monkeypatch.setattr(panel, "_probe_server_ready", probe)
    worker = threading.Thread(target=lambda: outcomes.append(panel.is_ready()), name="stale-probe-test")
    try:
        panel.start()
        old_attempt = panel._server_attempt
        worker.start()
        assert first_probe.wait(2)
        _finish(panel, release)
        entered2, release2, _ = _stall(panel, monkeypatch)
        try:
            panel.start()
            assert entered2.is_set() and panel._server_attempt != old_attempt
            unblock.set()
            worker.join(2)
            assert outcomes == [False]
            assert not panel._server_ready.is_set()
            assert panel.running and not panel.is_ready()
        finally:
            _finish(panel, release2)
    finally:
        release.set()
        unblock.set()
        if worker.ident is not None:
            worker.join(2)
        if panel._server_thread is not None:
            panel._server_thread.join(2)
