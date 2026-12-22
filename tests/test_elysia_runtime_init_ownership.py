"""Offline real proposal watcher/runtime ownership and initialization recovery."""
import json
import logging
import threading
from types import SimpleNamespace

import pytest

from elysia import runtime as runtime_module
from elysia.config import RuntimeConfig
from elysia.core import proposal_system as proposals


@pytest.fixture
def rig(tmp_path, monkeypatch):
    fault = SimpleNamespace(phase=None, error=None, hold=False)
    entered, release = threading.Event(), threading.Event()
    watchers = []
    root = tmp_path / "proposals"
    folder = root / "example"
    folder.mkdir(parents=True)
    metadata = folder / "metadata.json"
    metadata.write_text(json.dumps(dict(proposal_id="example", title="Synthetic",
                                        status="research", created_by="fixture",
                                        created_at="2020-01-01")))
    original_bytes = metadata.read_bytes()
    original_scan = proposals.ProposalWatcher._scan_proposals
    original_watcher_init = proposals.ProposalWatcher.__init__
    original_system_init = proposals.ProposalSystem.__init__
    original_runtime_init = runtime_module.ElysiaRuntime._init_proposal_system
    original_retirement = getattr(proposals.ProposalWatcher, "wait_until_retired", None)
    real_thread = threading.Thread

    def make_watcher(self, *args, **kwargs):
        original_watcher_init(self, *args, **kwargs)
        self.check_interval = 0.01
        watchers.append(self)

    def scan(self):
        entered.set()
        if fault.hold:
            assert release.wait(10)
        original_scan(self)

    class ObservedThread(real_thread):
        def start(self):
            if fault.phase == "before_launch":
                raise fault.error
            entered.clear()
            super().start()
            assert entered.wait(2)
            if fault.phase == "after_launch":
                raise fault.error

        def join(self, timeout=None):
            # A deterministically held scan represents an expired bounded
            # join without sleeping through production's entire timeout.
            if fault.hold and not release.is_set():
                return
            return super().join(timeout)

    def system_init(self, *args, **kwargs):
        original_system_init(self, *args, **kwargs)
        if fault.phase == "constructor":
            raise fault.error

    def after_proposals(self):
        original_runtime_init(self)
        if fault.phase == "after_init":
            raise fault.error

    monkeypatch.setattr(proposals, "threading", SimpleNamespace(
        Thread=ObservedThread, Event=threading.Event, Lock=threading.Lock,
        RLock=threading.RLock, current_thread=threading.current_thread))
    monkeypatch.setattr(proposals.ProposalWatcher, "__init__", make_watcher)
    monkeypatch.setattr(proposals.ProposalWatcher, "_scan_proposals", scan)
    if original_retirement is not None:
        def bounded_retirement(self, timeout):
            return original_retirement(self, 0 if fault.hold and not release.is_set() else timeout)
        monkeypatch.setattr(proposals.ProposalWatcher, "wait_until_retired", bounded_retirement)
    monkeypatch.setattr(proposals.ProposalSystem, "__init__", system_init)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_init_proposal_system", after_proposals)
    monkeypatch.setattr(runtime_module, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_load_api_keys", lambda self: None)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_init_architect", lambda self: None)
    monkeypatch.setattr("socket.socket.bind", lambda *a, **k: pytest.fail("listener prohibited"))
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("network prohibited"))
    rt = runtime_module.ElysiaRuntime(RuntimeConfig(proposals_root=root,
                                     enable_api=False, enable_webscout=False))
    external = []
    rt.event_bus.subscribe(external.append)

    # Inject ordinary exceptions at emit() (EventBus intentionally catches
    # Exception in subscribers), and also interrupt publication itself.
    original_emit = rt.event_bus.emit
    def emit(source, kind, payload):
        if fault.phase == "proposal_event" and (source, kind) == ("proposal_system", "initialized"):
            raise fault.error
        if fault.phase == "runtime_event" and (source, kind) == ("runtime", "initialized"):
            raise fault.error
        original_emit(source, kind, payload)
        if fault.phase == "proposal_after_event" and (source, kind) == ("proposal_system", "initialized"):
            raise fault.error
        if fault.phase == "runtime_after_event" and (source, kind) == ("runtime", "initialized"):
            raise fault.error
    monkeypatch.setattr(rt.event_bus, "emit", emit)
    yield SimpleNamespace(rt=rt, fault=fault, watchers=watchers, release=release,
                          entered=entered, metadata=metadata, original=original_bytes,
                          external=external)
    fault.phase = None
    fault.hold = False
    release.set()
    try:
        rt.stop()
    except RuntimeError:
        pass
    for w in watchers:
        w._running = False
        if hasattr(w, "_stop_event"):
            w._stop_event.set()
        if w._thread and w._thread.is_alive():
            w._thread.join(2)
    assert all(w._thread is None or not w._thread.is_alive() for w in watchers)
    assert metadata.read_bytes() == original_bytes


