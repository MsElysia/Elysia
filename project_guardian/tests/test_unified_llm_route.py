# project_guardian/tests/test_unified_llm_route.py
"""Unified chat route: prompt stack parity on cloud paths (no live APIs)."""

import pytest


@pytest.fixture
def patch_quota_guards(monkeypatch):
    """Keep OpenAI in the provider order for short prompts."""
    monkeypatch.setattr(
        "project_guardian.openai_degraded.openai_insufficient_quota_reasoning_blocked",
        lambda: False,
    )
    monkeypatch.setattr(
        "project_guardian.openai_degraded.openai_reasoning_long_cooldown_active",
        lambda: False,
    )


def test_unified_chat_openai_prepends_guardian_prompt_stack(patch_quota_guards, monkeypatch):
    from project_guardian.unified_llm_route import unified_chat_completion

    monkeypatch.setattr(
        "project_guardian.unified_llm_route.decide_chat_llm_backend",
        lambda user_text, registry=None: ("openai", "test_route"),
    )
    monkeypatch.setattr(
        "project_guardian.unified_llm_route.try_chat_capability_execute",
        lambda *a, **k: None,
    )

    captured = []

    def openai_capture(messages, max_tokens):
        captured.append(list(messages))
        return "ok", ""

    reply, err, meta = unified_chat_completion(
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=50,
        guardian=None,
        cloud_openai_call=openai_capture,
        cloud_openrouter_call=lambda m, mt: ("", "skip"),
        module_name="planner",
        agent_name="orchestrator",
    )

    assert reply == "ok" and not err
    assert captured
    assert captured[0][0]["role"] == "system"
    body = captured[0][0]["content"].lower()
    assert "planner" in body or "elysia" in body
    assert meta.get("backend") == "openai"


def test_unified_chat_openrouter_prepends_same_stack(patch_quota_guards, monkeypatch):
    from project_guardian.unified_llm_route import unified_chat_completion

    monkeypatch.setattr(
        "project_guardian.unified_llm_route.decide_chat_llm_backend",
        lambda user_text, registry=None: ("openrouter", "or_test"),
    )
    monkeypatch.setattr(
        "project_guardian.unified_llm_route.try_chat_capability_execute",
        lambda *a, **k: None,
    )

    captured = []

    def or_capture(messages, max_tokens):
        captured.append(list(messages))
        return "ok", ""

    reply, err, meta = unified_chat_completion(
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=50,
        guardian=None,
        cloud_openai_call=lambda m, mt: ("", "skip"),
        cloud_openrouter_call=or_capture,
        module_name="planner",
        agent_name="orchestrator",
    )

    assert reply == "ok" and not err
    assert captured[0][0]["role"] == "system"
    assert "planner" in captured[0][0]["content"].lower() or "elysia" in captured[0][0]["content"].lower()
    assert meta.get("backend") == "openrouter"


def test_unified_chat_cloud_logs_prompt_stack_fields(caplog, patch_quota_guards, monkeypatch):
    import logging

    caplog.set_level(logging.INFO)
    from project_guardian.unified_llm_route import unified_chat_completion

    monkeypatch.setattr(
        "project_guardian.unified_llm_route.decide_chat_llm_backend",
        lambda user_text, registry=None: ("openai", "t"),
    )
    monkeypatch.setattr(
        "project_guardian.unified_llm_route.try_chat_capability_execute",
        lambda *a, **k: None,
    )

    unified_chat_completion(
        messages=[{"role": "user", "content": "x"}],
        max_tokens=10,
        guardian=None,
        cloud_openai_call=lambda m, mt: ("r", ""),
        cloud_openrouter_call=lambda m, mt: ("", ""),
        module_name="planner",
        agent_name="orchestrator",
    )
    text = caplog.text
    assert "prompt_core_name=" in text or "prompt_core_name=elysia_core" in text.replace(" ", "")
    assert "legacy_prompt_path=False" in text
    assert "module_name=planner" in text


def test_unified_chat_invalid_module_raises():
    from project_guardian.unified_llm_route import unified_chat_completion

    with pytest.raises(ValueError, match="module_name"):
        unified_chat_completion(
            messages=[{"role": "user", "content": "a"}],
            max_tokens=5,
            guardian=None,
            cloud_openai_call=lambda m, mt: ("", ""),
            cloud_openrouter_call=lambda m, mt: ("", ""),
            module_name="   ",
            agent_name=None,
        )


