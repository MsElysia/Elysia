"""Deterministic, offline lifecycle tests of the actual unified runtime/EventBus."""
import threading
from types import SimpleNamespace

import pytest

from elysia import runtime as runtime_module
from elysia.config import RuntimeConfig
from elysia.events import EventBus


class WorkerStub:
    """Real inert worker with the same lifecycle/thread shape as optional services."""
    def __init__(self, runtime, kind):
        self.runtime = runtime
        self.kind = kind
        self._running = False
        self._thread = None
        self._background_thread = None
        self.stop_event = threading.Event()
        self.fail_start = None
        self.fail_stop = None
        self.starts = 0
        self.stops = 0
        self.observations = []

    @property
    def running(self):
        return self._running

    @property
    def worker(self):
        return self._background_thread if self.kind == "webscout" else self._thread

    def start(self):
        self.starts += 1
        self.observations.append((self.runtime.get_status()["running"],
                                  len(events(self.runtime, "heartbeat"))))
        if self.fail_start == "before":
            raise RuntimeError(f"{self.kind} startup fault")
        self.stop_event.clear()
        worker = threading.Thread(target=self.stop_event.wait, daemon=True)
        if self.kind == "webscout":
            self._background_thread = worker
        else:
            self._thread = worker
        self._running = True
        worker.start()
        if self.fail_start == "after":
            raise RuntimeError(f"{self.kind} startup fault")

    start_background_loop = start

    def stop(self):
        self.stops += 1
        if self.fail_stop == "raise":
            raise RuntimeError(f"{self.kind} cleanup fault")
        self._running = False
        if self.fail_stop == "live":
            return
        self.force_stop()

    def force_stop(self):
        self._running = False
        self.stop_event.set()
        if self.worker and self.worker.is_alive():
            self.worker.join(2)


def events(runtime, kind):
    return [e for e in runtime.event_bus.get_recent_events(200)
            if e["source"] == "runtime" and e["type"] == kind]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    # The worker must reach its first wait (or emit before that wait) before
    # Thread.start returns. BASE therefore definitely samples false, without
    # scheduling sleeps; a gated worker can safely wait for startup commit.
    arrived = threading.Event()
    first_sample = threading.Event()
    main = threading.current_thread()
    fault = SimpleNamespace(thread_start=None)

    class ObservedEvent(threading.Event):
        def wait(self, timeout=None):
            if threading.current_thread() is not main:
                arrived.set()
            return super().wait(timeout)

    class ObservedThread(threading.Thread):
        def start(self):
            if fault.thread_start == "before":
                raise RuntimeError("heartbeat startup fault")
            arrived.clear()
            super().start()
            assert arrived.wait(2), "heartbeat worker did not reach first wait"
            if fault.thread_start == "after":
                raise RuntimeError("heartbeat startup fault")

    # Only the runtime's own thread/event constructors are instrumented.
    # Other modules (including stubs) still use real threading directly.
    monkeypatch.setattr(runtime_module, "threading", SimpleNamespace(
        Event=ObservedEvent, Thread=ObservedThread, RLock=threading.RLock,
        Lock=threading.Lock, current_thread=threading.current_thread))
    monkeypatch.setattr(runtime_module, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_load_api_keys",
                        lambda self: None)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_init_architect",
                        lambda self: None)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_init_proposal_system",
                        lambda self: None)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_init_api_server",
                        lambda self: None)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_init_webscout",
                        lambda self: None)
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("network prohibited"))
    monkeypatch.setattr("socket.socket.bind", lambda *a, **k: pytest.fail("listener prohibited"))

    cfg = RuntimeConfig(proposals_root=tmp_path / "proposals", enable_api=False,
                        enable_webscout=False)
    rt = runtime_module.ElysiaRuntime(cfg)
    assert isinstance(rt.event_bus, EventBus)
    rt.event_bus.subscribe(lambda event: first_sample.set() if
                           (event.source, event.type) == ("runtime", "heartbeat") else None)
    stubs = []
    def optional(kind):
        stub = WorkerStub(rt, kind)
        stubs.append(stub)
        if kind == "api":
            rt.api_server = stub
        else:
            rt.webscout = stub
        return stub

    data = SimpleNamespace(rt=rt, fault=fault, optional=optional, sampled=first_sample,
                           stubs=stubs)
    yield data
    # Always retire BASE/donor leaked synthetic workers without relying on
    # the code under test to implement the correct failure behavior.
    fault.thread_start = None
    for stub in stubs:
        stub.fail_start = stub.fail_stop = None
    try:
        rt.stop()
    except RuntimeError:
        pass
    rt._heartbeat_stop.set()
    if hasattr(rt, "_heartbeat_ready"):
        rt._heartbeat_ready.set()
    if rt._heartbeat_thread and rt._heartbeat_thread.is_alive():
        rt._heartbeat_thread.join(2)
    for stub in stubs:
        stub.force_stop()


