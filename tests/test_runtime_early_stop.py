import json
import threading

import pytest

from elysia.config import RuntimeConfig
from elysia.runtime import ElysiaRuntime
from elysia.core.proposal_system import ProposalWatcher


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr('elysia.runtime.setup_logging', lambda **kwargs: None)
    rt = ElysiaRuntime(RuntimeConfig(proposals_root=tmp_path, enable_api=False, enable_webscout=False))
    monkeypatch.setattr(rt, '_load_api_keys', lambda: None)
    monkeypatch.setattr(rt, '_init_architect', lambda: None)
    yield rt
    rt.stop()
    if rt.proposal_system and rt.proposal_system.watcher:
        rt.proposal_system.watcher.stop()


def test_early_interruption_and_restart(runtime, monkeypatch):
    original = runtime._init_proposal_system
    def interrupted():
        original()
        raise KeyboardInterrupt
    monkeypatch.setattr(runtime, '_init_proposal_system', interrupted)
    with pytest.raises(KeyboardInterrupt):
        runtime.start()
    watcher = runtime.proposal_system.watcher
    try:
        assert watcher._thread.is_alive()
        assert not runtime.get_status()['running']
        runtime.stop()
        assert not watcher._thread.is_alive()
        monkeypatch.setattr(runtime, '_init_proposal_system', original)
        runtime.start()
        fresh = runtime.proposal_system.watcher
        assert fresh is not watcher and fresh._thread.is_alive()
        assert runtime.get_status()['running']
        runtime.stop()
        assert not fresh._thread.is_alive()
    finally:
        watcher.stop()


def test_later_interruption_and_restart(runtime, monkeypatch):
    original = runtime._start_heartbeat
    def interrupted():
        original()
        raise KeyboardInterrupt
    monkeypatch.setattr(runtime, '_start_heartbeat', interrupted)
    with pytest.raises(KeyboardInterrupt):
        runtime.start()
    watcher = runtime.proposal_system.watcher
    heartbeat = runtime._heartbeat_thread
    try:
        runtime.stop()
        assert not watcher._thread.is_alive()
        assert not heartbeat.is_alive()
        monkeypatch.setattr(runtime, '_start_heartbeat', original)
        runtime.start()
        assert runtime._heartbeat_thread is not heartbeat
        assert runtime.proposal_system.watcher._thread.is_alive()
    finally:
        runtime._heartbeat_stop.set()
        heartbeat.join(2)
        watcher.stop()


def test_pristine_and_repeated_stop(runtime):
    runtime.stop()
    assert not runtime.event_bus.get_recent_events()
    runtime.start()
    watcher = runtime.proposal_system.watcher
    heartbeat = runtime._heartbeat_thread
    try:
        runtime.start()
        assert runtime.proposal_system.watcher is watcher
        runtime.stop()
        assert not watcher._thread.is_alive()
        assert not heartbeat.is_alive()
        events = runtime.event_bus.get_recent_events()
        runtime.stop()
        assert runtime.event_bus.get_recent_events() == events
        assert runtime.get_uptime_seconds() == 0
        runtime.start()
        assert runtime.proposal_system.watcher is not watcher
        assert runtime.proposal_system.watcher._thread.is_alive()
        assert len(runtime.event_bus._subscribers) == 1
    finally:
        watcher.stop()


def test_init_without_start_stops_watcher(runtime):
    runtime.init()
    watcher = runtime.proposal_system.watcher
    try:
        runtime.stop()
        assert not watcher._thread.is_alive()
        assert not runtime._initialized
    finally:
        watcher.stop()


def test_blocked_scan_prevents_restart(runtime, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = ProposalWatcher._scan_proposals
    def blocked(watcher):
        entered.set()
        release.wait(10)
        return original(watcher)
    monkeypatch.setattr(ProposalWatcher, '_scan_proposals', blocked)
    runtime.start()
    watcher = runtime.proposal_system.watcher
    try:
        assert entered.wait(2)
        runtime.stop()
        assert watcher._thread.is_alive()
        assert not runtime.get_status()['running']
        with pytest.raises(RuntimeError, match='cleanup'):
            runtime.start()
        assert runtime.proposal_system.watcher is watcher
    finally:
        release.set()
        watcher._thread.join(2)
        runtime.stop()
    monkeypatch.setattr(ProposalWatcher, '_scan_proposals', original)
    runtime.start()
    assert runtime.proposal_system.watcher is not watcher


def test_interrupt_inside_watcher_start_retains_reference(runtime, monkeypatch):
    original = ProposalWatcher.start
    observed = []
    def interrupted(watcher):
        original(watcher)
        observed.append(watcher)
        raise KeyboardInterrupt
    monkeypatch.setattr(ProposalWatcher, 'start', interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            runtime.start()
        assert observed[0]._thread.is_alive()
        assert runtime.proposal_system.watcher is observed[0]
        runtime.stop()
        assert not observed[0]._thread.is_alive()
    finally:
        for watcher in observed:
            watcher.stop()


@pytest.mark.parametrize('exception', [KeyboardInterrupt, RuntimeError])
def test_cli_cleans_early_interruption(runtime, monkeypatch, exception):
    from elysia import cli
    original = runtime._init_proposal_system
    observed = []
    def interrupted():
        original()
        observed.append(runtime.proposal_system.watcher)
        raise exception('synthetic startup failure')
    monkeypatch.setattr(runtime, '_init_proposal_system', interrupted)
    monkeypatch.setattr(cli, 'ElysiaRuntime', lambda config: runtime)
    try:
        if exception is KeyboardInterrupt:
            try:
                cli.main(['run', '--no-api', '--no-webscout'])
            except KeyboardInterrupt:
                pytest.fail('CLI did not handle startup interruption')
        else:
            with pytest.raises(RuntimeError, match='synthetic startup failure'):
                cli.main(['run', '--no-api', '--no-webscout'])
        assert not observed[0]._thread.is_alive()
        assert not runtime.get_status()['running']
    finally:
        for watcher in observed:
            watcher.stop()


def test_restart_watcher_detects_proposal(runtime, monkeypatch):
    runtime.start()
    old = runtime.proposal_system.watcher
    runtime.stop()
    detected = threading.Event()
    def on_event(event):
        if event.type == 'proposal_created' and event.payload['proposal_id'] == 'synthetic':
            detected.set()
    runtime.event_bus.subscribe(on_event)
    proposal = runtime.config.proposals_root / 'synthetic'
    proposal.mkdir()
    (proposal / 'metadata.json').write_text(json.dumps({
        'proposal_id': 'synthetic', 'title': 'test', 'status': 'research',
        'created_by': 'test', 'created_at': '2026-01-01T00:00:00Z'}))
    runtime.start()
    assert runtime.proposal_system.watcher is not old
    assert detected.wait(2)
