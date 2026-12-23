"""Dashboard port selection, attempt-bound readiness and worker error capture."""
from contextlib import contextmanager
import socket
import threading
from unittest.mock import Mock

import pytest

from test_control_panel_restricted_runtime import _memory, _panel
from test_dashboard_readiness_lifecycle import _stall, _finish
from project_guardian import ui_control_panel as ui


MARKER = "X-Elysia-Dashboard-Attempt"
PROBE = {"X-Elysia-Readiness-Probe": "1", "Connection": "close"}


def _assert_inactive(panel):
    assert panel._server_thread is None or not panel._server_thread.is_alive()
    assert not panel.running
    assert not panel.is_ready()
    assert not panel._server_ready.is_set()
    assert panel._server_attempt is None
    assert not ui._dashboard_started and ui._dashboard_owner is None


@pytest.fixture
def listening_panel(tmp_path, monkeypatch):
    # Do not hide a leak from a preceding test by resetting a live guard.
    assert not ui._dashboard_started and ui._dashboard_owner is None
    assert not any(t.name == "UIControlPanel-Server" for t in threading.enumerate())
    ui.reset_dashboard_guard()
    panel = _panel(_memory(tmp_path / "memory.json"))

    class RefusedConnection:
        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1" and port == panel.port
            assert 0 < timeout <= 0.5

        def request(self, method, path, headers):
            assert method == "GET" and path == "/api/ping" and headers == PROBE
            raise ConnectionRefusedError("synthetic unavailable listener")

        def close(self):
            pass

    # Never contact a real HTTP listener, including during an error race.
    monkeypatch.setattr(ui.http.client, "HTTPConnection", RefusedConnection)
    try:
        yield panel
    finally:
        thread = panel._server_thread
        if thread is not None:
            thread.join(5)
        _assert_inactive(panel)
        assert not any(t.name == "UIControlPanel-Server" for t in threading.enumerate())
        ui.reset_dashboard_guard()


@pytest.fixture
def occupied_port():
    # Ask the OS for an isolated loopback port; don't assume 5000 or a
    # particular high port is free on an operator's machine.
    for _ in range(10):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            if port > 65526:
                continue  # Reserve room for the ten-port fallback range.
            listener.listen(1)
            yield port
            return
    pytest.fail("could not reserve a loopback port with room for fallback")


@contextmanager
def _held_server(panel, monkeypatch):
    entered, release, calls = _stall(panel, monkeypatch)
    try:
        yield entered, release, calls
    finally:
        _finish(panel, release)


def _probe_transport(panel, monkeypatch, entered, release, *, wrong_first=False):
    """Only substitute HTTP transport; positive proof comes from the real ping."""
    observed = []

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1" and port == panel._actual_port == panel.port
            assert 0 < timeout <= 0.5

        def request(self, method, path, headers):
            assert method == "GET" and path == "/api/ping" and headers == PROBE
            assert entered.wait(5) and not release.is_set()
            attempt = panel._server_attempt
            assert attempt and ui._dashboard_owner == attempt and panel.running
            # Every probe before the verified response must see unready state.
            assert not panel._server_ready.is_set()
            client = panel.app.test_client()
            assert client.get(path).headers.get(MARKER) is None
            self.result = client.get(path, headers=headers)
            assert self.result.status_code == 200
            assert self.result.headers.get(MARKER) == attempt
            self.marker = ("unrelated-listener" if wrong_first and not observed
                           else self.result.headers[MARKER])
            observed.append((attempt, self.marker))

        def getresponse(self):
            self.status = self.result.status_code
            return self

        def getheader(self, name):
            assert name == MARKER
            return self.marker

        def close(self):
            pass

    monkeypatch.setattr(ui.http.client, "HTTPConnection", Connection)
    return observed


def _start_and_join(panel, monkeypatch):
    """Port tests exercise real start selection, not fabricated readiness."""
    run = Mock()
    monkeypatch.setattr(panel.socketio, "run", run)
    panel.start(debug=False, source="test")
    panel._server_thread.join(5)
    run.assert_called_once_with(panel.app, host=panel.host, port=panel.port,
                                debug=False, use_reloader=False,
                                allow_unsafe_werkzeug=True)
    assert panel._server_error is None
    _assert_inactive(panel)


