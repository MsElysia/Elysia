"""Ensure API closure evidence survives the runtime's bounded join."""
import threading
from types import SimpleNamespace

import pytest

from elysia.api import server as api
from elysia.config import RuntimeConfig
from elysia.runtime import ElysiaRuntime


@pytest.mark.parametrize('fail_close', [True, False])
def test_runtime_retains_api_if_close_fails_after_join(tmp_path, monkeypatch, fail_close):
    entered, release = threading.Event(), threading.Event()
    closed = threading.Event()
    close_attempts = []

    def handle_request():
        entered.set()
        assert release.wait(10), 'test failed to release synthetic request'

    def server_close():
        close_attempts.append(True)
        if fail_close and len(close_attempts) == 1:
            raise OSError('synthetic close failure')
        closed.set()

    server = SimpleNamespace(handle_request=handle_request, server_close=server_close)
    monkeypatch.setattr(api, 'make_server', lambda *a, **kw: server)
    monkeypatch.setattr(api.RuntimeAPIServer, '_setup_routes', lambda self: None)
    runtime = ElysiaRuntime(RuntimeConfig(proposals_root=tmp_path, enable_api=False,
                                          enable_webscout=False))
    # Exercise the real runtime stop and API worker methods; no real API starts.
    owned_api = api.RuntimeAPIServer(runtime.get_status, runtime.event_bus)
    runtime.api_server = owned_api
    runtime._initialized = runtime._running = True
    owned_api.start()
    worker = owned_api._thread

    def proposal_shutdown_barrier():
        # API.stop has returned after its bounded join. Force worker completion
        # before runtime examines its final cleanup state.
        assert worker.is_alive()
        release.set()
        worker.join(2)
        assert not worker.is_alive()

    runtime.proposal_system = SimpleNamespace(watcher=None, shutdown=proposal_shutdown_barrier)
    try:
        assert entered.wait(2)
        runtime.stop()
        assert not worker.is_alive()
        assert not runtime._running
        assert close_attempts == [True]
        if fail_close:
            assert not closed.is_set()
            assert owned_api._server is server
            assert runtime.api_server is owned_api
            assert runtime._cleanup_pending
            assert not any(e['type'] == 'stopped' for e in runtime.event_bus.get_recent_events())
            with pytest.raises(RuntimeError, match='cleanup'):
                runtime.start()
            # The synthetic barrier is one-shot; the next stop retries close.
            runtime.proposal_system.shutdown = lambda: None
            runtime.stop()
            assert close_attempts == [True, True]
        assert closed.is_set()
        assert owned_api._server is None
        assert runtime.api_server is None
        assert not runtime._cleanup_pending
        assert [e['type'] for e in runtime.event_bus.get_recent_events()] == ['stopped']
    finally:
        release.set()
        worker.join(2)
        if runtime.proposal_system is not None:
            runtime.proposal_system.shutdown = lambda: None
        owned_api.stop()
        runtime.stop()