def alive(rig):
    return [w for w in rig.watchers if w._thread and w._thread.is_alive()]


def assert_stopped(rt):
    s = rt.get_status()
    assert (s["running"], s["uptime_seconds"]) == (False, 0.0)
    assert not any(e["source"] == "runtime" and e["type"] in ("started", "heartbeat")
                   for e in rt.event_bus.get_recent_events(200))


@pytest.mark.parametrize("entry", ["init", "start"])
@pytest.mark.parametrize("error_type", [KeyboardInterrupt, RuntimeError])
@pytest.mark.parametrize("phase", ["before_launch", "after_launch", "constructor",
                                   "after_init", "proposal_event", "runtime_event",
                                   "proposal_after_event", "runtime_after_event"])
def test_failed_initialization_owns_worker_and_retries(rig, entry, error_type, phase):
    r = rig.rt
    rig.fault.phase = phase
    rig.fault.error = error_type("injected init fault")
    with pytest.raises(error_type) as exc:
        getattr(r, entry)()
    assert exc.value is rig.fault.error
    assert_stopped(r)
    assert not alive(rig)
    assert not r._initialized
    rig.fault.phase = None
    getattr(r, entry)()
    assert len(alive(rig)) == 1
    r.stop()
    assert not alive(rig)


@pytest.mark.parametrize("entry", ["init", "start"])
def test_held_old_generation_blocks_both_entrypoints(rig, entry):
    r = rig.rt
    rig.fault.phase = "after_launch"
    rig.fault.error = KeyboardInterrupt("held scan")
    rig.fault.hold = True
    with pytest.raises(KeyboardInterrupt) as exc:
        getattr(r, entry)()
    assert exc.value is rig.fault.error
    assert_stopped(r)
    old, = alive(rig)
    assert r.proposal_system.watcher is old
    assert r._cleanup_required
    rig.fault.phase = None
    for method in (r.init, r.start, r.stop):
        with pytest.raises(RuntimeError, match="cleanup"):
            method()
        assert r.proposal_system.watcher is old
        assert alive(rig) == [old]
        assert len(rig.watchers) == 1
    rig.release.set()
    old._thread.join(2)
    r.stop()
    assert not r._cleanup_required
    r.init()
    assert len(alive(rig)) == 1 and not old._thread.is_alive()
    r.stop()


def test_direct_init_stop_and_warm_restart_once(rig):
    r = rig.rt
    r.stop()
    assert not rig.watchers
    r.init()
    old, = alive(rig)
    worker = old._thread
    r.init()
    r.start()
    r.start()
    assert alive(rig) == [old] and old._thread is worker
    r.stop()
    r.stop()
    assert not alive(rig)
    r.init()
    assert alive(rig) == [old] and old._thread is not worker
    r.stop()
    assert not alive(rig)
    r.start()
    assert alive(rig) == [old]
    r.stop()
    assert not alive(rig)
    assert rig.metadata.read_bytes() == rig.original
    assert r.get_status()["proposal_count"] == 1
    assert r.proposal_system.list_proposals()[0]["proposal_id"] == "example"