def test_decide_chat_backend_unchanged_inputs(patch_quota_guards, monkeypatch):
    """Provider selection still uses user_text + registry; only messages to cloud gain the stack."""
    from project_guardian import unified_llm_route as u

    calls = []

    def capture_backend(user_text, registry=None):
        calls.append((user_text, registry))
        return ("openai", "ok")

    monkeypatch.setattr(u, "decide_chat_llm_backend", capture_backend)
    monkeypatch.setattr(u, "try_chat_capability_execute", lambda *a, **k: None)

    u.unified_chat_completion(
        messages=[{"role": "user", "content": "hello world"}],
        max_tokens=20,
        guardian=None,
        cloud_openai_call=lambda m, mt: ("x", ""),
        cloud_openrouter_call=lambda m, mt: ("", ""),
        module_name="planner",
        agent_name="orchestrator",
    )
    assert calls and calls[0][0] == "hello world"


class _FakeSafeEngine:
    calls = []
    base_url = "http://127.0.0.1:11434"
    response = "safe_ok"
    error = None

    def __init__(self, model=None):
        self.model = model
        self._ollama_base = self.base_url

    def complete_chat(self, messages, **kwargs):
        type(self).calls.append((list(messages), dict(kwargs), self.model))
        if self.error is not None:
            raise self.error
        return self.response


@pytest.fixture
def fake_safe_engine(monkeypatch):
    from project_guardian import mistral_engine

    _FakeSafeEngine.calls = []
    _FakeSafeEngine.base_url = "http://127.0.0.1:11434"
    _FakeSafeEngine.response = "safe_ok"
    _FakeSafeEngine.error = None
    monkeypatch.setattr(mistral_engine, "MistralEngine", _FakeSafeEngine)
    return _FakeSafeEngine


def test_autonomy_safe_route_uses_one_loopback_ollama_call_and_structured_prompt(
    fake_safe_engine, monkeypatch
):
    from project_guardian import unified_llm_route as u

    monkeypatch.setattr(
        u,
        "decide_chat_llm_backend",
        lambda *a, **k: pytest.fail("safe route must not run ordinary provider selection"),
    )
    monkeypatch.setattr(
        u,
        "try_chat_capability_execute",
        lambda *a, **k: pytest.fail("safe route must not execute a capability"),
    )
    monkeypatch.setattr(
        u,
        "build_chat_capability_preamble",
        lambda *a, **k: pytest.fail("safe route must not disclose a capability preamble"),
    )

    class Guardian:
        _orchestration_registry = object()

    cloud_calls = []
    prompt_extra = {
        "task_text": "Condense disposable records",
        "context": {"records": ["synthetic-a", "synthetic-b"]},
        "output_schema": {"type": "array"},
        "task_type": "memory_condense",
    }
    reply, err, meta = u.unified_chat_completion(
        messages=[{"role": "user", "content": "structured task"}],
        max_tokens=80,
        guardian=Guardian(),
        cloud_openai_call=lambda *a: cloud_calls.append("openai") or ("bad", ""),
        cloud_openrouter_call=lambda *a: cloud_calls.append("openrouter") or ("bad", ""),
        mistral_model="qwen3:4b",
        module_name="memory_condense",
        prompt_extra=prompt_extra,
        require_autonomy_safe_reasoning=True,
    )

    assert (reply, err) == ("safe_ok", "")
    assert cloud_calls == []
    assert len(fake_safe_engine.calls) == 1
    messages, kwargs, model = fake_safe_engine.calls[0]
    assert messages == [{"role": "user", "content": "structured task"}]
    assert model == "qwen3:4b"
    assert kwargs["module_name"] == "memory_condense"
    assert kwargs["task_text"] == "Condense disposable records"
    assert kwargs["context"] == {"records": ["synthetic-a", "synthetic-b"]}
    assert kwargs["output_schema"] == {"type": "array"}
    assert kwargs["task_type"] == "memory_condense"
    assert meta["backend"] == "ollama"
    assert meta["autonomy_reasoning_safe_required"] is True
    assert meta["autonomy_reasoning_actual_backend"] == "ollama"
    assert not meta.get("autonomy_reasoning_block_reason")


