"""Isolated lifecycle tests for the unified ElysiaRuntime entrypoint.

Uses a disposable proposals directory and no live providers, network clients,
or production ports.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from elysia import cli
from elysia.config import RuntimeConfig
from elysia.core.proposal_system import ProposalWatcher
from elysia.runtime import ElysiaRuntime


@pytest.fixture
def runtime_config(tmp_path, monkeypatch):
    monkeypatch.setattr("elysia.runtime.setup_logging", lambda *a, **k: None)
    monkeypatch.setattr("elysia.runtime.ElysiaRuntime._load_api_keys", lambda self: None)
    return RuntimeConfig(
        mode="core",
        env="dev",
        proposals_root=tmp_path / "proposals-fictional",
        log_level="WARNING",
        enable_api=False,
        enable_webscout=False,
        require_api_keys=False,
    )


def _watcher(runtime: ElysiaRuntime):
    assert runtime.proposal_system is not None
    assert runtime.proposal_system.watcher is not None
    return runtime.proposal_system.watcher


def _watcher_alive(runtime: ElysiaRuntime) -> bool:
    watcher = _watcher(runtime)
    return bool(watcher._thread and watcher._thread.is_alive())


def _write_fictional_proposal(root: Path, proposal_id: str, status: str = "research") -> Path:
    proposal_dir = root / proposal_id
    proposal_dir.mkdir(parents=True)
    metadata_path = proposal_dir / "metadata.json"
    metadata_path.write_text(
        json.dumps(
            {
                "proposal_id": proposal_id,
                "title": "Fictional lifecycle probe",
                "status": status,
                "created_by": "lifecycle-test",
                "created_at": "2026-12-05T00:00:00+00:00",
                "history": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return metadata_path


def test_stop_after_init_without_start_stops_watcher(runtime_config):
    runtime = ElysiaRuntime(runtime_config)
    runtime.init()
    watcher = _watcher(runtime)
    assert watcher._running is True
    assert _watcher_alive(runtime)

    runtime.stop()

    assert runtime._running is False
    assert watcher._running is False
    assert not _watcher_alive(runtime)
    types = [evt["type"] for evt in runtime.event_bus.get_recent_events(limit=50)]
    assert "stopped" in types


def test_stop_after_interrupt_before_init_finishes(runtime_config, monkeypatch):
    """Watcher starts inside init() before _initialized is set (Issue #243)."""
    runtime = ElysiaRuntime(runtime_config)
    init_proposals = runtime._init_proposal_system

    def interrupted_init():
        init_proposals()
        raise KeyboardInterrupt("fictional interrupt after watcher start")

    monkeypatch.setattr(runtime, "_init_proposal_system", interrupted_init)
    with pytest.raises(KeyboardInterrupt):
        runtime.start()

    watcher = _watcher(runtime)
    try:
        assert runtime._initialized is False
        assert runtime._running is False
        assert watcher._running is False
        assert watcher._thread is None or not watcher._thread.is_alive()
        runtime.stop()
        assert watcher._running is False
        assert not (watcher._thread and watcher._thread.is_alive())
        types = [evt["type"] for evt in runtime.event_bus.get_recent_events(limit=50)]
        assert "stopped" in types
    finally:
        watcher.stop()


def test_start_after_interrupted_init_restarts_watcher(runtime_config, monkeypatch):
    runtime = ElysiaRuntime(runtime_config)
    init_proposals = runtime._init_proposal_system

    def interrupted_init():
        init_proposals()
        raise KeyboardInterrupt("fictional interrupt after watcher start")

    monkeypatch.setattr(runtime, "_init_proposal_system", interrupted_init)
    with pytest.raises(KeyboardInterrupt):
        runtime.start()
    runtime.stop()
    monkeypatch.setattr(runtime, "_init_proposal_system", init_proposals)

    runtime.start()
    try:
        assert runtime._running is True
        assert runtime._initialized is True
        assert _watcher(runtime)._running is True
        assert _watcher_alive(runtime)
        assert runtime.get_status()["running"] is True
    finally:
        runtime.stop()


def test_restart_does_not_duplicate_watcher(runtime_config, monkeypatch):
    """Timed join can return while a slow scan is still in progress (Issue #243 Vega)."""
    entered, release, second = (threading.Event() for _ in range(3))

    def slow_first_scan(self):
        if not entered.is_set():
            entered.set()
            release.wait(timeout=15)
        else:
            second.set()

    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    monkeypatch.setattr(ProposalWatcher, "_scan_proposals", slow_first_scan)
    old = None
    try:
        runtime.start()
        watcher = _watcher(runtime)
        assert entered.wait(timeout=2)
        old = watcher._thread
        runtime.stop()
        assert old.is_alive()
        try:
            runtime.start()
        except RuntimeError:
            assert watcher._thread is old
            heartbeat = runtime._heartbeat_thread
            assert heartbeat is None or not heartbeat.is_alive()
            return
        assert not (old.is_alive() and watcher._thread is not old and second.wait(timeout=2))
    finally:
        release.set()
        runtime.stop()
        if old is not None:
            old.join(timeout=3)


def test_start_does_not_duplicate_blocked_heartbeat(runtime_config, monkeypatch):
    """Timed join can return while a slow heartbeat emit is still in progress (Issue #243 Vega)."""
    entered, release, second = (threading.Event() for _ in range(3))
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    emit = runtime.event_bus.emit

    def slow_emit(source, event_type, payload):
        if (source, event_type) == ("runtime", "heartbeat"):
            if not entered.is_set():
                entered.set()
                release.wait(timeout=15)
            else:
                second.set()
        return emit(source, event_type, payload)

    monkeypatch.setattr(runtime.event_bus, "emit", slow_emit)
    old = None
    try:
        runtime.start()
        assert entered.wait(timeout=2)
        old = runtime._heartbeat_thread
        runtime.stop()
        assert old.is_alive()
        try:
            runtime.start()
        except RuntimeError:
            assert runtime._heartbeat_thread is old
            assert runtime.get_status()["running"] is False
            assert second.is_set() is False
            assert _watcher(runtime)._running is False
            return
        assert not (
            old.is_alive()
            and runtime._heartbeat_thread is not old
            and second.wait(timeout=2)
        )
    finally:
        release.set()
        runtime.stop()
        if old is not None:
            old.join(timeout=3)


def test_start_after_released_heartbeat_restarts_single_generation(
    runtime_config, monkeypatch
):
    """After the blocked emitter exits, start() may create exactly one new generation."""
    entered, release, restarted = (threading.Event() for _ in range(3))
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    emit = runtime.event_bus.emit
    old_holder: list = []

    def tracking_emit(source, event_type, payload):
        if (source, event_type) == ("runtime", "heartbeat"):
            current = threading.current_thread()
            if not entered.is_set():
                entered.set()
                release.wait(timeout=15)
            elif old_holder and current is not old_holder[0]:
                restarted.set()
        return emit(source, event_type, payload)

    monkeypatch.setattr(runtime.event_bus, "emit", tracking_emit)
    old = None
    try:
        runtime.start()
        assert entered.wait(timeout=2)
        old = runtime._heartbeat_thread
        old_holder.append(old)
        runtime.stop()
        assert old.is_alive()
        release.set()
        old.join(timeout=3)
        assert not old.is_alive()

        runtime.start()
        assert runtime._heartbeat_thread is not old
        assert runtime._heartbeat_thread.is_alive()
        assert runtime.get_status()["running"] is True
        assert restarted.wait(timeout=2)
        assert not old.is_alive()
        assert old not in threading.enumerate()
    finally:
        release.set()
        runtime.stop()
        if old is not None:
            old.join(timeout=3)


def test_start_status_authorized_transition_then_stop(runtime_config):
    proposal_id = "prop-fictional-lifecycle-001"
    metadata_path = _write_fictional_proposal(runtime_config.proposals_root, proposal_id)
    runtime = ElysiaRuntime(runtime_config)
    runtime.start()
    try:
        status = runtime.get_status()
        assert status["running"] is True
        assert status["components"]["proposal_system"] is True
        assert status["components"]["webscout"] is False
        assert status["components"]["api_server"] is False
        assert status["proposal_count"] == 1
        assert _watcher(runtime)._running is True

        ok, error = runtime.proposal_system.transition_status(
            proposal_id, "design", actor="lifecycle-test"
        )
        assert ok is True
        assert error is None
        saved = json.loads(metadata_path.read_text(encoding="utf-8"))
        assert saved["status"] == "design"
    finally:
        runtime.stop()

    assert runtime.get_status()["running"] is False
    assert _watcher(runtime)._running is False
    assert not _watcher_alive(runtime)
    assert json.loads(metadata_path.read_text(encoding="utf-8"))["status"] == "design"


def test_unauthorized_research_to_approved_leaves_disk_unchanged(runtime_config):
    proposal_id = "prop-fictional-lifecycle-unauthorized"
    metadata_path = _write_fictional_proposal(runtime_config.proposals_root, proposal_id)
    before = metadata_path.read_text(encoding="utf-8")
    runtime = ElysiaRuntime(runtime_config)
    runtime.start()
    try:
        ok, error = runtime.proposal_system.transition_status(
            proposal_id, "approved", actor="lifecycle-test"
        )
        assert ok is False
        assert error
        assert "Invalid transition" in error
        assert metadata_path.read_text(encoding="utf-8") == before
        assert json.loads(before)["status"] == "research"
    finally:
        runtime.stop()


def test_failed_watcher_restart_does_not_leave_heartbeat(runtime_config, monkeypatch):
    """Watcher start failure must not leave an unreported live heartbeat (Issue #243 Vega 2026-12-07)."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    runtime.init()
    runtime.stop()
    watcher = _watcher(runtime)

    def fail_watcher_start():
        raise RuntimeError("synthetic watcher start failure")

    try:
        with monkeypatch.context() as failure:
            failure.setattr(watcher, "start", fail_watcher_start)
            with pytest.raises(RuntimeError, match="synthetic watcher start failure"):
                runtime.start()
        heartbeat = runtime._heartbeat_thread
        assert runtime.get_status()["running"] is False
        assert heartbeat is None or not heartbeat.is_alive()
        assert watcher._running is False

        runtime.start()
        assert runtime.get_status()["running"] is True
        assert runtime._heartbeat_thread is not None
        assert runtime._heartbeat_thread.is_alive()
        assert watcher._running is True
        assert _watcher_alive(runtime)
    finally:
        runtime.stop()


def test_failure_after_watcher_start_rolls_back_and_retries(runtime_config, monkeypatch):
    """A later startup step must stop the watcher this start() just launched."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    runtime.init()
    runtime.stop()
    watcher = _watcher(runtime)
    original_start = watcher.start

    def start_then_fail():
        original_start()
        raise RuntimeError("synthetic failure after watcher start")

    try:
        with monkeypatch.context() as failure:
            failure.setattr(watcher, "start", start_then_fail)
            with pytest.raises(RuntimeError, match="synthetic failure after watcher start"):
                runtime.start()
        heartbeat = runtime._heartbeat_thread
        observed = [
            event
            for event in runtime.event_bus.get_recent_events()
            if event["type"] == "heartbeat"
        ]
        assert runtime.get_status()["running"] is False
        assert heartbeat is None or not heartbeat.is_alive()
        assert watcher._running is False
        assert not (watcher._thread and watcher._thread.is_alive())
        assert not any(event["payload"]["running"] is True for event in observed)

        runtime.start()
        assert runtime.get_status()["running"] is True
        assert runtime._heartbeat_thread is not None
        assert runtime._heartbeat_thread.is_alive()
        assert watcher._running is True
        assert _watcher_alive(runtime)
    finally:
        runtime.stop()


def test_failed_heartbeat_start_allows_retry(runtime_config, monkeypatch):
    """Issue #254: heartbeat start exception leaves running False and retry works."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)

    def unavailable():
        raise RuntimeError("synthetic thread start failure")

    try:
        with monkeypatch.context() as failure:
            failure.setattr(runtime, "_start_heartbeat", unavailable)
            with pytest.raises(RuntimeError, match="synthetic thread start failure"):
                runtime.start()
        running_after_failure = runtime.get_status()["running"]
        runtime.start()
        heartbeat = runtime._heartbeat_thread
        retry_heartbeat = heartbeat is not None and heartbeat.is_alive()
        assert (running_after_failure, retry_heartbeat) == (False, True)
        assert runtime.get_status()["running"] is True
    finally:
        runtime.stop()


def test_cold_heartbeat_start_failure_stops_new_watcher(runtime_config, monkeypatch):
    """Cold start must stop the init-created watcher if heartbeat then fails (Issue #243 Vega 2026-12-08)."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)

    def fail_heartbeat():
        raise RuntimeError("synthetic heartbeat startup failure")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(runtime, "_start_heartbeat", fail_heartbeat)
            with pytest.raises(RuntimeError, match="synthetic heartbeat startup failure"):
                runtime.start()
        watcher = _watcher(runtime)
        assert runtime.get_status()["running"] is False
        assert watcher._thread is None or not watcher._thread.is_alive()
        assert watcher._running is False

        runtime.start()
        assert runtime.get_status()["running"] is True
        assert runtime._heartbeat_thread is not None
        assert runtime._heartbeat_thread.is_alive()
        assert watcher._running is True
        assert _watcher_alive(runtime)
    finally:
        runtime.stop()


def test_cold_init_error_stops_watcher_without_explicit_stop(
    runtime_config, monkeypatch
):
    """Cold start must stop the init-created watcher if implicit init raises (Issue #243 Vega 2026-12-09)."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    init_proposals = runtime._init_proposal_system

    def fail_after_proposals():
        init_proposals()
        raise RuntimeError("synthetic error during cold init")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(runtime, "_init_proposal_system", fail_after_proposals)
            with pytest.raises(RuntimeError, match="synthetic error during cold init"):
                runtime.start()
        watcher = _watcher(runtime)
        assert runtime.get_status()["running"] is False
        assert runtime._initialized is False
        assert watcher._thread is None or not watcher._thread.is_alive()
        assert watcher._running is False

        runtime.start()
        assert runtime.get_status()["running"] is True
        assert runtime._initialized is True
        assert runtime._heartbeat_thread is not None
        assert runtime._heartbeat_thread.is_alive()
        assert _watcher(runtime)._running is True
        assert _watcher_alive(runtime)
    finally:
        runtime.stop()


def test_retry_after_failed_implicit_init_keeps_single_watcher(
    runtime_config, monkeypatch
):
    """Retry must not replace a leftover watcher while its scan is blocked (Issue #243 Vega 2026-12-10)."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    entered, release, second = (threading.Event() for _ in range(3))

    def slow_scan(self):
        if not entered.is_set():
            entered.set()
            release.wait(timeout=15)
        else:
            second.set()

    monkeypatch.setattr(ProposalWatcher, "_scan_proposals", slow_scan)
    init_proposals = runtime._init_proposal_system
    old = None

    def fail_once():
        nonlocal old
        init_proposals()
        assert entered.wait(timeout=2)
        old = _watcher(runtime)._thread
        raise RuntimeError("synthetic cold init failure")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(runtime, "_init_proposal_system", fail_once)
            with pytest.raises(RuntimeError, match="synthetic cold init failure"):
                runtime.start()
        assert old.is_alive()
        try:
            runtime.start()
        except RuntimeError:
            assert _watcher(runtime)._thread is old
            return
        assert not (old.is_alive() and second.wait(timeout=2))
    finally:
        release.set()
        runtime.stop()
        if old is not None:
            old.join(timeout=3)


def test_retry_after_failed_implicit_init_succeeds_once_leftover_exits(
    runtime_config, monkeypatch
):
    """After leftover watcher exit, a fresh start may create exactly one new generation."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    entered, release, second = (threading.Event() for _ in range(3))

    def slow_scan(self):
        if not entered.is_set():
            entered.set()
            release.wait(timeout=15)
        else:
            second.set()

    monkeypatch.setattr(ProposalWatcher, "_scan_proposals", slow_scan)
    init_proposals = runtime._init_proposal_system
    old = None

    def fail_once():
        nonlocal old
        init_proposals()
        assert entered.wait(timeout=2)
        old = _watcher(runtime)._thread
        raise RuntimeError("synthetic cold init failure")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(runtime, "_init_proposal_system", fail_once)
            with pytest.raises(RuntimeError, match="synthetic cold init failure"):
                runtime.start()
        assert runtime.get_status()["running"] is False
        assert runtime._initialized is False
        assert old is not None and old.is_alive()
        with pytest.raises(RuntimeError, match="previous generation is still stopping"):
            runtime.start()
        assert _watcher(runtime)._thread is old
        assert runtime.get_status()["running"] is False
        assert second.is_set() is False

        release.set()
        old.join(timeout=3)
        assert not old.is_alive()

        runtime.start()
        watcher = _watcher(runtime)
        assert runtime.get_status()["running"] is True
        assert runtime._initialized is True
        assert watcher._thread is not old
        assert watcher._running is True
        assert _watcher_alive(runtime)
        assert not old.is_alive()
        assert second.wait(timeout=2)
        assert old not in threading.enumerate()
    finally:
        release.set()
        runtime.stop()
        if old is not None:
            old.join(timeout=3)


def test_explicit_init_after_failed_implicit_init_keeps_single_watcher(
    runtime_config, monkeypatch
):
    """Public init() must not replace a leftover watcher (Issue #243 Vega 2026-12-11)."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    entered, release, second = (threading.Event() for _ in range(3))

    def slow_scan(self):
        if not entered.is_set():
            entered.set()
            release.wait(timeout=15)
        else:
            second.set()

    monkeypatch.setattr(ProposalWatcher, "_scan_proposals", slow_scan)
    init_proposals = runtime._init_proposal_system
    old = None

    def fail_once():
        nonlocal old
        init_proposals()
        assert entered.wait(timeout=2)
        old = _watcher(runtime)._thread
        raise RuntimeError("synthetic cold init failure")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(runtime, "_init_proposal_system", fail_once)
            with pytest.raises(RuntimeError, match="synthetic cold init failure"):
                runtime.start()
        assert old.is_alive()
        try:
            runtime.init()
        except RuntimeError:
            assert _watcher(runtime)._thread is old
            return
        assert not (old.is_alive() and second.wait(timeout=2))
    finally:
        release.set()
        runtime.stop()
        if old is not None:
            old.join(timeout=3)


def test_explicit_init_after_failed_implicit_init_succeeds_once_leftover_exits(
    runtime_config, monkeypatch
):
    """After leftover exit, both init() and start() may proceed with one new generation."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    entered, release, second = (threading.Event() for _ in range(3))

    def slow_scan(self):
        if not entered.is_set():
            entered.set()
            release.wait(timeout=15)
        else:
            second.set()

    monkeypatch.setattr(ProposalWatcher, "_scan_proposals", slow_scan)
    init_proposals = runtime._init_proposal_system
    old = None

    def fail_once():
        nonlocal old
        init_proposals()
        assert entered.wait(timeout=2)
        old = _watcher(runtime)._thread
        raise RuntimeError("synthetic cold init failure")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(runtime, "_init_proposal_system", fail_once)
            with pytest.raises(RuntimeError, match="synthetic cold init failure"):
                runtime.start()
        assert runtime.get_status()["running"] is False
        assert runtime._initialized is False
        assert old is not None and old.is_alive()
        with pytest.raises(RuntimeError, match="previous generation is still stopping"):
            runtime.init()
        assert _watcher(runtime)._thread is old
        with pytest.raises(RuntimeError, match="previous generation is still stopping"):
            runtime.start()
        assert _watcher(runtime)._thread is old
        assert runtime.get_status()["running"] is False
        assert second.is_set() is False

        release.set()
        old.join(timeout=3)
        assert not old.is_alive()

        runtime.init()
        watcher = _watcher(runtime)
        assert runtime._initialized is True
        assert runtime.get_status()["running"] is False
        assert watcher._thread is not old
        assert watcher._running is True
        assert _watcher_alive(runtime)
        assert not old.is_alive()
        assert second.wait(timeout=2)

        runtime.start()
        assert runtime.get_status()["running"] is True
        assert _watcher(runtime)._thread is watcher._thread
        assert old not in threading.enumerate()
    finally:
        release.set()
        runtime.stop()
        if old is not None:
            old.join(timeout=3)


def test_explicit_init_heartbeat_failure_leaves_initialized_watcher(
    runtime_config, monkeypatch
):
    """Explicit init() owns the watcher; a later failed start() must not stop it."""
    runtime = ElysiaRuntime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    runtime.init()
    watcher = _watcher(runtime)
    assert watcher._running is True
    assert _watcher_alive(runtime)

    def fail_heartbeat():
        raise RuntimeError("synthetic heartbeat startup failure")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(runtime, "_start_heartbeat", fail_heartbeat)
            with pytest.raises(RuntimeError, match="synthetic heartbeat startup failure"):
                runtime.start()
        assert runtime.get_status()["running"] is False
        assert watcher._running is True
        assert watcher._thread is not None and watcher._thread.is_alive()
    finally:
        runtime.stop()


def test_stop_after_interrupted_start_stops_heartbeat_and_watcher(runtime_config):
    runtime = ElysiaRuntime(runtime_config)
    original_heartbeat = runtime._start_heartbeat

    def boom():
        original_heartbeat()
        raise KeyboardInterrupt("fictional interrupt during start")

    runtime._start_heartbeat = boom
    with pytest.raises(KeyboardInterrupt):
        runtime.start()

    assert runtime._running is False
    assert runtime._initialized is True
    assert _watcher(runtime)._running is False
    assert not _watcher_alive(runtime)
    assert runtime._heartbeat_thread is None or not runtime._heartbeat_thread.is_alive()

    runtime.stop()

    assert _watcher(runtime)._running is False
    assert not _watcher_alive(runtime)
    assert not runtime._heartbeat_thread.is_alive()


def test_stop_never_initialized_is_noop(runtime_config):
    runtime = ElysiaRuntime(runtime_config)
    runtime.stop()
    assert runtime._running is False
    assert runtime._initialized is False
    assert runtime.proposal_system is None
    assert runtime.event_bus.get_recent_events(limit=10) == []


def test_stop_is_idempotent_after_init(runtime_config):
    runtime = ElysiaRuntime(runtime_config)
    runtime.init()
    runtime.stop()
    runtime.stop()
    assert _watcher(runtime)._running is False
    assert not _watcher_alive(runtime)


def test_start_after_stop_restarts_watcher(runtime_config):
    runtime = ElysiaRuntime(runtime_config)
    runtime.start()
    runtime.stop()
    assert _watcher(runtime)._running is False

    runtime.start()
    try:
        assert runtime._running is True
        assert _watcher(runtime)._running is True
        assert _watcher_alive(runtime)
        assert runtime.get_status()["running"] is True
    finally:
        runtime.stop()


def test_cli_run_calls_stop_when_start_raises_keyboardinterrupt(monkeypatch, runtime_config):
    calls = []

    class FakeRuntime:
        def __init__(self, cfg):
            self.cfg = cfg

        def start(self):
            calls.append("start")
            raise KeyboardInterrupt

        def stop(self):
            calls.append("stop")

    monkeypatch.setattr(cli, "ElysiaRuntime", FakeRuntime)
    monkeypatch.setattr(cli, "load_runtime_config", lambda **kwargs: runtime_config)

    cli.main(["run", "--no-api", "--no-webscout"])
    assert calls == ["start", "stop"]


def test_cli_run_calls_stop_when_loop_raises_keyboardinterrupt(monkeypatch, runtime_config):
    calls = []

    class FakeRuntime:
        def __init__(self, cfg):
            self.cfg = cfg

        def start(self):
            calls.append("start")

        def stop(self):
            calls.append("stop")

    monkeypatch.setattr(cli, "ElysiaRuntime", FakeRuntime)
    monkeypatch.setattr(cli, "load_runtime_config", lambda **kwargs: runtime_config)
    monkeypatch.setattr(cli.time, "sleep", lambda _seconds: (_ for _ in ()).throw(KeyboardInterrupt()))

    cli.main(["run", "--no-api", "--no-webscout"])
    assert calls == ["start", "stop"]