@pytest.mark.parametrize("optionals", [(), ("api",), ("webscout",), ("api","webscout")])
def test_first_heartbeat_is_committed_and_restart_is_clean(rig, optionals):
    rt = rig.rt
    for kind in optionals:
        rig.optional(kind)
    rt.start()
    assert rig.sampled.wait(2)
    assert rt.get_status()["running"] is True
    assert events(rt, "heartbeat")[0]["payload"]["running"] is True
    assert all(s.observations == [(False, 0)] for s in rig.stubs)
    first_thread = rt._heartbeat_thread
    rt.start()
    assert rt._heartbeat_thread is first_thread and len(events(rt, "started")) == 1
    rt.stop()
    assert not first_thread.is_alive()
    assert not rt.get_status()["running"]
    assert all(not s.worker.is_alive() for s in rig.stubs)
    rig.sampled.clear()
    rt.start()
    assert rig.sampled.wait(2) and rt._heartbeat_thread is not first_thread
    assert events(rt, "heartbeat")[-1]["payload"]["running"] is True
    assert len(events(rt,"started")) == 2 and len(events(rt,"stopped")) == 1
    assert all(s.starts == 2 for s in rig.stubs)


@pytest.mark.parametrize("phase", ["before","after"])
def test_heartbeat_start_failure_is_not_running_and_can_retry(rig, phase):
    rt = rig.rt
    rig.fault.thread_start = phase
    with pytest.raises(RuntimeError, match="heartbeat startup fault"):
        rt.start()
    assert not rt.get_status()["running"]
    assert not events(rt, "started") and not events(rt, "heartbeat")
    assert rt._heartbeat_thread is None or not rt._heartbeat_thread.is_alive()
    rig.fault.thread_start = None
    rt.start()
    assert rig.sampled.wait(2)
    assert rt.get_status()["running"] and events(rt,"heartbeat")[0]["payload"]["running"]


@pytest.mark.parametrize("kind", ["api","webscout"])
@pytest.mark.parametrize("phase", ["before","after"])
def test_optional_start_failure_rolls_back_and_retries(rig, kind, phase):
    rt = rig.rt
    api = rig.optional("api")
    scout = rig.optional("webscout")
    failed = api if kind == "api" else scout
    failed.fail_start = phase
    with pytest.raises(RuntimeError, match=f"{kind} startup fault"):
        rt.start()
    assert not rt.get_status()["running"]
    assert not events(rt,"started") and not events(rt,"heartbeat")
    assert rt._heartbeat_thread is None or not rt._heartbeat_thread.is_alive()
    assert all(s.worker is None or not s.worker.is_alive() for s in rig.stubs)
    if kind == "api":
        assert scout.starts == scout.stops == 0
    failed.fail_start = None
    rt.start()
    assert rig.sampled.wait(2)
    assert rt.get_status()["running"] and events(rt,"heartbeat")[0]["payload"]["running"]
    assert api.running and scout.running
    assert len(events(rt,"started")) == 1


@pytest.mark.parametrize("cleanup_fault", ["raise","live"])
def test_cleanup_failure_preserves_primary_error_and_blocks_new_start(rig, cleanup_fault):
    rt = rig.rt
    api = rig.optional("api")
    scout = rig.optional("webscout")
    api.fail_stop = cleanup_fault
    scout.fail_start = "after"
    with pytest.raises(RuntimeError, match="webscout startup fault"):
        rt.start()
    assert not rt.get_status()["running"] and not events(rt,"started")
    assert not scout.worker.is_alive() and api.worker.is_alive()
    starts = api.starts, scout.starts
    scout.fail_start = None
    with pytest.raises(RuntimeError, match="cleanup"):
        rt.start()
    assert (api.starts, scout.starts) == starts
    api.fail_stop = None
    rt.stop()
    assert not api.worker.is_alive()
    rt.start()
    assert rig.sampled.wait(2) and rt.get_status()["running"]


