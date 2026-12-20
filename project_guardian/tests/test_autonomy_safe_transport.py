"""Actual Requests transport confinement for autonomy-safe Ollama completion."""

from __future__ import annotations

import json

import pytest


def _response(requests, request, status, payload, *, location=None):
    response = requests.Response()
    response.status_code = status
    response.url = request.url
    response.request = request
    response._content = json.dumps(payload).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    if location is not None:
        response.headers["Location"] = location
    return response


def _clear_proxy_environment(monkeypatch):
    for name in (
        "ALL_PROXY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "all_proxy",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)


def _run_safe_router():
    from project_guardian.unified_llm_route import unified_chat_completion

    return unified_chat_completion(
        messages=[{"role": "user", "content": "private synthetic record"}],
        max_tokens=20,
        guardian=None,
        cloud_openai_call=lambda *a: pytest.fail("cloud must not run"),
        cloud_openrouter_call=lambda *a: pytest.fail("cloud must not run"),
        mistral_model="qwen3:4b",
        module_name="planner",
        agent_name="orchestrator",
        require_autonomy_safe_reasoning=True,
    )


def test_safe_router_refuses_redirect_before_nonlocal_transport(monkeypatch):
    """A loopback health redirect cannot carry even synthetic data off-host."""
    import requests

    _clear_proxy_environment(monkeypatch)
    seen = []

    def send(_adapter, request, **kwargs):
        seen.append((request.url, request.body, dict(kwargs.get("proxies") or {})))
        if len(seen) == 1:
            return _response(
                requests,
                request,
                307,
                {},
                location="http://nonlocal.invalid/api/tags",
            )
        return _response(
            requests,
            request,
            200,
            {"models": [{"name": "qwen3:4b"}], "message": {"content": "unsafe"}},
        )

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    reply, err, meta = _run_safe_router()

    assert reply == ""
    assert err == "autonomy_safe_local_transport_failed"
    assert meta["backend"] == "none"
    assert len(seen) == 1
    assert seen[0][0] == "http://127.0.0.1:11434/api/tags"
    assert "nonlocal.invalid" not in seen[0][0]


def test_safe_router_ignores_environment_proxy_for_health_and_completion(monkeypatch):
    """The restricted path uses real Requests behavior without environment proxies."""
    import requests

    _clear_proxy_environment(monkeypatch)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    seen = []

    def send(_adapter, request, **kwargs):
        seen.append((request.url, request.body, dict(kwargs.get("proxies") or {})))
        if request.url.endswith("/api/tags"):
            payload = {"models": [{"name": "qwen3:4b"}]}
        else:
            payload = {"message": {"content": "safe_reply"}}
        return _response(requests, request, 200, payload)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    reply, err, meta = _run_safe_router()

    assert (reply, err) == ("safe_reply", "")
    assert meta["backend"] == "ollama"
    assert len(seen) == 3  # tags probe, chat probe, actual completion
    assert all(url.startswith("http://127.0.0.1:11434/api/") for url, _, _ in seen)
    assert all(proxies == {} for _, _, proxies in seen)


def test_safe_router_confines_generate_fallback_and_completion(monkeypatch):
    """Health fallback and the resulting generate call share the restricted transport."""
    import requests

    _clear_proxy_environment(monkeypatch)
    seen = []

    def send(_adapter, request, **kwargs):
        seen.append((request.url, request.body, dict(kwargs.get("proxies") or {})))
        if request.url.endswith("/api/tags"):
            return _response(requests, request, 200, {"models": [{"name": "qwen3:4b"}]})
        if request.url.endswith("/api/chat"):
            return _response(requests, request, 404, {})
        return _response(requests, request, 200, {"response": "generated_safe_reply"})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    reply, err, meta = _run_safe_router()

    assert (reply, err) == ("generated_safe_reply", "")
    assert meta["backend"] == "ollama"
    assert [url.rsplit("/", 1)[-1] for url, _, _ in seen] == [
        "tags",
        "chat",
        "generate",
        "generate",
    ]
    assert all(proxies == {} for _, _, proxies in seen)


def test_safe_completion_does_not_reuse_ordinary_cached_health(monkeypatch):
    """An ordinary cache cannot smuggle a remote URL into a later restricted call."""
    import requests

    from project_guardian.mistral_engine import MistralEngine
    from project_guardian.ollama_health import OllamaHealthResult

    _clear_proxy_environment(monkeypatch)
    seen = []

    def send(_adapter, request, **kwargs):
        seen.append(request.url)
        if request.url.endswith("/api/tags"):
            payload = {"models": [{"name": "qwen3:4b"}]}
        else:
            payload = {"message": {"content": "safe_reply"}}
        return _response(requests, request, 200, payload)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    engine = MistralEngine(model="qwen3:4b", ollama_url="http://localhost:11434")
    engine._ollama_health = OllamaHealthResult(
        ok=True,
        base_url="http://remote.invalid:11434",
        chat_url="http://remote.invalid:11434/api/chat",
        generate_url="http://remote.invalid:11434/api/generate",
        prefer_generate=False,
        detail="ordinary_cache",
    )

    reply = engine.complete_chat(
        [{"role": "user", "content": "private synthetic record"}],
        max_tokens=20,
        module_name="planner",
        agent_name="orchestrator",
        local_only_transport=True,
    )

    assert reply == "safe_reply"
    assert len(seen) == 3
    assert all(url.startswith("http://127.0.0.1:11434/api/") for url in seen)
    assert all("remote.invalid" not in url for url in seen)


def test_ordinary_ollama_request_retains_existing_requests_post(monkeypatch):
    """Only restricted calls receive the no-proxy/no-redirect transport."""
    import requests

    from project_guardian.ollama_health import ollama_request

    captured = {}

    def post(url, **kwargs):
        captured.update(url=url, kwargs=kwargs)
        return object()

    monkeypatch.setattr(requests, "post", post)
    result = ollama_request(
        "POST",
        "https://ordinary.example.invalid/api/chat",
        json={"ordinary": True},
        timeout=4,
    )

    assert result is not None
    assert captured == {
        "url": "https://ordinary.example.invalid/api/chat",
        "kwargs": {"json": {"ordinary": True}, "timeout": 4},
    }
