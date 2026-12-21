"""MemoryCore-owned failure diagnostics must not expose synthetic private data."""
import json
import logging
import os
import sys
import traceback
import types

import pytest

from project_guardian import memory as module
from project_guardian.memory import MemoryCore

FACT = "SYNTH_PRIVATE_FACT_A complete synthetic sentence"
QUERY = "SYNTH_PRIVATE_QUERY_B"
ID = "SYNTH_PRIVATE_ID_C"
ERR = "SYNTH_PRIVATE_ERROR_D"
PATH_MARK = "SYNTH_PRIVATE_PATH_E"


class PrivateFailure(RuntimeError):
    def __init__(self, detail):
        super().__init__(detail)
        self.formatted = 0
    def __str__(self):
        self.formatted += 1
        return super().__str__()
    def __repr__(self):
        self.formatted += 1
        return super().__repr__()


@pytest.fixture
def fixture(tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    path = tmp_path / (PATH_MARK + ".json")
    core = MemoryCore(str(path), enable_timeline_logging=False, enable_vector_search=False)
    core.remember(FACT + " " + QUERY, priority=1.0, metadata={"id": ID})
    caplog.clear()
    capsys.readouterr()
    return path, core


def assert_private(capsys, caplog, *, extra="", operation=None):
    out, err = capsys.readouterr()
    owned = [r for r in caplog.records if r.name == module.logger.name]
    logs = "\n".join(logging.Formatter("%(levelname)s %(message)s").format(r) for r in owned)
    assert not any(r.exc_info or r.stack_info for r in owned)
    for channel in (out, err, logs, extra):
        assert all(marker not in channel for marker in (FACT, QUERY, ID, ERR, PATH_MARK)), channel
    if operation:
        assert operation in (out + err + logs + extra)
    caplog.clear()


def private_failure():
    return PrivateFailure(" ".join((ERR, FACT, QUERY, ID, PATH_MARK)))


def fail(exc):
    def bad(*args, **kwargs):
        raise exc
    return bad


def test_timeline_publish_preserves_committed_receipt(fixture, capsys, caplog):
    path, core = fixture
    faults = []
    def publish(**kwargs):
        error = PrivateFailure(ERR + " " + kwargs["summary"] + " " + ID)
        faults.append(error)
        raise error
    core.timeline = types.SimpleNamespace(log_event=publish)
    core.enable_timeline_logging = True
    receipt = core._remember_with_receipt(FACT, "fact", 1.0, {"id": ID})
    assert receipt["thought"] == FACT
    assert json.loads(path.read_text())[-1] == receipt
    assert faults and faults[0].formatted == 0
    assert_private(capsys, caplog, operation="TimelineMemory logging failed")


@pytest.mark.parametrize("fault", ["replace", "write"])
def test_primary_failed_save_redacts_stdout_and_rendered_exception(fixture, monkeypatch, capsys, caplog, fault):
    path, core = fixture
    core.max_memories = 1
    prior, previous_rows = path.read_bytes(), core.dump_all()
    calls = []
    def faulty(*args, **kwargs):
        calls.append(True)
        raise PermissionError(13, ERR, str(path))
    with monkeypatch.context() as patch:
        if fault == "replace":
            patch.setattr(os, "replace", faulty)
        else:
            patch.setattr(os, "fsync", faulty)
        with pytest.raises(RuntimeError, match="durable save failed") as exc:
            core.remember(FACT, priority=1.0)
    assert len(calls) == 3
    assert path.read_bytes() == prior and core.dump_all() == previous_rows
    assert not core.persistence_blocked
    formatted = "".join(traceback.format_exception(exc.type, exc.value, exc.tb))
    assert_private(capsys, caplog, extra=formatted, operation="Save failed after retries")
    core.remember("Synthetic healthy retry", priority=1.0)
    assert MemoryCore(str(path), enable_timeline_logging=False).dump_all() == core.dump_all()


def test_load_failure_status_and_log_redacted_then_reload(fixture, monkeypatch, capsys, caplog):
    path, core = fixture
    prior = path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(core, "_read_decoded_primary", fail(PermissionError(13, ERR, str(path))))
        core.load()
    state = core.get_memory_state()
    assert state["persistence_blocked"] and state["memory_count"] is None
    assert "reload" in state["last_load_error"]
    assert_private(capsys, caplog, extra=json.dumps(state), operation="authoritative history unreadable")
    with pytest.raises(RuntimeError, match="persistence blocked"):
        core.remember(FACT, priority=1.0)
    assert path.read_bytes() == prior
    core.load()
    assert core.get_memory_state()["last_load_error"] is None
    assert core.dump_all() == json.loads(prior)


def test_verified_read_suppresses_owned_chain_not_consumer(fixture, monkeypatch, capsys, caplog):
    path, core = fixture
    prior = path.read_bytes()
    trouble = private_failure()
    with monkeypatch.context() as patch:
        patch.setattr(core, "_read_decoded_primary", fail(trouble))
        with pytest.raises(RuntimeError, match="primary unavailable for verified read") as exc:
            core.verified_primary_snapshot()
    assert trouble.formatted == 0
    assert_private(capsys, caplog, extra="".join(traceback.format_exception(exc.type, exc.value, exc.tb)))
    assert path.read_bytes() == prior and not core.persistence_blocked
    consumer = ValueError("synthetic consumer exception")
    with pytest.raises(ValueError) as returned:
        with core.verified_primary_guard():
            raise consumer
    assert returned.value is consumer
    assert core.verified_primary_snapshot()[0] == json.loads(prior)


def test_lock_acquisition_and_stale_digest_diagnostics(fixture, monkeypatch, capsys, caplog):
    path, core = fixture
    original = path.read_bytes()
    original_open = os.open
    error = type("SYNTH_PRIVATE_ERROR_D", (RuntimeError,), {})(ERR)
    def bad_open(filename, *args, **kwargs):
        if str(filename).endswith(".memorycore.lock"):
            raise error
        return original_open(filename, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", bad_open)
        with pytest.raises(RuntimeError, match="lock unavailable") as exc:
            core.remember(FACT, priority=1.0)
    assert core.persistence_blocked and path.read_bytes() == original
    assert_private(capsys, caplog, extra=json.dumps(core.get_memory_state()) +
                   "".join(traceback.format_exception(exc.type, exc.value, exc.tb)))
    core.load()
    with monkeypatch.context() as patch:
        patch.setattr(core, "_current_primary_digest", fail(error))
        with pytest.raises(RuntimeError, match="primary read failed") as exc:
            core.remember(FACT, priority=1.0)
    assert core.persistence_blocked and path.read_bytes() == original
    assert_private(capsys, caplog, extra=json.dumps(core.get_memory_state()) +
                   "".join(traceback.format_exception(exc.type, exc.value, exc.tb)))
    core.load()
    assert core.dump_all() == json.loads(original) and not core.persistence_blocked


def test_lock_release_diagnostic_does_not_negate_primary_commit(fixture, monkeypatch, capsys, caplog):
    if os.name == "nt":
        pytest.skip("POSIX flock injection")
    import fcntl
    path, core = fixture
    original = fcntl.flock
    def bad_unlock(fd, operation):
        if operation == fcntl.LOCK_UN:
            raise OSError(5, ERR, str(path))
        return original(fd, operation)
    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", bad_unlock)
        receipt = core._remember_with_receipt(FACT, "fact", 1.0, {"id": ID})
    assert json.loads(path.read_text())[-1] == receipt
    assert_private(capsys, caplog, operation="process lock release failed")
    assert MemoryCore(str(path), enable_timeline_logging=False).dump_all() == core.dump_all()


def test_optional_mirror_failure_does_not_negate_primary_commit(fixture, monkeypatch, capsys, caplog):
    path, core = fixture
    error = private_failure()
    monkeypatch.setitem(sys.modules, "memory_storage_config", types.SimpleNamespace(
        notify_usb_persist_mirror=fail(error)))
    receipt = core._remember_with_receipt(FACT, "fact", 1.0, {"id": ID})
    assert json.loads(path.read_text())[-1] == receipt
    assert error.formatted == 0
    assert_private(capsys, caplog, operation="optional mirror failed")


def test_vector_init_failure_falls_back_to_keyword(fixture, monkeypatch, capsys, caplog):
    path, _ = fixture
    error = private_failure()
    monkeypatch.setattr(module, "MemoryVectorSearch", fail(error))
    core = MemoryCore(str(path), enable_vector_search=True, enable_timeline_logging=False)
    assert core.vector_search is None and core.search_semantic(QUERY)[0]["thought"].startswith(FACT)
    assert error.formatted == 0
    assert_private(capsys, caplog, operation="Failed to initialize vector search")


@pytest.mark.parametrize("fault", ["build-add", "add", "gate", "query", "query-stats"])
def test_vector_failures_private_and_primary_truthful(fixture, monkeypatch, capsys, caplog, fault):
    from project_guardian import memory_noise
    path, core = fixture
    prior = path.read_bytes()
    error = private_failure()
    core.vector_search = types.SimpleNamespace(
        add_memory=fail(error) if fault in ("build-add", "add") else lambda *a, **k: None,
        get_statistics=fail(error) if fault == "query-stats" else lambda: {},
        search_similar=fail(error) if fault == "query" else lambda *a, **k: [])
    core.enable_embeddings()
    core._vector_index_built = fault != "build-add"
    core._vector_embed_batch_every = 1
    if fault == "gate":
        monkeypatch.setattr(memory_noise, "is_embedding_entirely_skipped", fail(error))
    if fault in ("query", "query-stats"):
        assert core.search_semantic(QUERY)[0]["thought"].startswith(FACT)
        assert path.read_bytes() == prior
        operation = "Semantic search failed"
    else:
        receipt = core._remember_with_receipt(FACT, "fact", 1.0, {"id": ID})
        assert json.loads(path.read_text())[-1] == receipt
        operation = {"build-add": "Failed to index existing memory", "add": "Vector search indexing failed",
                     "gate": "Vector embed gate failed"}[fault]
    assert error.formatted == 0
    assert_private(capsys, caplog, operation=operation)


@pytest.mark.parametrize("fault", ["recall", "search", "history", "parse-recall", "parse-search", "parse-history", "stats"])
def test_timeline_query_parse_stats_failures_private(fixture, capsys, caplog, fault):
    path, core = fixture
    prior = path.read_bytes()
    error = private_failure()
    class BadRow(dict):
        get = fail(error)
    core.timeline = types.SimpleNamespace(
        query_events=(lambda **k: [BadRow()]) if fault.startswith("parse") else fail(error),
        get_statistics=fail(error))
    core.enable_timeline_logging = True
    if fault.endswith("recall"):
        assert core.recall_last(use_timeline=True)[0]["thought"].startswith(FACT)
    elif fault.endswith("search"):
        assert core.search_memories(QUERY, use_timeline=True)[0]["thought"].startswith(FACT)
    elif fault.endswith("history"):
        assert core.get_timeline_memories() == []
    else:
        assert "timeline_stats" not in core.get_memory_stats()
    assert path.read_bytes() == prior
    assert error.formatted == 0
    operation = ("Failed to parse timeline event" if fault.startswith("parse") else
                 {"recall": "TimelineMemory query failed", "search": "TimelineMemory search failed",
                  "history": "Error querying TimelineMemory", "stats": "Failed to get TimelineMemory stats"}[fault])
    assert_private(capsys, caplog, operation=operation)


def test_actual_restricted_fact_failure_then_recovery(fixture, monkeypatch, capsys, caplog):
    from project_guardian.restricted_runtime_adapter import API_PREFIX
    from test_control_panel_restricted_runtime import _panel, _auth
    path, core = fixture
    before = path.read_bytes()
    panel = _panel(core, config={"contained_startup": True, "memory_filepath": str(path)})
    client = panel.app.test_client()
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail(PermissionError(13, ERR, str(path))))
        response = client.post(API_PREFIX + "/facts", headers=_auth(panel), json={"statement": FACT})
    assert response.status_code >= 400
    assert path.read_bytes() == before
    assert_private(capsys, caplog, extra=response.get_data(as_text=True), operation="Save failed after retries")
    result = client.post(API_PREFIX + "/facts", headers=_auth(panel), json={"statement": FACT})
    assert result.status_code == 201 and result.get_json()["persistence_verified"]