def test_cli_uses_actual_lifecycle_and_stops_on_interrupt(rig, monkeypatch):
    from elysia import cli
    rt = rig.rt
    monkeypatch.setattr(cli, "ElysiaRuntime", lambda cfg: rt)
    monkeypatch.setattr(cli, "load_runtime_config", lambda **kwargs: rt.config)
    def interrupt(seconds):
        assert rig.sampled.wait(2)
        raise KeyboardInterrupt
    monkeypatch.setattr(cli, "time", SimpleNamespace(sleep=interrupt))
    cli.main(["run","--no-api","--no-webscout"])
    assert events(rt,"heartbeat")[0]["payload"]["running"]
    assert not rt.get_status()["running"] and not rt._heartbeat_thread.is_alive()
    assert len(events(rt,"started")) == len(events(rt,"stopped")) == 1


def test_failed_heartbeat_start_retries_without_false_running(rig, monkeypatch):
    """Distinguish the rejected early-running donor from the unmodified base."""
    rt = rig.rt
    def fail():
        raise RuntimeError("before heartbeat creation")
    with monkeypatch.context() as patch:
        patch.setattr(rt, "_start_heartbeat", fail)
        with pytest.raises(RuntimeError, match="before heartbeat creation"):
            rt.start()
    after_failure = rt.get_status()["running"]
    rt.start()
    emitter = rt._heartbeat_thread
    assert (after_failure, emitter is not None and emitter.is_alive()) == (False, True)
    assert rig.sampled.wait(2)


def test_initialized_proposal_watcher_rollback_and_restart(rig, tmp_path):
    rt = rig.rt
    rt.init()
    watcher = WorkerStub(rt, "proposal")
    rig.stubs.append(watcher)
    watcher.start()
    rt.proposal_system = SimpleNamespace(
        watcher=watcher, shutdown=watcher.stop, proposals_root=tmp_path,
        list_proposals=lambda: [],
    )
    api = rig.optional("api")
    api.fail_start = "after"
    with pytest.raises(RuntimeError, match="api startup fault"):
        rt.start()
    assert not watcher.worker.is_alive()
    assert not events(rt, "started") and not events(rt, "heartbeat")
    api.fail_start = None
    rt.start()
    assert rig.sampled.wait(2) and watcher.worker.is_alive()
    rt.stop()
    assert not watcher.worker.is_alive()
    rt.start()
    assert watcher.worker.is_alive() and watcher.starts == 3
    rt.stop()
    assert not watcher.worker.is_alive()


@pytest.mark.parametrize("cleanup_fault", ["raise", "live"])
def test_normal_stop_fault_fences_restart_until_cleanup(rig, cleanup_fault):
    rt = rig.rt
    api = rig.optional("api")
    scout = rig.optional("webscout")
    rt.start()
    assert rig.sampled.wait(2)
    api.fail_stop = cleanup_fault
    with pytest.raises(RuntimeError, match="cleanup"):
        rt.stop()
    assert not rt.get_status()["running"] and not events(rt, "stopped")
    assert not rt._heartbeat_thread.is_alive() and not scout.worker.is_alive()
    with pytest.raises(RuntimeError, match="cleanup"):
        rt.start()
    api.fail_stop = None
    rt.stop()
    assert not api.worker.is_alive()
    rt.start()
    assert api.starts == scout.starts == 2


@pytest.mark.parametrize("kind", ["proposal", "webscout"])
def test_slowly_retiring_optional_worker_is_joined_before_restart(rig, tmp_path, monkeypatch, kind):
    rt = rig.rt
    if kind == "proposal":
        rt.init()
        stub = WorkerStub(rt, kind)
        rig.stubs.append(stub)
        stub.start()
        rt.proposal_system = SimpleNamespace(
            watcher=stub, shutdown=stub.stop, proposals_root=tmp_path,
            list_proposals=lambda: [],
        )
    else:
        stub = rig.optional(kind)
    rt.start()
    assert rig.sampled.wait(2)
    worker = stub.worker
    joined = []
    real_join = worker.join
    def finish_polling(timeout=None):
        joined.append(timeout)
        stub.stop_event.set()
        real_join(2)
    # Emulate an existing service whose own short stop join expires,
    # but whose finite polling loop retires on the runtime's next join.
    stub.fail_stop = "live"
    monkeypatch.setattr(worker, "join", finish_polling)
    rt.stop()
    assert joined and not worker.is_alive()
    stub.fail_stop = None
    rt.start()
    assert stub.worker is not worker and stub.worker.is_alive()