def test_retry_logging_idempotent_and_external_subscribers_preserved(rig, caplog):
    r = rig.rt
    with caplog.at_level(logging.INFO, logger="elysia.events"):
        for _ in range(3):
            rig.fault.phase = "after_init"
            rig.fault.error = RuntimeError("retry")
            with pytest.raises(RuntimeError):
                r.init()
        rig.fault.phase = None
        r.init()
        r.event_bus.emit("test", "unique", {})
    assert sum("[test] unique" in x.message for x in caplog.records) == 1
    assert sum(e.source == "test" and e.type == "unique" for e in rig.external) == 1
    r.stop()


def test_cli_start_interruption_retires_real_watcher(rig, monkeypatch):
    from elysia import cli
    r = rig.rt
    rig.fault.phase = "after_init"
    rig.fault.error = KeyboardInterrupt("cli init fault")
    monkeypatch.setattr(cli, "ElysiaRuntime", lambda cfg: r)
    monkeypatch.setattr(cli, "load_runtime_config", lambda **kwargs: r.config)
    with pytest.raises(KeyboardInterrupt) as exc:
        cli.main(["run", "--no-api", "--no-webscout"])
    assert exc.value is rig.fault.error
    assert not alive(rig)
    assert_stopped(r)


@pytest.mark.parametrize("enabled", [False, True])
def test_standalone_constructor_default_still_activates(rig, enabled):
    from elysia.events import EventBus
    bus = EventBus()
    system = proposals.ProposalSystem(rig.rt.config.proposals_root, bus,
                                      enable_watcher=enabled)
    try:
        assert bool(alive(rig)) is enabled
        initialized = [e for e in bus.get_recent_events()
                       if e["type"] == "initialized"]
        assert len(initialized) == 1
        assert initialized[0]["payload"]["watcher_enabled"] is enabled
    finally:
        system.shutdown()
    assert not alive(rig)


@pytest.mark.parametrize("entry", ["rollback", "stop"])
def test_false_thread_liveness_cannot_retire_held_scan(rig, monkeypatch, entry):
    """Portable equivalent of a CPython interrupted join's false liveness."""
    r = rig.rt
    rig.fault.hold = True
    old = None
    original = r._init_proposal_system

    with monkeypatch.context() as lie:
        def acquire():
            nonlocal old
            original()
            old = r.proposal_system.watcher
            assert rig.entered.wait(2)
            lie.setattr(old._thread, "is_alive", lambda: False)

        def failed_init():
            acquire()
            raise failure

        failure = RuntimeError("original init fault")
        try:
            if entry == "rollback":
                lie.setattr(r, "_init_proposal_system", failed_init)
                with pytest.raises(RuntimeError) as exc:
                    r.init()
                assert exc.value is failure
            else:
                lie.setattr(r, "_init_proposal_system", acquire)
                r.init()
                with pytest.raises(RuntimeError, match="cleanup"):
                    r.stop()
            assert not rig.release.is_set()
            assert r._cleanup_required
            assert r.proposal_system.watcher is old
            for operation in (r.stop, r.init, r.start, old.start):
                with pytest.raises(RuntimeError, match="cleanup|retired"):
                    operation()
                assert len(rig.watchers) == 1
                assert r.proposal_system.watcher is old
        finally:
            rig.release.set()
    # The real scan was released; the production retirement witness now
    # permits normal cleanup and exactly one new generation.
    old._thread.join(2)
    r.stop()
    assert not r._cleanup_required
    r.start()
    assert len(alive(rig)) == 1
    r.stop()


def test_uncertain_launch_cannot_scan_after_cancel_and_retry(rig, monkeypatch):
    """Model a delayed native launch after Thread.start was interrupted."""
    r = rig.rt
    pending = []

    def delayed(thread):
        pending.append(thread)
        raise KeyboardInterrupt("launch outcome uncertain")

    with monkeypatch.context() as fault:
        fault.setattr(proposals.threading.Thread, "start", delayed)
        with pytest.raises(KeyboardInterrupt, match="uncertain"):
            r.init()
    old, = rig.watchers
    assert pending == [old._thread]
    assert not r._cleanup_required
    assert not rig.entered.is_set()
    r.start()
    assert rig.entered.wait(2)
    assert len(alive(rig)) == 1
    # Start the previously cancelled target only now. The old generation
    # must exit without entering any scan, even though the new one is active.
    original_scan = proposals.ProposalWatcher._scan_proposals
    observed = []
    def record(watcher):
        if watcher is old:
            observed.append(watcher)
        original_scan(watcher)
    monkeypatch.setattr(proposals.ProposalWatcher, "_scan_proposals", record)
    threading.Thread.start(pending[0])
    pending[0].join(2)
    assert not pending[0].is_alive()
    assert not observed
    r.stop()


