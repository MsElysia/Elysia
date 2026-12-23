"""Regression: legacy AI-tool registry must not persist direct API keys.

No provider requests, external network calls, or operational data are used.
"""
import json
from pathlib import Path
import socket

import pytest

from project_guardian.ai_tool_registry_engine import ToolMetadata, ToolRegistry

SENTINEL = "not-a-real-secret-regression-sentinel"
ENV_NAME = "ELYSIA_TEST_FAKE_KEY"
ENV_VALUE = "synthetic-environment-value-not-a-credential"


@pytest.fixture(autouse=True)
def no_provider_network(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("registry regression must not contact any network")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.delenv(ENV_NAME, raising=False)


def _read_projection(path):
    raw = Path(path).read_text(encoding="utf-8")
    assert SENTINEL not in raw and ENV_VALUE not in raw
    tools = json.loads(raw)["tools"]
    assert all("api_key" not in tool for tool in tools)
    return tools


def _register(registry, *, key=SENTINEL, env=None):
    registry.register_tool(
        name="example",
        description="synthetic provider",
        provider="example",
        api_endpoint="https://example.invalid/api",
        api_key=key,
        api_key_env=env,
        capabilities=["synthetic"],
        cost_per_request=0.01,
    )


def test_public_metadata_omits_direct_key():
    meta = ToolMetadata(
        name="example",
        description="synthetic",
        provider="example",
        api_endpoint="https://example.invalid/api",
        api_key=SENTINEL,
        api_key_env="ELYSIA_TEST_FAKE_KEY",
    )
    exported = meta.to_dict()
    assert "api_key" not in exported
    assert SENTINEL not in json.dumps(exported)
    assert exported["api_key_env"] == "ELYSIA_TEST_FAKE_KEY"
    assert meta.api_key == SENTINEL  # runtime credential remains available


def test_registry_save_and_export_do_not_write_direct_keys(tmp_path):
    registry = ToolRegistry(str(tmp_path / "registry.json"))
    _register(registry)
    assert registry.get_tool("example").api_key == SENTINEL
    _read_projection(tmp_path / "registry.json")
    destination = registry.export_config(str(tmp_path / "export.json"))
    _read_projection(destination)
    loaded = ToolRegistry(str(tmp_path / "registry.json"))
    assert loaded.get_tool_metadata("example").api_key is None
    assert loaded.get_tool("example").api_key is None
    assert loaded.get_tool_metadata("example").cost_per_request == 0.01


def test_env_key_survives_reload_without_key_leak(monkeypatch, tmp_path):
    monkeypatch.setenv("ELYSIA_TEST_FAKE_KEY", SENTINEL)
    registry = ToolRegistry(str(tmp_path / "registry.json"))
    _register(registry, key=None, env="ELYSIA_TEST_FAKE_KEY")
    _read_projection(tmp_path / "registry.json")
    loaded = ToolRegistry(str(tmp_path / "registry.json"))
    assert loaded.get_tool("example").api_key == SENTINEL
    assert loaded.get_tool_metadata("example").api_key is None


def test_legacy_plaintext_load_is_not_reexported(tmp_path):
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"tools": [{
        "name": "legacy",
        "description": "historical synthetic data",
        "provider": "example",
        "api_endpoint": "https://example.invalid/api",
        "api_key": SENTINEL,
    }]}), encoding="utf-8")
    original = path.read_bytes()
    registry = ToolRegistry(str(path))
    assert registry.get_tool_metadata("legacy").api_key == SENTINEL
    assert registry.get_tool("legacy").api_key == SENTINEL
    assert path.read_bytes() == original
    _read_projection(registry.export_config(str(tmp_path / "export.json")))
    assert path.read_bytes() == original  # export alone is not a migration
    registry.save()
    _read_projection(path)
    assert registry.get_tool("legacy").api_key == SENTINEL
    assert ToolRegistry(str(path)).get_tool("legacy").api_key is None


@pytest.mark.parametrize("env_present", [False, True])
def test_direct_key_precedes_environment_only_during_active_process(tmp_path, monkeypatch, env_present):
    path = tmp_path / "registry.json"
    if env_present:
        monkeypatch.setenv(ENV_NAME, ENV_VALUE)
    registry = ToolRegistry(str(path))
    _register(registry, key=SENTINEL, env=ENV_NAME)
    assert registry.get_tool("example").api_key == SENTINEL
    assert registry.get_tool_metadata("example").api_key == SENTINEL
    assert registry.get_tool_metadata("example").api_key_env == ENV_NAME
    # Both the explicit and default output paths use the same projection.
    default = registry.export_config()
    assert Path(default) == tmp_path / "tool_registry_export.json"
    for target in (path, default, registry.export_config(str(tmp_path / "explicit.json"))):
        row, = _read_projection(target)
        assert row["api_key_env"] == ENV_NAME
    loaded = ToolRegistry(str(path))
    assert loaded.get_tool_metadata("example").api_key is None
    assert loaded.get_tool("example").api_key == (ENV_VALUE if env_present else None)
    monkeypatch.setenv(ENV_NAME, ENV_VALUE)
    assert ToolRegistry(str(path)).get_tool("example").api_key == ENV_VALUE
    monkeypatch.delenv(ENV_NAME)
    assert ToolRegistry(str(path)).get_tool("example").api_key is None
    assert registry.get_tool("example").api_key == SENTINEL


