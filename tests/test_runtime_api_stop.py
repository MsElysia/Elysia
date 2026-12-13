"""Exercise real API lifecycle methods with synthetic servers only (no sockets)."""
import threading

import pytest

from elysia.api import server as api
from elysia.config import RuntimeConfig
from elysia.events import EventBus
from elysia.runtime import ElysiaRuntime


class SyntheticServer:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.closed = threading.Event()
        self.timeout = 0.2

    def serve_forever(self):
        # Old implementation; release in finally so regression never leaks threads.
        self.entered.set()
        self.release.wait(10)

    def shutdown(self):
        self.release.set()

    def handle_request(self):
        self.entered.set()
        self.release.wait(self.timeout)

    def server_close(self):
        self.closed.set()


def test_delayed_api_creation_recovers_runtime(tmp_path, monkeypatch):
    creating, allow_creation = threading.Event(), threading.Event()
    first, second = SyntheticServer(), SyntheticServer()
    calls = []

    def make_server(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            creating.set()
            allow_creation.wait(10)
            return first
        return second

    monkeypatch.setattr(api, 'make_server', make_server)
    monkeypatch.setattr('elysia.runtime.setup_logging', lambda **kw: None)
    runtime = ElysiaRuntime(RuntimeConfig(proposals_root=tmp_path, enable_api=True, enable_webscout=False))
    monkeypatch.setattr(runtime, '_load_api_keys', lambda: None)
    monkeypatch.setattr(runtime, '_init_architect', lambda: None)
    runtime.start()
    old = runtime.api_server
    worker = old._thread
    try:
        assert creating.wait(2)
        runtime.stop()
        assert not runtime.get_status()['running']
        assert worker.is_alive()
        with pytest.raises(RuntimeError, match='cleanup'):
            runtime.start()
        allow_creation.set()
        worker.join(2)
        assert not worker.is_alive()
        assert first.closed.is_set()
        assert not first.entered.is_set()
        runtime.stop()
        runtime.start()
        assert runtime.api_server is not old
        assert second.entered.wait(2)
        runtime.stop()
        assert second.closed.is_set()
    finally:
        allow_creation.set()
        first.release.set()
        second.release.set()
        worker.join(2)
        runtime.stop()


def test_interrupt_after_thread_launch_is_recoverable(monkeypatch):
    created = SyntheticServer()
    monkeypatch.setattr(api, 'make_server', lambda *a, **kw: created)
    server = api.RuntimeAPIServer(lambda: {}, EventBus())
    original = threading.Thread.start

    def interrupted(thread):
        original(thread)
        raise KeyboardInterrupt

    with monkeypatch.context() as context:
        context.setattr(threading.Thread, 'start', interrupted)
        with pytest.raises(KeyboardInterrupt):
            server.start()
    worker = server._thread
    try:
        server.stop()
        assert not worker.is_alive()
        assert not server.running
        # Creation may have been cancelled before opening the synthetic server.
        assert not created.entered.is_set() or created.closed.is_set()
    finally:
        created.release.set()
        worker.join(2)
        server.stop()


def test_failed_creation_does_not_leave_running_flag(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError('synthetic bind failure')
    monkeypatch.setattr(api, 'make_server', fail)
    server = api.RuntimeAPIServer(lambda: {}, EventBus())
    original = threading.Thread.start

    def finish_before_return(thread):
        original(thread)
        thread.join(2)

    with monkeypatch.context() as context:
        context.setattr(threading.Thread, 'start', finish_before_return)
        server.start()
    assert not server.running
    assert not server._thread.is_alive()
    created = SyntheticServer()
    monkeypatch.setattr(api, 'make_server', lambda *a, **kw: created)
    try:
        server.start()
        assert created.entered.wait(2)
        assert server.running
        server.stop()
        assert created.closed.is_set()
        assert not server._thread.is_alive()
    finally:
        created.release.set()
        server.stop()


def test_live_request_worker_blocks_restart_until_exit(monkeypatch):
    created = SyntheticServer()
    def blocked_request():
        created.entered.set()
        created.release.wait(10)
    created.handle_request = blocked_request
    monkeypatch.setattr(api, 'make_server', lambda *a, **kw: created)
    server = api.RuntimeAPIServer(lambda: {}, EventBus())
    server.stop()
    server.start()
    worker = server._thread
    try:
        assert created.entered.wait(2)
        server.start()
        assert server._thread is worker
        server.stop()
        assert worker.is_alive()
        assert not server.running
        with pytest.raises(RuntimeError, match='stopping'):
            server.start()
        created.release.set()
        worker.join(2)
        server.stop()
        assert not worker.is_alive() and created.closed.is_set()
        server.stop()
    finally:
        created.release.set()
        worker.join(2)
        server.stop()
