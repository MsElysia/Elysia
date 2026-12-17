"""First heartbeat after start must not report a live runtime as down.

Issue #254: the heartbeat thread launches after local workers start, and
the running flag is committed only after that thread's start() returns,
so GET /api/status stays false during a failed launch while the first
successful sample is still True. A failed heartbeat start still rolls
back so retry is allowed. A concurrent stop() during delayed Thread.start
invalidates that pending commit. A superseded start must not roll back a
newer generation that already committed. Uses a disposable proposals
directory and no live providers.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from elysia.config import RuntimeConfig
from elysia.runtime import ElysiaRuntime
from tests.test_elysia_runtime_lifecycle import _watcher


@pytest.fixture
def runtime_config(tmp_path, monkeypatch):
    monkeypatch.setattr("elysia.runtime.setup_logging", lambda *a, **k: None)
    monkeypatch.setattr("elysia.runtime.ElysiaRuntime._load_api_keys", lambda self: None)
    return RuntimeConfig(
        mode="core",
        env="dev",
        proposals_root=tmp_path / "proposals-fictional",
        log_level="ERROR",
        enable_api=False,
        enable_webscout=False,
        require_api_keys=False,
    )


def _runtime(cfg: RuntimeConfig) -> ElysiaRuntime:
    return ElysiaRuntime(cfg)


def _write_fictional_proposal(root: Path, proposal_id: str, status: str = "research") -> None:
    proposal_dir = root / proposal_id
    proposal_dir.mkdir(parents=True)
    metadata = {
        "proposal_id": proposal_id,
        "title": "Fictional heartbeat proposal",
        "status": status,
        "created_by": "probe",
        "created_at": "2026-12-03T00:00:00Z",
        "history": [],
    }
    (proposal_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2), encoding="utf-8"
    )


def _wait_for_heartbeat(runtime: ElysiaRuntime, timeout: float = 2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        events = [
            evt
            for evt in runtime.event_bus.get_recent_events(limit=50)
            if evt.get("source") == "runtime" and evt.get("type") == "heartbeat"
        ]
        if events:
            return events[0]
        time.sleep(0.01)
    return None


def test_first_heartbeat_after_start_reports_running_true(runtime_config):
    runtime = _runtime(runtime_config)
    assert runtime.get_status()["running"] is False

    runtime.start()
    try:
        first = _wait_for_heartbeat(runtime)
        status = runtime.get_status()

        assert first is not None
        assert first["payload"]["running"] is True
        assert status["running"] is True
    finally:
        runtime.stop()


def test_init_without_start_does_not_claim_running_or_emit_heartbeat(runtime_config):
    runtime = _runtime(runtime_config)
    runtime.init()
    try:
        time.sleep(0.2)
        heartbeats = [
            evt
            for evt in runtime.event_bus.get_recent_events(limit=50)
            if evt.get("source") == "runtime" and evt.get("type") == "heartbeat"
        ]
        assert runtime.get_status()["running"] is False
        assert heartbeats == []
    finally:
        runtime.stop()


def test_stop_clears_running_flag_used_by_status(runtime_config):
    runtime = _runtime(runtime_config)
    runtime.start()
    assert _wait_for_heartbeat(runtime) is not None
    assert runtime.get_status()["running"] is True
    runtime.stop()

    assert runtime.get_status()["running"] is False
    time.sleep(0.2)
    assert runtime.get_status()["running"] is False


def test_started_runtime_still_completes_authorized_status_transition(runtime_config):
    proposal_id = "fictional-heartbeat-transition-20261203"
    _write_fictional_proposal(runtime_config.proposals_root, proposal_id)
    runtime = _runtime(runtime_config)
    runtime.start()
    try:
        first = _wait_for_heartbeat(runtime)
        ok, error = runtime.proposal_system.transition_status(
            proposal_id, "design", actor="fictional-actor"
        )
        stored = runtime.proposal_system.get_proposal(proposal_id)

        assert first is not None
        assert first["payload"]["running"] is True
        assert ok is True
        assert error is None
        assert stored is not None
        assert stored["status"] == "design"
        assert stored["last_updated_by"] == "fictional-actor"
        assert runtime.get_status()["running"] is True
        assert runtime.get_status()["proposal_count"] == 1
    finally:
        runtime.stop()


def test_invalid_transition_on_running_runtime_leaves_disk_unchanged(runtime_config):
    proposal_id = "fictional-heartbeat-invalid-20261203"
    _write_fictional_proposal(runtime_config.proposals_root, proposal_id, "research")
    before = (runtime_config.proposals_root / proposal_id / "metadata.json").read_text(
        encoding="utf-8"
    )
    runtime = _runtime(runtime_config)
    runtime.start()
    try:
        ok, error = runtime.proposal_system.transition_status(
            proposal_id, "approved", actor="fictional-actor"
        )
        stored = runtime.proposal_system.get_proposal(proposal_id)
        after = (runtime_config.proposals_root / proposal_id / "metadata.json").read_text(
            encoding="utf-8"
        )

        assert runtime.get_status()["running"] is True
        assert ok is False
        assert "Invalid transition" in (error or "")
        assert stored is not None
        assert stored["status"] == "research"
        assert after == before
    finally:
        runtime.stop()


def test_double_start_does_not_reset_running_or_start_time(runtime_config):
    runtime = _runtime(runtime_config)
    runtime.start()
    try:
        first_start = runtime._start_time
        assert _wait_for_heartbeat(runtime) is not None
        runtime.start()
        assert runtime.get_status()["running"] is True
        assert runtime._start_time is first_start
    finally:
        runtime.stop()


def test_failed_heartbeat_start_allows_retry(runtime_config, monkeypatch):
    """Issue #254: early running flag plus rollback must leave running False."""
    runtime = _runtime(runtime_config)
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
        assert (running_after_failure, _wait_for_heartbeat(runtime, 0.5) is not None) == (
            False,
            True,
        )
        assert runtime.get_status()["running"] is True
    finally:
        runtime.stop()


