# project_guardian/tests/test_autonomy_safe_fallback.py
"""Autonomy-safe fail-closed paths when unified routing is off or unified raises (root elysia.py)."""

import importlib.util
from pathlib import Path

_ROOT_ELYSIA = Path(__file__).resolve().parents[2] / "elysia.py"


def _load_unified_elysia_system():
    spec = importlib.util.spec_from_file_location("elysia_root_app", _ROOT_ELYSIA)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod.UnifiedElysiaSystem


def test_autonomy_safe_llm_fail_closed_when_unified_disabled(monkeypatch):
    UnifiedElysiaSystem = _load_unified_elysia_system()

    inst = UnifiedElysiaSystem.__new__(UnifiedElysiaSystem)
    inst._last_autonomy_unified_meta = None
    inst.guardian = None
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: False)

    reply, err = UnifiedElysiaSystem._llm_completion(
        inst,
        [{"role": "user", "content": "x"}],
        10,
        module_name="planner",
        require_autonomy_safe_reasoning=True,
    )
    assert reply == ""
    assert err == "autonomy_safe_unified_router_disabled"
    meta = inst._last_autonomy_unified_meta
    assert meta is not None
    assert meta.get("autonomy_reasoning_safe_required") is True
    assert meta.get("autonomy_reasoning_block_reason") == "unified_router_disabled"
    assert meta.get("autonomy_reasoning_actual_backend") == "none"
    assert meta.get("backend") == "none"


def test_autonomy_safe_llm_fail_closed_on_unified_exception(monkeypatch):
    UnifiedElysiaSystem = _load_unified_elysia_system()

    def boom(**kwargs):
        raise RuntimeError("unified_down")

    monkeypatch.setattr("project_guardian.unified_llm_route.unified_chat_completion", boom)

    inst = UnifiedElysiaSystem.__new__(UnifiedElysiaSystem)
    inst._last_autonomy_unified_meta = None
    inst.guardian = None
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: True)
    monkeypatch.setattr(inst, "_mistral_model_for_chat", lambda: "mistral")
    monkeypatch.setattr(inst, "_llm_completion_cloud_openai", lambda m, t: ("", "skip"))
    monkeypatch.setattr(inst, "_llm_completion_cloud_openrouter", lambda m, t: ("", "skip"))

    reply, err = UnifiedElysiaSystem._llm_completion(
        inst,
        [{"role": "user", "content": "x"}],
        10,
        module_name="planner",
        require_autonomy_safe_reasoning=True,
    )
    assert reply == ""
    assert err == "autonomy_safe_unified_chat_failed"
    meta = inst._last_autonomy_unified_meta
    assert meta.get("autonomy_reasoning_block_reason") == "unified_chat_failed"
    assert meta.get("autonomy_reasoning_actual_backend") == "none"


def test_non_autonomy_llm_still_uses_cloud_fallback_when_unified_disabled(monkeypatch):
    UnifiedElysiaSystem = _load_unified_elysia_system()

    calls: list = []

    def fake_fallback(*args, **kwargs):
        calls.append(kwargs.get("caller", ""))
        return ("fallback_ok", "")

    monkeypatch.setattr(
        "project_guardian.elysia_llm_fallback.elysia_cloud_fallback_completion",
        fake_fallback,
    )

    inst = UnifiedElysiaSystem.__new__(UnifiedElysiaSystem)
    inst._last_autonomy_unified_meta = None
    inst.guardian = None
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: False)

    reply, err = UnifiedElysiaSystem._llm_completion(
        inst,
        [{"role": "user", "content": "x"}],
        10,
        module_name="planner",
        require_autonomy_safe_reasoning=False,
    )
    assert reply == "fallback_ok" and err == ""
    assert calls and "UnifiedElysiaSystem._llm_completion" in calls[0]


def test_prior_autonomy_meta_cleared_after_non_safe_unified_disabled_fallback(monkeypatch):
    """Non-safe cloud fallback must not leave _last_autonomy_unified_meta from a prior safe call."""
    UnifiedElysiaSystem = _load_unified_elysia_system()

    def ok_unified(**kwargs):
        return ("ok", "", {"backend": "openai", "autonomy_reasoning_safe_required": True})

    monkeypatch.setattr("project_guardian.unified_llm_route.unified_chat_completion", ok_unified)

    inst = UnifiedElysiaSystem.__new__(UnifiedElysiaSystem)
    inst.guardian = None
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: True)
    monkeypatch.setattr(inst, "_mistral_model_for_chat", lambda: "mistral")
    monkeypatch.setattr(inst, "_llm_completion_cloud_openai", lambda m, t: ("", ""))
    monkeypatch.setattr(inst, "_llm_completion_cloud_openrouter", lambda m, t: ("", ""))

    UnifiedElysiaSystem._llm_completion(
        inst,
        [{"role": "user", "content": "a"}],
        10,
        module_name="planner",
        require_autonomy_safe_reasoning=True,
    )
    assert inst._last_autonomy_unified_meta is not None

    def fake_fallback(*args, **kwargs):
        return ("fallback_ok", "")

    monkeypatch.setattr(
        "project_guardian.elysia_llm_fallback.elysia_cloud_fallback_completion",
        fake_fallback,
    )
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: False)

    reply, err = UnifiedElysiaSystem._llm_completion(
        inst,
        [{"role": "user", "content": "b"}],
        10,
        module_name="planner",
        require_autonomy_safe_reasoning=False,
    )
    assert reply == "fallback_ok" and err == ""
    assert inst._last_autonomy_unified_meta is None


