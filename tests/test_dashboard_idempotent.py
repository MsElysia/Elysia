"""Offline, instance-specific dashboard launch and readiness contract.

The server and HTTP transport are the only substituted boundaries. A held
server call is an active attempt, not evidence of listening. Positive probes
receive their marker from the actual Flask route on the current panel.
"""
import logging
import socket
import threading
from unittest.mock import Mock

import pytest

from artifact_policy_harness import artifact_sandbox
from test_control_panel_restricted_runtime import _memory, _panel
from project_guardian import ui_control_panel as ui

WAIT = 5
MARKER = "X-Elysia-Dashboard-Attempt"
PROBE = {"X-Elysia-Readiness-Probe": "1"}


class HeldServer:
    def __init__(self, panel, monkeypatch):
        self.panel = panel
        self.entered = threading.Event()
        self.release = threading.Event()
        self.threads = []
        self.run = Mock(side_effect=self._run)
        monkeypatch.setattr(panel.socketio, "run", self.run)

    def _run(self, app, **kwargs):
        self.threads.append(threading.current_thread())
        assert app is self.panel.app
        assert kwargs == dict(host=self.panel.host, port=self.panel.port, debug=False,
                              use_reloader=False, allow_unsafe_werkzeug=True)
        self.entered.set()
        if not self.release.wait(3 * WAIT):
            raise AssertionError("test did not release held server")

    def finish(self):
        self.release.set()
        for thread in self.threads:
            thread.join(WAIT)
            assert not thread.is_alive()


class DashboardCase:
    def __init__(self, project, storage, monkeypatch):
        self.project, self.storage, self.monkeypatch = project, storage, monkeypatch
        self.panels, self.servers, self.callers = [], [], []
        self.by_port = {}
        self.mode = "own"
        self.other = None
        self.stale = None
        self.probe_entered = threading.Event()
        self.probe_release = threading.Event()
        self.block_probe = False

    def panel(self):
        panel = _panel(_memory(self.storage / f"dashboard-{len(self.panels)}.json"),
                       config={"contained_startup": True, "disposable_root": str(self.project)})
        panel.port = 9996 + len(self.panels)
        self.panels.append(panel)
        self.by_port[panel.port] = panel
        self.monkeypatch.setattr(panel, "_check_port_available", Mock(return_value=True))
        return panel

    def hold(self, panel):
        held = HeldServer(panel, self.monkeypatch)
        self.servers.append(held)
        return held

    def transport(self, host, port, timeout):
        assert host == "127.0.0.1" and port in self.by_port and 0 < timeout <= 0.5
        panel = self.by_port[port]
        case = self

        class Connection:
            def request(self, method, path, headers):
                assert method == "GET" and path == "/api/ping"
                assert headers == {**PROBE, "Connection": "close"}
                if case.mode == "refused":
                    raise ConnectionRefusedError("synthetic listener unavailable")
                # A server attempt must actually reach its held run boundary.
                held = next(s for s in reversed(case.servers) if s.panel is panel)
                assert held.entered.wait(WAIT) and not held.release.is_set()
                if case.block_probe:
                    case.probe_entered.set()
                    assert case.probe_release.wait(WAIT)
                chosen = case.other if case.mode == "foreign" else panel
                probe = {} if case.mode == "generic" else headers
                self.response = chosen.app.test_client().get(path, headers=probe)
                self.marker = (case.stale if case.mode == "stale"
                               else self.response.headers.get(MARKER))
                self.status = 503 if case.mode == "wrong-status" else self.response.status_code

            def getresponse(self):
                return self

            def getheader(self, name):
                assert name == MARKER
                return self.marker

            def close(self):
                pass

        return Connection()

    def cleanup(self):
        self.probe_release.set()
        for held in self.servers:
            held.release.set()
        for caller in self.callers:
            caller.join(WAIT)
            assert not caller.is_alive()
        for held in self.servers:
            held.finish()
        for panel in self.panels:
            thread = panel._server_thread
            if thread is not None:
                thread.join(WAIT)
                assert not thread.is_alive()
        # Also catch an unexpected extra server even if a panel reference
        # was replaced by a duplicate launch.
        assert not any(t.name == "UIControlPanel-Server" for t in threading.enumerate())
        assert not ui._dashboard_started and ui._dashboard_owner is None


@pytest.fixture
def dashboard_case(artifact_sandbox, monkeypatch):
    _, project, _, storage = artifact_sandbox
    assert not any(t.name == "UIControlPanel-Server" for t in threading.enumerate())
    assert not ui._dashboard_started and ui._dashboard_owner is None
    ui.reset_dashboard_guard()
    case = DashboardCase(project, storage, monkeypatch)
    denied_dns = []

    def reject_dns(*args, **kwargs):
        denied_dns.append(True)
        raise AssertionError("Unexpected dashboard host resolution")

    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
        monkeypatch.setattr(socket, name, reject_dns)
    monkeypatch.setattr(ui.http.client, "HTTPConnection", case.transport)
    try:
        yield case
    finally:
        # Never reset the module guard or undo the transport/socket tripwires
        # while any server or start caller is alive.
        case.cleanup()
        ui.reset_dashboard_guard()
        assert denied_dns == []