def test_env_only_missing_then_available_on_reopen(tmp_path, monkeypatch):
    path = tmp_path / "registry.json"
    registry = ToolRegistry(str(path))
    _register(registry, key=None, env=ENV_NAME)
    assert registry.get_tool("example").api_key is None
    before = path.read_bytes()
    row, = _read_projection(path)
    assert row["api_key_env"] == ENV_NAME
    assert ToolRegistry(str(path)).get_tool("example").api_key is None
    monkeypatch.setenv(ENV_NAME, ENV_VALUE)
    assert ToolRegistry(str(path)).get_tool("example").api_key == ENV_VALUE
    assert path.read_bytes() == before  # re-opening does not rewrite configuration
    _read_projection(path)


def test_preserve_all_noncredential_metadata_and_usage_save(tmp_path, monkeypatch):
    path = tmp_path / "registry.json"
    registry = ToolRegistry(str(path))
    registry.register_tool(
        name="example", description="synthetic provider", provider="example",
        api_endpoint="https://example.invalid/api", api_key=SENTINEL,
        api_key_env=ENV_NAME, capabilities=["synthetic", "analysis"],
        rate_limit={"max_requests": 5, "window_seconds": 10},
        cost_per_request=0.02, metadata={"routing": {"region": "local"}, "flags": [False, 7]},
    )
    meta = registry.get_tool_metadata("example")
    # Exercise the real call_tool usage-save path with a purely local fake adapter.
    adapter = registry.get_tool("example")
    monkeypatch.setattr(adapter, "call", lambda method, **kw: {"success": True, "data": "synthetic"})
    meta.adapter_class = "SyntheticAdapter"
    meta.adapter_path = "synthetic.module"
    assert registry.call_tool("example", "synthetic")["success"]
    assert meta.usage_count == meta.success_count == 1 and meta.failure_count == 0
    assert meta.last_used is not None
    expected = {key: value for key, value in vars(meta).items() if key != "api_key"}
    expected["registered_at"] = meta.registered_at.isoformat()
    expected["last_used"] = meta.last_used.isoformat()
    assert meta.to_dict() == expected
    assert _read_projection(path) == [expected]
    assert _read_projection(registry.export_config()) == [expected]
    loaded = ToolRegistry(str(path))
    assert loaded.get_tool_metadata("example").to_dict() == expected
    assert loaded.get_tool("example").api_key is None
    assert meta.api_key == adapter.api_key == SENTINEL


def test_legacy_direct_and_env_precedence_load_does_not_rewrite(tmp_path, monkeypatch):
    path = tmp_path / "legacy.json"
    raw = {"tools": [{"name": "example", "description": "legacy",
                      "provider": "example", "api_endpoint": "local://example",
                      "api_key": SENTINEL, "api_key_env": ENV_NAME,
                      "metadata": {"version": 2}}]}
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setenv(ENV_NAME, ENV_VALUE)
    registry = ToolRegistry(str(path))
    assert registry.get_tool("example").api_key == SENTINEL
    assert path.read_bytes() == before
    exported, = _read_projection(registry.export_config())
    assert exported["api_key_env"] == ENV_NAME and exported["metadata"] == {"version": 2}
    assert path.read_bytes() == before
    registry.save()
    assert _read_projection(path) == [exported]
    assert registry.get_tool("example").api_key == SENTINEL
    assert ToolRegistry(str(path)).get_tool("example").api_key == ENV_VALUE


def test_registry_builtin_enrollment_preserves_registered_runtime_key(tmp_path):
    path = tmp_path / "registry.json"
    registry = ToolRegistry(str(path))
    _register(registry)
    registry.ensure_minimal_builtin_tools()
    assert registry.get_tool("example").api_key == SENTINEL
    assert "elysia_builtin_llm" in registry.list_tools(provider="builtin")
    rows = _read_projection(path)
    assert len(rows) == len(registry.list_tools())
    loaded = ToolRegistry(str(path))
    assert loaded.list_tools() == registry.list_tools()
    assert loaded.get_tool("example").api_key is None
    assert loaded.get_tool_metadata("elysia_builtin_llm").metadata["builtin_stub"] is True


def test_direct_key_regressions_enrolled_once_in_rc():
    from scripts.run_windows_intel_rc_tests import RC_REQUIRED
    assert RC_REQUIRED.count("tests/test_tool_registry_key_persistence.py") == 1
