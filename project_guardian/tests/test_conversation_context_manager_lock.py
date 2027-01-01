"""Regression coverage for nested save locking in ConversationContextManager."""

import json
from threading import Event, Thread

from project_guardian.conversation_context_manager import ConversationContextManager


def _run_bounded(callback, timeout=2):
    done = Event()
    errors = []

    def runner():
        try:
            callback()
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            done.set()

    worker = Thread(target=runner, daemon=True)
    worker.start()
    assert done.wait(timeout=timeout), "conversation operation deadlocked while saving"
    assert not errors, errors[0]


def _manager(path):
    return ConversationContextManager(
        persona_forge=object(),
        memory_core=object(),
        storage_path=str(path),
    )


def test_start_end_save_and_reload_without_nested_lock_deadlock(tmp_path):
    storage = tmp_path / "conversation_context.json"
    manager = _manager(storage)

    _run_bounded(manager.start_conversation, timeout=2)
    session_id = manager.active_session_id
    assert session_id in manager.sessions

    persisted = json.loads(storage.read_text(encoding="utf-8"))
    assert session_id in persisted["sessions"]

    _run_bounded(lambda: manager.end_conversation(session_id), timeout=2)
    persisted = json.loads(storage.read_text(encoding="utf-8"))
    assert persisted["sessions"][session_id]["ended_at"] is not None

    reloaded = _manager(storage)
    reloaded.load()
    assert reloaded.active_session_id is None
    assert reloaded.sessions[session_id].ended_at is not None


def test_concurrent_starts_serialize_real_saves(tmp_path):
    storage = tmp_path / "conversation_context.json"
    manager = _manager(storage)
    errors = []
    threads = []

    def start(index):
        try:
            manager.start_conversation(session_id=f"session-{index}")
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    for index in range(4):
        worker = Thread(target=start, args=(index,), daemon=True)
        threads.append(worker)
        worker.start()

    for worker in threads:
        worker.join(timeout=2)
        assert not worker.is_alive(), "concurrent save did not complete"

    assert not errors, errors[0]
    persisted = json.loads(storage.read_text(encoding="utf-8"))
    assert {f"session-{index}" for index in range(4)} <= set(persisted["sessions"])