def test_failed_start_does_not_publish_running_heartbeat(runtime_config, monkeypatch):
    """Issue #254 Vega 2026-12-13: a failed start must not emit running=true."""
    runtime = _runtime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    runtime.init()
    runtime.stop()
    heard = threading.Event()

    def observe(event):
        if event.source == "runtime" and event.type == "heartbeat":
            heard.set()

    runtime.event_bus.subscribe(observe)

    def fail_after_first_heartbeat():
        # Old order started the heartbeat first; waiting here made a
        # running=true sample deterministic. After the commit-boundary
        # repair, watcher start runs first, so this must fail immediately
        # without requiring a heartbeat that will never come.
        raise RuntimeError("synthetic watcher start failure")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(_watcher(runtime), "start", fail_after_first_heartbeat)
            with pytest.raises(RuntimeError, match="synthetic watcher start failure"):
                runtime.start()

        observed = [
            event
            for event in runtime.event_bus.get_recent_events()
            if event["type"] == "heartbeat"
        ]
        assert runtime.get_status()["running"] is False
        assert runtime._heartbeat_thread is None or not runtime._heartbeat_thread.is_alive()
        assert heard.is_set() is False
        assert not any(event["payload"]["running"] is True for event in observed)
        assert all(event["payload"]["running"] is False for event in observed)
    finally:
        runtime.stop()


def test_status_stays_false_until_heartbeat_launch(runtime_config, monkeypatch):
    """Issue #254 Vega 2026-12-15: public status stays false during launch."""
    runtime = _runtime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    runtime.init()
    runtime._init_api_server()
    api = runtime.api_server
    client = api._app.test_client()
    observed = []
    original_start = threading.Thread.start

    def fail_heartbeat_launch(thread):
        if thread is runtime._heartbeat_thread:
            observed.append(client.get("/api/status").get_json()["running"])
            raise RuntimeError("synthetic heartbeat thread start failure")
        return original_start(thread)

    try:
        monkeypatch.setattr(api, "start", lambda: None)
        with monkeypatch.context() as fault:
            fault.setattr(threading.Thread, "start", fail_heartbeat_launch)
            with pytest.raises(RuntimeError, match="synthetic heartbeat thread start failure"):
                runtime.start()
        assert client.get("/api/status").get_json()["running"] is False
        assert _wait_for_heartbeat(runtime, 0.1) is None
        runtime.start()
        assert _wait_for_heartbeat(runtime)["payload"]["running"] is True
        assert observed == [False]
    finally:
        runtime.stop()


def test_stop_during_launch(runtime_config, monkeypatch):
    """Issue #254 Vega 2026-12-16: stop during delayed heartbeat launch.

    A completed stop must invalidate the pending _running commit so public
    status cannot report true without an emitter.
    """
    runtime = _runtime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    runtime.init()
    launched = threading.Event()
    release = threading.Event()
    original = threading.Thread.start

    def hold_return(thread):
        original(thread)
        if thread is runtime._heartbeat_thread:
            launched.set()
            assert release.wait(4)

    caller = threading.Thread(target=runtime.start)
    monkeypatch.setattr(threading.Thread, "start", hold_return)
    try:
        caller.start()
        assert launched.wait(3)
        assert runtime.get_status()["running"] is False
        runtime.stop()
        assert not runtime._heartbeat_thread.is_alive()
        release.set()
        caller.join(3)
        assert not caller.is_alive()
        assert not runtime.get_status()["running"] or runtime._heartbeat_thread.is_alive()

        runtime.start()
        assert runtime.get_status()["running"] is True
        assert runtime._heartbeat_thread is not None
        assert runtime._heartbeat_thread.is_alive()
        assert _wait_for_heartbeat(runtime)["payload"]["running"] is True
    finally:
        release.set()
        caller.join(3)
        runtime.stop()


def test_old_start_does_not_stop_new_generation(runtime_config, monkeypatch):
    """Issue #254 Vega 2026-12-17: superseded start must not roll back a newer generation.

    stop() during delayed Thread.start, then a successful successor start, then
    the obsolete caller returning: public status and the live emitter must stay
    with the newer generation.
    """
    runtime = _runtime(runtime_config)
    monkeypatch.setattr(runtime, "_init_architect", lambda: None)
    runtime.init()
    launched = threading.Event()
    release = threading.Event()
    original = threading.Thread.start

    def delay_first_emitter_return(thread):
        original(thread)
        if thread is runtime._heartbeat_thread and not launched.is_set():
            launched.set()
            assert release.wait(5)

    monkeypatch.setattr(threading.Thread, "start", delay_first_emitter_return)
    caller = threading.Thread(target=runtime.start)
    try:
        caller.start()
        assert launched.wait(2)
        runtime.stop()
        runtime.start()
        assert _wait_for_heartbeat(runtime)["payload"]["running"]
        release.set()
        caller.join(3)
        assert not caller.is_alive()
        assert (runtime.get_status()["running"], runtime._heartbeat_thread.is_alive()) == (
            True,
            True,
        )
    finally:
        release.set()
        caller.join(3)
        runtime.stop()