class TestDashboardListening:
    def test_port_fallback_when_requested_port_occupied(self, listening_panel,
                                                       occupied_port, monkeypatch):
        panel = listening_panel
        panel.port = occupied_port
        _start_and_join(panel, monkeypatch)
        assert panel.port != occupied_port
        assert occupied_port + 1 <= panel.port <= occupied_port + 9
        assert panel._actual_port == panel.port
        assert panel._check_port_available(panel.host, panel.port)

    def test_server_ready_only_after_verified_current_attempt(self, listening_panel,
                                                             monkeypatch):
        panel = listening_panel
        monkeypatch.setattr(panel, "_check_port_available", lambda *_: True)
        with _held_server(panel, monkeypatch) as (entered, release, calls):
            observed = _probe_transport(panel, monkeypatch, entered, release,
                                        wrong_first=True)
            panel.start(debug=False, source="test")
            attempt = panel._server_attempt
            assert attempt and ui._dashboard_owner == attempt and ui._dashboard_started
            assert entered.is_set() and len(calls) == 1
            assert panel._server_thread.is_alive() and panel.running
            # A mismatched marker must cause another probe, not readiness.
            assert observed == [(attempt, "unrelated-listener"), (attempt, attempt)]
            assert panel.is_ready() and panel._server_ready.is_set()
            assert panel._server_error is None
        _assert_inactive(panel)
        assert panel._server_error is None

    def test_server_error_captured_and_retry(self, listening_panel, monkeypatch):
        panel = listening_panel
        monkeypatch.setattr(panel, "_check_port_available", lambda *_: True)
        failed_attempts = []

        def fail(*args, **kwargs):
            failed_attempts.append(panel._server_attempt)
            raise OSError("Port already in use")

        monkeypatch.setattr(panel.socketio, "run", fail)
        # Worker errors are captured asynchronously, not raised from start().
        panel.start(debug=False, source="test")
        failed_thread = panel._server_thread
        failed_thread.join(5)
        assert len(failed_attempts) == 1 and failed_attempts[0]
        assert panel._server_error == "Port already in use"
        _assert_inactive(panel)

        with _held_server(panel, monkeypatch) as (entered, release, calls):
            observed = _probe_transport(panel, monkeypatch, entered, release)
            panel.start(debug=False, source="test_retry")
            attempt = panel._server_attempt
            assert attempt and attempt != failed_attempts[0]
            assert ui._dashboard_started and ui._dashboard_owner == attempt
            assert panel._server_thread is not failed_thread and panel._server_thread.is_alive()
            assert entered.is_set() and len(calls) == 1
            assert observed == [(attempt, attempt)]
            assert panel.running and panel.is_ready() and panel._server_ready.is_set()
            assert panel._server_error is None
        _assert_inactive(panel)
        assert panel._server_error is None

    def test_actual_port_stored_correctly(self, listening_panel, monkeypatch):
        panel = listening_panel
        monkeypatch.setattr(panel, "_check_port_available", lambda *_: True)
        _start_and_join(panel, monkeypatch)
        assert panel._actual_port is not None
        assert panel._actual_port == panel.port == 5000

    def test_port_availability_check(self, listening_panel):
        panel = listening_panel
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            listener.listen(1)
            assert panel._check_port_available("127.0.0.1", port) is False
        # The same OS-selected port is no longer listening after close.
        assert panel._check_port_available("127.0.0.1", port) is True

    def test_find_available_port(self, listening_panel, occupied_port):
        panel = listening_panel
        assert panel._check_port_available(panel.host, occupied_port) is False
        available = panel._find_available_port(occupied_port, max_attempts=10)
        assert available != occupied_port
        assert occupied_port + 1 <= available <= occupied_port + 9
        assert panel._check_port_available(panel.host, available) is True


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