@pytest.mark.parametrize(
    ("base_url", "expected_error"),
    [
        ("", "autonomy_safe_local_endpoint_missing"),
        ("https://models.example.test:11434", "autonomy_safe_local_endpoint_not_loopback"),
        ("http://user:pass@127.0.0.1:11434", "autonomy_safe_local_endpoint_credentials"),
    ],
)
def test_autonomy_safe_route_rejects_unadmitted_endpoint_without_any_transport(
    fake_safe_engine, base_url, expected_error
):
    from project_guardian.unified_llm_route import unified_chat_completion

    fake_safe_engine.base_url = base_url
    fake_safe_engine.error = AssertionError("transport must not run")
    cloud_calls = []
    reply, err, meta = unified_chat_completion(
        messages=[{"role": "user", "content": "private synthetic record"}],
        max_tokens=20,
        guardian=None,
        cloud_openai_call=lambda *a: cloud_calls.append("openai") or ("bad", ""),
        cloud_openrouter_call=lambda *a: cloud_calls.append("openrouter") or ("bad", ""),
        module_name="planner",
        agent_name="orchestrator",
        require_autonomy_safe_reasoning=True,
    )

    assert reply == ""
    assert err == expected_error
    assert fake_safe_engine.calls == []
    assert cloud_calls == []
    assert meta["backend"] == "none"
    assert meta["autonomy_reasoning_actual_backend"] == "none"
    assert meta["autonomy_reasoning_block_reason"] == expected_error.removeprefix("autonomy_safe_")


@pytest.mark.parametrize(
    ("response", "raised", "expected_error"),
    [
        ("", None, "autonomy_safe_local_empty_response"),
        ("   ", None, "autonomy_safe_local_empty_response"),
        ("ignored", RuntimeError("offline"), "autonomy_safe_local_transport_failed"),
    ],
)
def test_autonomy_safe_route_fails_closed_without_cloud_fallback(
    fake_safe_engine, response, raised, expected_error
):
    from project_guardian.unified_llm_route import unified_chat_completion

    fake_safe_engine.response = response
    fake_safe_engine.error = raised
    cloud_calls = []
    reply, err, meta = unified_chat_completion(
        messages=[{"role": "user", "content": "private synthetic record"}],
        max_tokens=20,
        guardian=None,
        cloud_openai_call=lambda *a: cloud_calls.append("openai") or ("bad", ""),
        cloud_openrouter_call=lambda *a: cloud_calls.append("openrouter") or ("bad", ""),
        module_name="planner",
        agent_name="orchestrator",
        require_autonomy_safe_reasoning=True,
    )

    assert reply == ""
    assert err == expected_error
    assert len(fake_safe_engine.calls) == 1
    assert cloud_calls == []
    assert meta["backend"] == "none"
    assert meta["autonomy_reasoning_actual_backend"] == "none"


@pytest.mark.parametrize("selector", [None, "true", 1, {}, []])
def test_autonomy_safe_route_rejects_malformed_selector_without_transport(selector):
    from project_guardian.unified_llm_route import unified_chat_completion

    calls = []
    reply, err, meta = unified_chat_completion(
        messages=[{"role": "user", "content": "x"}],
        max_tokens=10,
        guardian=None,
        cloud_openai_call=lambda *a: calls.append("openai") or ("bad", ""),
        cloud_openrouter_call=lambda *a: calls.append("openrouter") or ("bad", ""),
        module_name="planner",
        agent_name="orchestrator",
        require_autonomy_safe_reasoning=selector,
    )

    assert (reply, err) == ("", "autonomy_safe_policy_invalid")
    assert calls == []
    assert meta["backend"] == "none"
    assert meta["autonomy_reasoning_actual_backend"] == "none"
    assert meta["autonomy_reasoning_block_reason"] == "policy_invalid"


def test_explicit_false_preserves_ordinary_cloud_routing(patch_quota_guards, monkeypatch):
    from project_guardian import unified_llm_route as u

    monkeypatch.setattr(
        u,
        "decide_chat_llm_backend",
        lambda user_text, registry=None: ("openai", "ordinary_test"),
    )
    reply, err, meta = u.unified_chat_completion(
        messages=[{"role": "user", "content": "ordinary"}],
        max_tokens=10,
        guardian=None,
        cloud_openai_call=lambda *a: ("ordinary_ok", ""),
        cloud_openrouter_call=lambda *a: ("", "not called"),
        module_name="planner",
        agent_name="orchestrator",
        require_autonomy_safe_reasoning=False,
    )

    assert (reply, err) == ("ordinary_ok", "")
    assert meta["backend"] == "openai"
    assert "autonomy_reasoning_safe_required" not in meta