@pytest.mark.parametrize("entry", ["direct", "http"])
@pytest.mark.parametrize("stop_during_read", [False, True])
def test_status_read_overlapping_stop(rig, monkeypatch, entry, stop_during_read):
    """Independent TEST repro: pause the reader inside the actual uptime clock."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime
    from elysia.api.server import RuntimeAPIServer

    rt = rig.rt
    rt.start()
    assert rig.sampled.wait(2)
    api = RuntimeAPIServer(status_provider=rt.get_status, event_bus=rt.event_bus)
    entered, release = threading.Event(), threading.Event()
    reader_id = None

    class ControlledClock:
        @staticmethod
        def now(tz=None):
            if threading.get_ident() == reader_id:
                entered.set()
                assert release.wait(3)
            return datetime.now(tz)

    monkeypatch.setattr(runtime_module, "datetime", ControlledClock)

    def read():
        nonlocal reader_id
        reader_id = threading.get_ident()
        if entry == "direct":
            return rt.get_status()
        response = api._app.test_client().get("/api/status")
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(read)
        try:
            assert entered.wait(2)
            if stop_during_read:
                rt.stop()
                assert rt.get_status()["running"] is False
                assert not rt._heartbeat_thread.is_alive()
        finally:
            release.set()
        status = pending.result(timeout=3)
    assert isinstance(status["uptime_seconds"], (int, float))
    assert status["uptime_seconds"] >= 0
    if stop_during_read:
        assert (status["running"], status["uptime_seconds"]) == (False, 0.0)
    else:
        assert status["running"] is True


def test_status_pair_zero_before_start_after_failed_start_and_stop(rig):
    rt = rig.rt
    api = rig.optional("api")
    def not_running():
        status = rt.get_status()
        assert (status["running"], status["uptime_seconds"]) == (False, 0.0)
        assert rt.get_uptime_seconds() == 0.0
    not_running()
    api.fail_start = "after"
    with pytest.raises(RuntimeError, match="api startup fault"):
        rt.start()
    not_running()
    api.fail_start = None
    rt.start()
    assert rig.sampled.wait(2)
    assert rt.get_status()["running"] is True
    rt.stop()
    not_running()
    rt.start()
    assert rt.get_status()["running"] is True
    rt.stop()
    not_running()


def test_heartbeat_clock_paused_during_stop_retires_without_late_sample(rig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime

    rt = rig.rt
    entered, release, stopping = threading.Event(), threading.Event(), threading.Event()
    heartbeat_errors = []
    original_hook = threading.excepthook
    original_set = rt._heartbeat_stop.set

    class ControlledClock:
        @staticmethod
        def now(tz=None):
            if threading.current_thread() is rt._heartbeat_thread:
                entered.set()
                assert release.wait(3)
            return datetime.now(tz)

    def record_error(args):
        if args.thread is rt._heartbeat_thread:
            heartbeat_errors.append(args.exc_value)
        else:
            original_hook(args)

    def set_stopping():
        original_set()
        stopping.set()

    monkeypatch.setattr(runtime_module, "datetime", ControlledClock)
    monkeypatch.setattr(threading, "excepthook", record_error)
    monkeypatch.setattr(rt._heartbeat_stop, "set", set_stopping)
    rt.start()
    assert entered.wait(2)
    worker = rt._heartbeat_thread
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(rt.stop)
        try:
            assert stopping.wait(2)
            assert rt.get_status()["running"] is False
            assert rt.get_status()["uptime_seconds"] == 0.0
        finally:
            release.set()
        pending.result(timeout=3)
    assert not worker.is_alive()
    assert not heartbeat_errors
    assert not events(rt, "heartbeat")
    assert len(events(rt, "stopped")) == 1


@pytest.mark.parametrize("restart_succeeds", [False, True])
def test_status_read_across_restart_samples_new_generation(rig, monkeypatch, restart_succeeds):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone

    rt = rig.rt
    api = rig.optional("api")
    rt.start()
    assert rig.sampled.wait(2)
    entered, release = threading.Event(), threading.Event()
    reader_id = None

    class ControlledClock:
        @staticmethod
        def now(tz=None):
            if threading.get_ident() == reader_id:
                entered.set()
                assert release.wait(3)
                # Deliberately old clock sample, earlier than the restarted
                # generation. Uptime must never be negative.
                return datetime(2000, 1, 1, tzinfo=timezone.utc)
            return datetime.now(tz)

    monkeypatch.setattr(runtime_module, "datetime", ControlledClock)

    def read():
        nonlocal reader_id
        reader_id = threading.get_ident()
        return rt.get_status()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(read)
        try:
            assert entered.wait(2)
            rt.stop()
            if restart_succeeds:
                rt.start()
            else:
                api.fail_start = "after"
                with pytest.raises(RuntimeError, match="api startup fault"):
                    rt.start()
        finally:
            release.set()
        status = pending.result(timeout=3)
    assert (status["running"], status["uptime_seconds"]) == (restart_succeeds, 0.0)