def test_prior_autonomy_meta_cleared_after_non_safe_unified_exception_fallback(monkeypatch):
    """Non-safe exception→cloud fallback must not retain prior autonomy unified meta."""
    UnifiedElysiaSystem = _load_unified_elysia_system()

    def ok_unified(**kwargs):
        return ("ok", "", {"backend": "openrouter"})

    monkeypatch.setattr("project_guardian.unified_llm_route.unified_chat_completion", ok_unified)

    inst = UnifiedElysiaSystem.__new__(UnifiedElysiaSystem)
    inst.guardian = None
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: True)
    monkeypatch.setattr(inst, "_mistral_model_for_chat", lambda: "mistral")
    monkeypatch.setattr(inst, "_llm_completion_cloud_openai", lambda m, t: ("", ""))
    monkeypatch.setattr(inst, "_llm_completion_cloud_openrouter", lambda m, t: ("", ""))

    UnifiedElysiaSystem._llm_completion(
        inst,
        [{"role": "user", "content": "a"}],
        10,
        module_name="planner",
        require_autonomy_safe_reasoning=True,
    )
    assert inst._last_autonomy_unified_meta.get("backend") == "openrouter"

    calls = {"n": 0}

    def flaky_unified(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("unified_down")
        return ("z", "", {"backend": "ollama"})

    monkeypatch.setattr("project_guardian.unified_llm_route.unified_chat_completion", flaky_unified)

    def fake_fallback(*args, **kwargs):
        return ("fb_exc", "")

    monkeypatch.setattr(
        "project_guardian.elysia_llm_fallback.elysia_cloud_fallback_completion",
        fake_fallback,
    )

    reply, err = UnifiedElysiaSystem._llm_completion(
        inst,
        [{"role": "user", "content": "b"}],
        10,
        module_name="planner",
        require_autonomy_safe_reasoning=False,
    )
    assert reply == "fb_exc" and err == ""
    assert inst._last_autonomy_unified_meta is None


def test_operator_chat_with_llm_unified_path_unchanged(monkeypatch):
    """Operator path must not force autonomy-safe routing."""
    UnifiedElysiaSystem = _load_unified_elysia_system()

    captured: dict = {}

    def fake_unified(**kwargs):
        captured["safe"] = kwargs.get("require_autonomy_safe_reasoning")
        return ("hi", "", {"backend": "openai"})

    monkeypatch.setattr("project_guardian.unified_llm_route.unified_chat_completion", fake_unified)

    inst = UnifiedElysiaSystem.__new__(UnifiedElysiaSystem)
    inst.guardian = None
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: True)
    monkeypatch.setattr(inst, "_mistral_model_for_chat", lambda: "mistral")
    monkeypatch.setattr(inst, "_llm_completion_cloud_openai", lambda m, t: ("", ""))
    monkeypatch.setattr(inst, "_llm_completion_cloud_openrouter", lambda m, t: ("", ""))

    reply, err = UnifiedElysiaSystem.chat_with_llm(inst, "hello")
    assert reply == "hi" and not err
    assert captured.get("safe") is not True


def test_actual_llm_caller_reaches_safe_local_router_with_structured_prompt(monkeypatch):
    """Exercise the actual root caller and router body; only the local transport is mocked."""
    UnifiedElysiaSystem = _load_unified_elysia_system()

    captured = []

    class FakeMistralEngine:
        def __init__(self, model=None):
            self.model = model
            self._ollama_base = "http://127.0.0.1:11434"

        def complete_chat(self, messages, **kwargs):
            captured.append((list(messages), dict(kwargs), self.model))
            return '[{"thought":"synthetic summary","category":"consensus","priority":0.6}]'

    monkeypatch.setattr("project_guardian.mistral_engine.MistralEngine", FakeMistralEngine)

    inst = UnifiedElysiaSystem.__new__(UnifiedElysiaSystem)
    inst._last_autonomy_unified_meta = {"stale": True}
    inst.guardian = None
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: True)
    monkeypatch.setattr(inst, "_mistral_model_for_chat", lambda: "qwen3:4b")
    monkeypatch.setattr(
        inst,
        "_llm_completion_cloud_openai",
        lambda *a: (_ for _ in ()).throw(AssertionError("cloud must not run")),
    )
    monkeypatch.setattr(
        inst,
        "_llm_completion_cloud_openrouter",
        lambda *a: (_ for _ in ()).throw(AssertionError("cloud must not run")),
    )
    prompt_extra = {
        "task_text": "Condense disposable records",
        "context": {"memory_records": ["alpha", "beta"]},
        "output_schema": {"type": "array"},
        "task_type": "memory_condense",
    }

    reply, err = UnifiedElysiaSystem._llm_completion(
        inst,
        [{"role": "user", "content": "structured condensation"}],
        100,
        module_name="memory_condense",
        agent_name=None,
        prompt_extra=prompt_extra,
        skip_capability_preamble=True,
        require_autonomy_safe_reasoning=True,
    )

    assert reply.startswith("[") and err == ""
    assert len(captured) == 1
    assert captured[0][1]["task_type"] == "memory_condense"
    assert captured[0][1]["context"] == {"memory_records": ["alpha", "beta"]}
    assert inst._last_autonomy_unified_meta["backend"] == "ollama"
    assert inst._last_autonomy_unified_meta["autonomy_reasoning_actual_backend"] == "ollama"
    assert "stale" not in inst._last_autonomy_unified_meta


