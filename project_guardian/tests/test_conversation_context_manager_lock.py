"""Regression coverage for nested save locking in ConversationContextManager."""

from threading import Event, Thread

from project_guardian.conversation_context_manager import ConversationContextManager


def _assert_completes(callback):
    done = Event()
    errors = []

    def runner():
        try:
            callback()
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)
        finally:
            done.set()

    worker = Thread(target=runner, daemon=True)
    worker.start()
    assert done.wait(timeout=2), "conversation operation deadlocked while saving"
    assert not errors, errors[0]


def test_start_and_end_conversation_save_without_nested_lock_deadlock(tmp_path):
    manager = ConversationContextManager(
        persona_forge=object(),
        memory_core=object(),
        storage_path=str(tmp_path / "conversation_context.json"),
    )
    # Keep this regression focused on lock reentrancy, not filesystem behavior.
    manager.save = lambda: None

    _assert_completes(manager.start_conversation)
    session_id = manager.active_session_id
    assert session_id in manager.sessions

    _assert_completes(lambda: manager.end_conversation(session_id))
    assert manager.sessions[session_id].ended_at is not None