@pytest.mark.parametrize("entry", ["rollback", "stop"])
def test_actual_signal_interrupted_retirement_and_healthy_retry(tmp_path, monkeypatch, entry):
    """Real OS signal in actual bounded retirement wait; no thread mocks."""
    import signal
    if not hasattr(signal, "setitimer") or not hasattr(signal, "SIGALRM"):
        pytest.skip("POSIX interval timer unavailable")
    entered, release, left, replacement = (threading.Event() for _ in range(4))
    scans = []
    original_scan = proposals.ProposalWatcher._scan_proposals

    def scan(watcher):
        scans.append(watcher)
        if len(scans) == 1:
            entered.set()
            try:
                assert release.wait(30)
                original_scan(watcher)
            finally:
                left.set()
        else:
            replacement.set()
            original_scan(watcher)

    monkeypatch.setattr(proposals.ProposalWatcher, "_scan_proposals", scan)
    monkeypatch.setattr(runtime_module, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_load_api_keys", lambda self: None)
    monkeypatch.setattr(runtime_module.ElysiaRuntime, "_init_architect", lambda self: None)
    monkeypatch.setattr("socket.socket.bind", lambda *a, **k: pytest.fail("listener prohibited"))
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("network prohibited"))
    r = runtime_module.ElysiaRuntime(RuntimeConfig(proposals_root=tmp_path,
                                       enable_api=False, enable_webscout=False))
    def interrupt(signum, frame):
        assert entered.is_set() and not left.is_set()
        raise KeyboardInterrupt("actual bounded retirement interruption")

    previous = signal.signal(signal.SIGALRM, interrupt)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, 0)
    original_init = r._init_proposal_system
    failure = RuntimeError("original init fault")
    old = None
    try:
        if entry == "rollback":
            def fault():
                original_init()
                assert entered.wait(2)
                signal.setitimer(signal.ITIMER_REAL, 0.05)
                raise failure
            with monkeypatch.context() as inject:
                inject.setattr(r, "_init_proposal_system", fault)
                with pytest.raises(RuntimeError) as exc:
                    r.init()
                assert exc.value is failure
        else:
            r.init()
            assert entered.wait(2)
            signal.setitimer(signal.ITIMER_REAL, 0.05)
            with pytest.raises(RuntimeError, match="cleanup"):
                r.stop()
        signal.setitimer(signal.ITIMER_REAL, 0)
        old = r.proposal_system.watcher
        assert r._cleanup_required and not left.is_set()
        # This is still the actual retirement predicate; shorten only the
        # *second* wait so a held scan cannot make the suite unnecessarily slow.
        wait = getattr(old, "wait_until_retired", None)
        with monkeypatch.context() as bounded:
            if wait is not None:
                bounded.setattr(old, "wait_until_retired", lambda timeout: wait(0))
            with pytest.raises(RuntimeError, match="cleanup"):
                r.stop()
            assert r._cleanup_required and r.proposal_system.watcher is old
            for operation in (r.init, r.start):
                with pytest.raises(RuntimeError, match="cleanup"):
                    operation()
            assert not replacement.is_set() and not left.is_set()
        release.set()
        assert left.wait(2)
        r.stop()
        assert not r._cleanup_required
        r.start()
        assert replacement.wait(2)
        r.stop()
        assert not r.get_status()["running"]
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if previous_timer != (0.0, 0.0):
            signal.setitimer(signal.ITIMER_REAL, *previous_timer)
        release.set()
        if entered.is_set():
            assert left.wait(2)
        try:
            r.stop()
        except RuntimeError:
            pass