def assert_active(panel, held, *, ready):
    assert held.entered.is_set() and held.run.call_count == 1
    assert panel._check_port_available.call_count == 1
    assert panel._server_thread.is_alive()
    assert panel.running and panel._server_attempt is not None
    assert ui._dashboard_started and ui._dashboard_owner == panel._server_attempt
    assert panel.is_ready() is ready and panel._server_ready.is_set() is ready


def assert_inactive(panel):
    assert not panel.running and not panel.is_ready()
    assert not panel._server_ready.is_set() and panel._server_attempt is None
    assert panel._server_thread is None or not panel._server_thread.is_alive()


class TestDashboardIdempotent:
    def test_dashboard_start_is_idempotent(self, dashboard_case):
        case = dashboard_case
        panel = case.panel()
        held = case.hold(panel)
        panel.start(source="test_first")
        assert_active(panel, held, ready=True)
        attempt, thread = panel._server_attempt, panel._server_thread
        panel.start(source="test_second")
        assert_active(panel, held, ready=True)
        assert panel._server_attempt == attempt and panel._server_thread is thread
        assert ui._dashboard_start_attempts == 2
        held.finish()
        assert_inactive(panel)

    def test_dashboard_start_from_multiple_instances(self, dashboard_case):
        case = dashboard_case
        first, second = case.panel(), case.panel()
        one, two = case.hold(first), case.hold(second)
        first.start(source="test_instance1")
        assert_active(first, one, ready=True)
        owner = first._server_attempt
        second.start(source="test_instance2")
        assert_active(first, one, ready=True)
        assert_inactive(second)
        two.run.assert_not_called()
        second._check_port_available.assert_not_called()
        second.stop()
        assert_active(first, one, ready=True)

        first.stop()
        assert not first.running and not first.is_ready()
        assert first._server_attempt == owner and first._server_thread.is_alive()
        assert ui._dashboard_started and ui._dashboard_owner == owner
        first.start(source="test_stopped_owner")
        second.start(source="test_blocked_other")
        assert one.run.call_count == 1 and two.run.call_count == 0
        assert_inactive(second)
        assert ui._dashboard_start_attempts == 4

        one.finish()
        assert_inactive(first)
        assert not ui._dashboard_started and ui._dashboard_owner is None
        second.start(source="test_new_owner")
        assert_active(second, two, ready=True)
        assert second._server_attempt != owner
        # A stale completion from the old panel cannot release a new owner.
        first._finish_server_attempt(owner, "synthetic stale completion")
        assert_active(second, two, ready=True)
        assert ui._dashboard_start_attempts == 5
        two.finish()
        assert_inactive(second)

    def test_dashboard_start_instrumentation(self, dashboard_case, caplog):
        case = dashboard_case
        panel = case.panel()
        held = case.hold(panel)
        with caplog.at_level(logging.INFO, logger=ui.__name__):
            panel.start(source="test_instrumentation_1")
            assert_active(panel, held, ready=True)
            attempt = panel._server_attempt
            panel.start(source="test_instrumentation_2")
            assert_active(panel, held, ready=True)
        messages = [r.getMessage() for r in caplog.records if r.name == ui.__name__]
        launches = [m for m in messages if "Server thread starting" in m]
        skips = [m for m in messages if "Active attempt; skipping" in m]
        verified = [m for m in messages if "Verified serving" in m]
        assert len(launches) == len(skips) == len(verified) == 1
        assert "attempt=1 source=test_instrumentation_1" in launches[0]
        assert skips == ["[DASHBOARD] start attempt 2 source=test_instrumentation_2 - Active attempt; skipping"]
        assert ui._dashboard_start_attempts == 2
        assert attempt not in "\n".join(messages)
        assert "X-Elysia-Token" not in "\n".join(messages)
        held.finish()
        assert_inactive(panel)

    def test_start_logs_do_not_echo_unstructured_source(self, dashboard_case, caplog):
        case = dashboard_case
        panel = case.panel()
        held = case.hold(panel)
        synthetic = "https://example.invalid/?value=synthetic-private-placeholder"
        with caplog.at_level(logging.INFO, logger=ui.__name__):
            panel.start(source=synthetic)
            assert_active(panel, held, ready=True)
            panel.start(source=synthetic)
        messages = [r.getMessage() for r in caplog.records if r.name == ui.__name__]
        assert "synthetic-private-placeholder" not in "\n".join(messages)
        assert sum("source=unclassified" in m for m in messages) == 2
        held.finish()
        assert_inactive(panel)

    @pytest.mark.parametrize("distinct", [False, True])
    def test_truly_concurrent_starts_launch_only_one_attempt(self, dashboard_case, distinct):
        case = dashboard_case
        panels = [case.panel() for _ in range(4 if distinct else 1)]
        servers = [case.hold(panel) for panel in panels]
        targets = panels if distinct else panels * 4
        barrier = threading.Barrier(5)
        case.block_probe = True
        completed, errors = [], []
        lock, skipped = threading.Lock(), threading.Event()

        def caller(index, panel):
            try:
                barrier.wait(WAIT)
                panel.start(source=f"concurrent_{index}")
                with lock:
                    completed.append(index)
                    if len(completed) == 3:
                        skipped.set()
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        for i, panel in enumerate(targets):
            t = threading.Thread(target=caller, args=(i, panel))
            case.callers.append(t)
            t.start()
        try:
            barrier.wait(WAIT)
            assert case.probe_entered.wait(WAIT)
            # The accepted caller is blocked in the real probe; the other
            # three must finish while that attempt is still active.
            assert skipped.wait(WAIT)
            assert len(completed) == 3 and not errors
            active = [held for held in servers if held.run.call_count]
            assert len(active) == 1
            owner = active[0]
            assert owner.entered.wait(WAIT) and owner.panel.running
            assert not owner.panel._server_ready.is_set()
            assert ui._dashboard_owner == owner.panel._server_attempt
            assert sum(s.run.call_count for s in servers) == 1
            assert ui._dashboard_start_attempts == 4
        finally:
            case.probe_release.set()
            for caller_thread in case.callers:
                caller_thread.join(WAIT)
        assert len(completed) == 4 and not errors
        assert_active(owner.panel, owner, ready=True)
        for panel, server in zip(panels, servers):
            if panel is not owner.panel:
                assert_inactive(panel)
                server.run.assert_not_called()
        owner.finish()
        assert_inactive(owner.panel)

    @pytest.mark.parametrize("fail", [False, True])
    def test_immediate_server_return_or_failure_clears_attempt(self, dashboard_case, monkeypatch, fail):
        case = dashboard_case
        panel = case.panel()
        case.mode = "refused"
        def immediate(*args, **kwargs):
            if fail:
                raise OSError("synthetic startup failure")
        run = Mock(side_effect=immediate)
        monkeypatch.setattr(panel.socketio, "run", run)
        panel.start(source="test_immediate")
        panel._server_thread.join(WAIT)
        assert not panel._server_thread.is_alive()
        run.assert_called_once()
        assert_inactive(panel)
        assert panel._server_error == ("synthetic startup failure" if fail else None)
        assert not ui._dashboard_started and ui._dashboard_owner is None
        case.mode = "own"
        held = case.hold(panel)
        panel.start(source="test_retry_after_exit")
        assert held.run.call_count == 1 and panel.is_ready()
        assert panel._server_error is None
        assert panel._check_port_available.call_count == 2
        held.finish()
        assert_inactive(panel)

    def test_timeout_wrong_and_stale_http_then_current_marker(self, dashboard_case):
        case = dashboard_case
        panel, other = case.panel(), case.panel()
        first = case.hold(panel)
        panel.start(source="test_old_attempt")
        assert_active(panel, first, ready=True)
        old = panel.app.test_client().get("/api/ping", headers=PROBE).headers[MARKER]
        first.finish()
        assert_inactive(panel)

        second = case.hold(panel)
        case.stale, case.mode = old, "stale"
        # Real two-second wait expires because previous marker does not match.
        panel.start(source="test_unverified_retry")
        assert second.entered.is_set() and second.run.call_count == 1
        assert panel.running and not panel.is_ready() and not panel._server_ready.is_set()
        assert panel._server_attempt != old and ui._dashboard_owner == panel._server_attempt
        current = panel._server_attempt
        panel._finish_server_attempt(old, "synthetic stale exit")
        assert panel.running and panel._server_attempt == current
        case.other, case.mode = other, "foreign"
        assert not panel.is_ready()  # Actual other-panel ping cannot prove this attempt.
        case.mode = "generic"
        assert not panel.is_ready()  # Actual generic ping has no marker.
        case.mode = "wrong-status"
        assert not panel.is_ready()  # Even a current marker on non-200 is insufficient.
        assert not panel._server_ready.is_set()
        client = panel.app.test_client()
        assert client.get("/api/ping").headers.get(MARKER) is None
        assert client.get("/api/ping", headers=PROBE, base_url="http://example.invalid").headers.get(MARKER) is None
        assert client.get("/api/ping", headers=PROBE, environ_base={"REMOTE_ADDR": "192.0.2.3"}).headers.get(MARKER) is None
        case.mode = "own"
        assert panel.is_ready() and panel._server_ready.is_set()
        second.finish()
        assert_inactive(panel)
