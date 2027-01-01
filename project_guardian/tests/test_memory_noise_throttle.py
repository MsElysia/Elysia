"""Regression coverage for the bounded routine-memory throttle cache."""
from project_guardian import memory_noise


def test_routine_throttle_cache_bounds_fresh_fingerprints(monkeypatch):
    monkeypatch.setattr(memory_noise, "host_system_memory_fraction", lambda: 0.90)
    monkeypatch.setenv("ELYSIA_ROUTINE_REMEMBER_THROTTLE_SEC", "3600")

    with memory_noise._ROUTINE_THROTTLE_LOCK:
        memory_noise._ROUTINE_THROTTLE_LAST.clear()

    try:
        total = memory_noise._ROUTINE_THROTTLE_MAX_KEYS + 1
        for index in range(total):
            thought = f"[autonomy] no_op unique-fingerprint-{index}"
            assert not memory_noise.routine_autonomy_remember_suppressed(
                "autonomy", 0.10, thought
            )

        with memory_noise._ROUTINE_THROTTLE_LOCK:
            keys = set(memory_noise._ROUTINE_THROTTLE_LAST)

        assert len(keys) == memory_noise._ROUTINE_THROTTLE_MAX_KEYS
        assert (
            memory_noise._routine_throttle_fingerprint(
                "autonomy", "[autonomy] no_op unique-fingerprint-0"
            )
            not in keys
        )
        assert (
            memory_noise._routine_throttle_fingerprint(
                "autonomy", f"[autonomy] no_op unique-fingerprint-{total - 1}"
            )
            in keys
        )
    finally:
        with memory_noise._ROUTINE_THROTTLE_LOCK:
            memory_noise._ROUTINE_THROTTLE_LAST.clear()