def test_actual_llm_caller_keeps_safe_nonlocal_endpoint_fail_closed(monkeypatch):
    UnifiedElysiaSystem = _load_unified_elysia_system()

    class NonlocalEngine:
        def __init__(self, model=None):
            self._ollama_base = "https://models.example.test:11434"

        def complete_chat(self, *args, **kwargs):
            raise AssertionError("nonlocal transport must not run")

    monkeypatch.setattr("project_guardian.mistral_engine.MistralEngine", NonlocalEngine)
    inst = UnifiedElysiaSystem.__new__(UnifiedElysiaSystem)
    inst._last_autonomy_unified_meta = {"stale": True}
    inst.guardian = None
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: True)
    monkeypatch.setattr(inst, "_mistral_model_for_chat", lambda: "qwen3:4b")
    monkeypatch.setattr(
        inst,
        "_llm_completion_cloud_openai",
        lambda *a: (_ for _ in ()).throw(AssertionError("cloud must not run")),
    )
    monkeypatch.setattr(
        inst,
        "_llm_completion_cloud_openrouter",
        lambda *a: (_ for _ in ()).throw(AssertionError("cloud must not run")),
    )

    reply, err = UnifiedElysiaSystem._llm_completion(
        inst,
        [{"role": "user", "content": "private synthetic record"}],
        20,
        module_name="planner",
        require_autonomy_safe_reasoning=True,
    )

    assert reply == ""
    assert err == "autonomy_safe_local_endpoint_not_loopback"
    assert inst._last_autonomy_unified_meta["backend"] == "none"
    assert inst._last_autonomy_unified_meta["autonomy_reasoning_actual_backend"] == "none"
    assert "stale" not in inst._last_autonomy_unified_meta


def test_structured_condensation_refusal_preserves_original_records_without_save(monkeypatch):
    UnifiedElysiaSystem = _load_unified_elysia_system()

    class NonlocalEngine:
        def __init__(self, model=None):
            self._ollama_base = "https://models.example.test:11434"

        def complete_chat(self, *args, **kwargs):
            raise AssertionError("nonlocal transport must not run")

    class Memory:
        def __init__(self):
            self.memory_log = [
                {"thought": "synthetic one", "category": "general", "priority": 0.4},
                {"thought": "synthetic two", "category": "general", "priority": 0.5},
            ]
            self.save_calls = 0

        def _save(self):
            self.save_calls += 1

    class Guardian:
        def __init__(self):
            self.memory = Memory()

    monkeypatch.setattr("project_guardian.mistral_engine.MistralEngine", NonlocalEngine)
    inst = UnifiedElysiaSystem.__new__(UnifiedElysiaSystem)
    inst._last_autonomy_unified_meta = None
    inst.guardian = Guardian()
    monkeypatch.setattr(inst, "_unified_chat_llm_router_enabled", lambda: True)
    monkeypatch.setattr(inst, "_mistral_model_for_chat", lambda: "qwen3:4b")
    monkeypatch.setattr(
        inst,
        "_llm_completion_cloud_openai",
        lambda *a: (_ for _ in ()).throw(AssertionError("cloud must not run")),
    )
    monkeypatch.setattr(
        inst,
        "_llm_completion_cloud_openrouter",
        lambda *a: (_ for _ in ()).throw(AssertionError("cloud must not run")),
    )
    before = [dict(row) for row in inst.guardian.memory.memory_log]

    changed = UnifiedElysiaSystem.condense_memory_with_ai(
        inst,
        memory_threshold=1,
        chunk_size=10,
        max_to_condense=10,
        max_workers=1,
    )

    assert changed is False
    assert inst.guardian.memory.memory_log == before
    assert inst.guardian.memory.save_calls == 0
    assert inst._last_autonomy_unified_meta["backend"] == "none"
    assert (
        inst._last_autonomy_unified_meta["autonomy_reasoning_block_reason"]
        == "local_endpoint_not_loopback"
    )
