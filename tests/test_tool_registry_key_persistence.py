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


def _nested_registration_inputs():
    """Named secrets and safe near-neighbors in all three free-form fields."""
    headers = {"Authorization": SENTINEL, "X-Api-Key": SENTINEL,
               "Proxy-Authorization": SENTINEL, "Accept": "application/json"}
    auth_fields = {
        "aPi_KeY": SENTINEL, "Access-Token": SENTINEL, "refreshToken": SENTINEL,
        "PASSWORD": SENTINEL, "client.secret": SENTINEL, "Private_Key": SENTINEL,
        "Bearer": SENTINEL, "credentials": {"value": SENTINEL},
        "token": SENTINEL, "secret": SENTINEL, "credential": SENTINEL,
        "Bearer-Token": SENTINEL, "auth_token": SENTINEL,
        "API-Token": SENTINEL, "OAuthAccessToken": SENTINEL,
        "secret_access_key": SENTINEL, "access_key_secret": SENTINEL,
        "api_key_env": ENV_NAME, "token-env": ENV_NAME,
        "password_env": ENV_NAME, "clientSecretEnv": ENV_NAME,
        "private_key_env": ENV_NAME, "secret_env": ENV_NAME,
        "token_budget": 400, "token_count": 22, "tokenizer": "synthetic",
        "max_tokens": 100, "token_limit": 96, "tokens": 12,
        "auth_type": "none", "credential_env": ENV_NAME,
        "credential_count": 3, "authorization_required": False,
        "password_policy": "local", "bearer_format": "opaque", "nonsecret": 7,
        "secret_rotation_interval": 90, "api_key_required": True,
        "endpoint": "https://example.invalid/route?region=west&mode=fast#docs",
    }
    expected_auth = {k: v for k, v in auth_fields.items()
                     if v != SENTINEL and k != "credentials"}
    metadata = {"headers": headers, "workers": (
        auth_fields, {"latency_ms": 42, "ordinary": ["safe", {"enabled": False}]}
    ), "route": "local://llm", "mode": "dry-run"}
    expected_metadata = {"headers": {"Accept": "application/json"}, "workers": [
        expected_auth, {"latency_ms": 42, "ordinary": ["safe", {"enabled": False}]}
    ], "route": "local://llm", "mode": "dry-run"}
    rate_limit = {"max_requests": 4, "token_limit": 120, "access_token": SENTINEL,
                  "buckets": [{"refresh_token": SENTINEL, "tokens_used": 3}]}
    expected_rate = {"max_requests": 4, "token_limit": 120,
                     "buckets": [{"tokens_used": 3}]}
    capabilities = ["synthetic", {"feature": "analysis", "private-key": SENTINEL,
                                  "options": ({"password": SENTINEL, "max_tokens": 25},)}]
    expected_caps = ["synthetic", {"feature": "analysis",
                                   "options": [{"max_tokens": 25}]}]
    return (metadata, rate_limit, capabilities), (expected_metadata, expected_rate, expected_caps)


def test_nested_named_fields_register_projection_save_export_and_reopen(tmp_path, monkeypatch):
    import copy
    path = tmp_path / "registry.json"
    (metadata, rate, caps), expected = _nested_registration_inputs()
    original = copy.deepcopy((metadata, rate, caps))
    monkeypatch.setenv(ENV_NAME, ENV_VALUE)
    registry = ToolRegistry(str(path))
    endpoint = "https://example.invalid/v1?model=local&mode=fast#doc"
    registry.register_tool("nested", "synthetic", "example", endpoint,
                           api_key=SENTINEL, api_key_env=ENV_NAME,
                           metadata=metadata, rate_limit=rate, capabilities=caps)
    meta = registry.get_tool_metadata("nested")
    adapter = registry.get_tool("nested")
    assert adapter.metadata is meta and adapter.api_key == SENTINEL
    assert meta.metadata is metadata and meta.rate_limit is rate and meta.capabilities is caps

    def verify(row):
        assert "api_key" not in row
        assert SENTINEL not in json.dumps(row) and ENV_VALUE not in json.dumps(row)
        assert (row["metadata"], row["rate_limit"], row["capabilities"]) == expected
        assert row["api_key_env"] == ENV_NAME and row["api_endpoint"] == endpoint

    first = meta.to_dict()
    verify(first)
    for target in (path, registry.export_config(), registry.export_config(str(tmp_path / "explicit.json"))):
        verify(_read_projection(target)[0])
    # The public projection must be detached, including mutable retained descendants.
    first["metadata"]["workers"][1]["ordinary"].append("projection-only")
    first["rate_limit"]["buckets"][0]["tokens_used"] = 999
    first["capabilities"][1]["options"][0]["max_tokens"] = 999
    assert (metadata, rate, caps) == original
    verify(meta.to_dict())

    # Actual usage save keeps runtime credentials and noncredential usage statistics.
    monkeypatch.setattr(adapter, "call", lambda method, **kw: {"success": True, "data": "synthetic"})
    assert registry.call_tool("nested", "synthetic")["success"]
    row = _read_projection(path)[0]
    verify(row)
    assert row["usage_count"] == row["success_count"] == 1 and row["last_used"]
    assert adapter.api_key == SENTINEL and (metadata, rate, caps) == original
    reopened = ToolRegistry(str(path))
    check = reopened.get_tool_metadata("nested")
    assert check.api_key is None and reopened.get_tool("nested").api_key == ENV_VALUE
    verify(check.to_dict())
    assert check.to_dict() == row


def test_legacy_nested_credentials_load_is_read_only_then_save_scrubs(tmp_path, monkeypatch):
    path = tmp_path / "legacy.json"
    raw = {"tools": [{"name": "old", "description": "synthetic historical",
                      "provider": "example", "api_endpoint": "local://llm?mode=fast",
                      "api_key": SENTINEL, "api_key_env": ENV_NAME,
                      "metadata": {"headers": {"Authorization": SENTINEL, "Accept": "text/plain"},
                                   "workers": [{"client_secret": SENTINEL, "ordinary": 4}],
                                   "token_env": ENV_NAME, "token_budget": 300},
                      "capabilities": [{"auth-token": SENTINEL, "capability": "synthetic"}],
                      "rate_limit": {"access_token": SENTINEL, "max_tokens": 90}}]}
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setenv(ENV_NAME, ENV_VALUE)
    registry = ToolRegistry(str(path))
    meta = registry.get_tool_metadata("old")
    assert meta.metadata == raw["tools"][0]["metadata"]
    assert registry.get_tool("old").api_key == SENTINEL and path.read_bytes() == before
    projected = meta.to_dict()
    assert SENTINEL not in json.dumps(projected)
    assert projected["metadata"] == {"headers": {"Accept": "text/plain"},
                                     "workers": [{"ordinary": 4}],
                                     "token_env": ENV_NAME, "token_budget": 300}
    assert projected["rate_limit"] == {"max_tokens": 90}
    assert projected["capabilities"] == [{"capability": "synthetic"}]
    assert projected["api_endpoint"] == "local://llm?mode=fast"
    for target in (registry.export_config(), registry.export_config(str(tmp_path / "explicit.json"))):
        assert _read_projection(target) == [projected]
        assert path.read_bytes() == before
    registry.save()
    assert _read_projection(path) == [projected]
    assert meta.metadata == raw["tools"][0]["metadata"]
    reopened = ToolRegistry(str(path))
    assert reopened.get_tool("old").api_key == ENV_VALUE
    assert reopened.get_tool_metadata("old").to_dict() == projected


def test_nested_shared_containers_and_json_scalar_keys_are_supported(tmp_path):
    from collections import OrderedDict
    shared = OrderedDict([("token_count", 6), ("api-key", SENTINEL), ("enabled", True)])
    metadata = {"left": shared, "right": (shared,), "numeric_keys": {1: "safe", None: False}}
    registry = ToolRegistry(str(tmp_path / "registry.json"))
    registry.register_tool("shared", "synthetic", "local", "local://llm", metadata=metadata)
    projection = registry.get_tool_metadata("shared").to_dict()["metadata"]
    assert projection["left"] == projection["right"][0] == {"token_count": 6, "enabled": True}
    assert projection["left"] is not projection["right"][0]
    assert projection["numeric_keys"] == {1: "safe", None: False}
    projection["left"]["enabled"] = False
    assert shared["enabled"] is True and shared["api-key"] == SENTINEL
    row, = _read_projection(tmp_path / "registry.json")
    assert row["metadata"]["numeric_keys"] == {"1": "safe", "null": False}


class _UnsupportedNested:
    """Private synthetic object whose formatting must never be called."""
    def __init__(self):
        self.formatted = []

    def __str__(self):
        self.formatted.append("str")
        return SENTINEL

    def __repr__(self):
        self.formatted.append("repr")
        return SENTINEL


def _bad_nested_value(mode):
    fault = _UnsupportedNested()
    if mode == "depth":
        value = {"safe": True}
        for _ in range(28):
            value = {"next": [value]}
    elif mode == "mapping_cycle":
        value = {}
        value["loop"] = value
    elif mode == "sequence_cycle":
        seq = []
        value = {"loop": (seq,)}
        seq.append(value)
    elif mode == "unsupported_value":
        value = {"payload": [fault]}
    elif mode == "unsupported_key":
        value = {"payload": {fault: 7}}
    else:
        raise AssertionError("unknown test mode")
    return value, fault


@pytest.mark.parametrize("mode", ["depth", "mapping_cycle", "sequence_cycle",
                                  "unsupported_value", "unsupported_key"])
@pytest.mark.parametrize("field", ["metadata", "rate_limit", "capabilities"])
def test_nested_invalid_projection_refuses_before_truncation(tmp_path, caplog, field, mode):
    path, target = tmp_path / "registry.json", tmp_path / "explicit.json"
    registry = ToolRegistry(str(path))
    _register(registry, key=None)
    registry.export_config(str(target))
    default = Path(registry.export_config())
    originals = {p: p.read_bytes() for p in (path, target, default)}
    meta = registry.get_tool_metadata("example")
    value, fault = _bad_nested_value(mode)
    setattr(meta, field, [value] if field == "capabilities" else value)

    # Projection and both output paths refuse; existing files remain byte-identical.
    for op in (meta.to_dict, registry.save, registry.export_config,
               lambda: registry.export_config(str(target))):
        with pytest.raises(ValueError, match="registry metadata") as caught:
            op()
        assert SENTINEL not in str(caught.value)
        assert all(p.read_bytes() == before for p, before in originals.items())
    assert not fault.formatted and SENTINEL not in caplog.text


def test_failed_register_does_not_truncate_existing_registry(tmp_path):
    path = tmp_path / "registry.json"
    registry = ToolRegistry(str(path))
    _register(registry, key=None)
    before = path.read_bytes()
    value, fault = _bad_nested_value("unsupported_value")
    with pytest.raises(ValueError, match="registry metadata") as caught:
        registry.register_tool("invalid", "synthetic", "local", "local://llm", metadata=value)
    assert SENTINEL not in str(caught.value) and not fault.formatted
    assert path.read_bytes() == before
    assert ToolRegistry(str(path)).list_tools() == ["example"]


def test_registry_preencodes_document_before_overwriting(tmp_path):
    # A supported JSON scalar may still be unencodable under Python's integer
    # conversion limit; a failed encoder must not truncate an existing document.
    import sys
    if not hasattr(sys, "get_int_max_str_digits") or not sys.get_int_max_str_digits():
        pytest.skip("integer conversion limit not enabled")
    path, target = tmp_path / "registry.json", tmp_path / "explicit.json"
    registry = ToolRegistry(str(path))
    _register(registry, key=None)
    registry.export_config(str(target))
    previous = (path.read_bytes(), target.read_bytes())
    meta = registry.get_tool_metadata("example")
    meta.metadata = {"ordinary_count": 10 ** (sys.get_int_max_str_digits() + 2)}
    for op in (registry.save, lambda: registry.export_config(str(target))):
        with pytest.raises(ValueError, match="registry metadata") as caught:
            op()
        assert SENTINEL not in str(caught.value)
        assert (path.read_bytes(), target.read_bytes()) == previous


def test_projection_depth_boundary_and_omitted_subtree(tmp_path):
    # The root depth is zero. A whole named-credential subtree is omitted,
    # even if it contains private unsupported objects or cycles of its own.
    private = _UnsupportedNested()
    dropped = {"private_object": private}
    dropped["loop"] = dropped
    value = "retained"
    for _ in range(24):
        value = {"next": value}
    registry = ToolRegistry(str(tmp_path / "registry.json"))
    registry.register_tool("boundary", "synthetic", "local", "local://llm",
                           metadata=value)
    meta = registry.get_tool_metadata("boundary")
    assert meta.to_dict()["metadata"] == value
    meta.metadata = {"authorization": dropped, "safe": "retained"}
    registry.save()
    assert _read_projection(tmp_path / "registry.json")[0]["metadata"] == {"safe": "retained"}
    assert dropped["loop"] is dropped and not private.formatted
    meta.metadata = {"next": value}
    before = registry.storage_path.read_bytes()
    with pytest.raises(ValueError, match="registry metadata nesting"):
        registry.save()
    assert registry.storage_path.read_bytes() == before


def test_url_credentials_registration_usage_export_and_reopen(tmp_path, monkeypatch):
    from copy import deepcopy
    from types import SimpleNamespace
    from project_guardian.capability_execution import execute_capability_kind
    from project_guardian.capability_registry import CapabilityRegistry

    path = tmp_path / "registry.json"
    endpoint = (
        f"HTTPS://user:{SENTINEL}@[2001:db8::1]:8443/a%2Fb?"
        f"keep=%2f+%20&%41PI_%4bEY={SENTINEL}&keep=%2F&flag&&blank=&=empty"
        f"&x-amz-signature={SENTINEL}&key=public&code=public&sig=public"
        f"#access_token={SENTINEL}&state=A%20B&state=&anchor"
    )
    clean_endpoint = (
        "HTTPS://[2001:db8::1]:8443/a%2Fb?keep=%2f+%20&keep=%2F&flag&&blank=&=empty"
        "&key=public&code=public&sig=public#state=A%20B&state=&anchor"
    )
    nested_url = f"https://{SENTINEL}@example.invalid:443/v1?ToKeN={SENTINEL}&mode=fast#docs"
    clean_nested = "https://example.invalid:443/v1?mode=fast#docs"
    signed = (f"https://example.invalid?X-Amz-Credential={SENTINEL}&X-Amz-Security-Token={SENTINEL}"
              f"&X-Amz-Signature={SENTINEL}&X-Amz-Expires=30&X-Amz-SignedHeaders=host")
    safe_signed = "https://example.invalid?X-Amz-Expires=30&X-Amz-SignedHeaders=host"
    metadata = {"links": (nested_url, {"url": signed}), "ordinary": "see https://example.invalid#docs",
                "token_count": 2, "api_key_env": ENV_NAME, "headers": {"Authorization": SENTINEL}}
    rate = {"docs": nested_url, "max_tokens": 5}
    caps = ["analysis", {"routes": [nested_url, {"endpoint": signed}]}]
    original = deepcopy((metadata, rate, caps))
    monkeypatch.setenv(ENV_NAME, ENV_VALUE)
    registry = ToolRegistry(str(path))
    registry.register_tool("url_example", "synthetic", "example", endpoint,
                           api_key=SENTINEL, api_key_env=ENV_NAME,
                           metadata=metadata, rate_limit=rate, capabilities=caps)
    _register(registry, key=None)  # an unrelated safe peer
    meta = registry.get_tool_metadata("url_example")
    adapter = registry.get_tool("url_example")
    assert adapter.metadata is meta and adapter.api_key == SENTINEL
    assert meta.api_endpoint == endpoint and (metadata, rate, caps) == original

    def verify(row):
        assert SENTINEL not in json.dumps(row) and ENV_VALUE not in json.dumps(row)
        assert row["api_endpoint"] == clean_endpoint and row["api_key_env"] == ENV_NAME
        assert row["metadata"] == {"links": [clean_nested, {"url": safe_signed}],
                                   "ordinary": "see https://example.invalid#docs",
                                   "token_count": 2, "api_key_env": ENV_NAME, "headers": {}}
        assert row["rate_limit"] == {"docs": clean_nested, "max_tokens": 5}
        assert row["capabilities"] == ["analysis", {"routes": [clean_nested, {"endpoint": safe_signed}]}]
        assert "api_key" not in row

    verify(meta.to_dict())
    for dest in (path, registry.export_config(), registry.export_config(str(tmp_path / "explicit.json"))):
        rows = _read_projection(dest)
        verify(rows[0])
        assert rows[1] == registry.get_tool_metadata("example").to_dict()

    # Exercise the actual registry/capability caller with a purely local fake
    # adapter callback. Neither a provider nor the URL is ever contacted.
    guardian = SimpleNamespace(_modules={"tool_registry": registry})
    caps_registry = CapabilityRegistry(tmp_path / "cap_registry")
    assert any(row["name"] == "url_example" for row in caps_registry._build_capability_entries(guardian, {}))
    def local_call(method, **payload):
        assert adapter.metadata.api_endpoint == endpoint
        assert adapter.api_key == SENTINEL and method == "execute"
        return {"success": True, "data": payload["value"]}
    monkeypatch.setattr(adapter, "call", local_call)
    result = execute_capability_kind(guardian, "tool", "url_example", {"value": 42})
    assert result == {"success": True, "result": {"success": True, "data": 42}}
    row = _read_projection(path)[0]
    verify(row)
    assert row["usage_count"] == row["success_count"] == 1
    assert meta.api_endpoint == endpoint and (metadata, rate, caps) == original
    reopened = ToolRegistry(str(path))
    assert reopened.get_tool("url_example").api_key == ENV_VALUE
    assert reopened.get_tool_metadata("url_example").to_dict() == row
    # Persisted auth-bearing URLs require host reconfiguration; this is
    # synthetic local caller/reopen evidence, not provider connectivity.


@pytest.mark.parametrize(("original", "expected"), [
    (f"https://user:{SENTINEL}@example.invalid", "https://example.invalid"),
    (f"http://{SENTINEL}@127.0.0.1:8080?token={SENTINEL}", "http://127.0.0.1:8080"),
    (f"https://example.invalid/p?api-key={SENTINEL}&", "https://example.invalid/p?"),
    (f"https://example.invalid/p?&api_key={SENTINEL}&&flag&", "https://example.invalid/p?&&flag&"),
    (f"https://example.invalid/p?%74oken={SENTINEL}&ToKeN={SENTINEL}&tOkEn&safe=", "https://example.invalid/p?safe="),
    (f"https://example.invalid/p?api+key={SENTINEL}&safe=one%26two%3Bthree%3Dfour", "https://example.invalid/p?safe=one%26two%3Bthree%3Dfour"),
    (f"https://example.invalid/p#refresh_token={SENTINEL}", "https://example.invalid/p"),
    (f"https://example.invalid/p#?access_token={SENTINEL}&state=x&state=", "https://example.invalid/p#?state=x&state="),
    (f"https://example.invalid/p#anchor&private%5Fkey={SENTINEL}&blank=&", "https://example.invalid/p#anchor&blank=&"),
    (f"https://example.invalid/p?X-Goog-Signature={SENTINEL}&X-Goog-Credential={SENTINEL}&X-Goog-Expires=30#oauth_signature={SENTINEL}&state=2",
     "https://example.invalid/p?X-Goog-Expires=30#state=2"),
    ("HTTPS://EXAMPLE.invalid:443/a%2Fb?name=a+b&name=a%20b&&blank=&flag&=empty#Docs", "HTTPS://EXAMPLE.invalid:443/a%2Fb?name=a+b&name=a%20b&&blank=&flag&=empty#Docs"),
    ("http://[2001:db8::1]:8080/path?#", "http://[2001:db8::1]:8080/path?#"),
    ("https://example.invalid?x=%3B&key=k&code=c&sig=s&signature=s&token_count=2", "https://example.invalid?x=%3B&key=k&code=c&sig=s&signature=s&token_count=2"),
    ("https://example.invalid/path#chapter-2", "https://example.invalid/path#chapter-2"),
    ("https://example.invalid/path#ordinary&anchor", "https://example.invalid/path#ordinary&anchor"),
    ("https://example.invalid/path#state=a%2Bb&flag&empty=", "https://example.invalid/path#state=a%2Bb&flag&empty="),
    ("local://llm?mode=fast#anchor", "local://llm?mode=fast#anchor"),
    ("HTTP: ordinary explanation", "HTTP: ordinary explanation"),
    ("https://example.invalid:/path?mode=fast", "https://example.invalid:/path?mode=fast"),
    ("ordinary description with https://example.invalid/?token=public embedded", "ordinary description with https://example.invalid/?token=public embedded"),
    ("https://%65xample.invalid/path?literal=%2f%2F&unicode=%E2%98%83", "https://%65xample.invalid/path?literal=%2f%2F&unicode=%E2%98%83"),
    ("http://[fe80::1%25eth0]:80/p?mode=fast", "http://[fe80::1%25eth0]:80/p?mode=fast"),
])
def test_url_projection_preserves_exact_retained_spelling(original, expected):
    meta = ToolMetadata("url", "synthetic", "local", original,
                        metadata={"url": original}, rate_limit={"url": original},
                        capabilities=[original])
    row = meta.to_dict()
    assert row["api_endpoint"] == row["metadata"]["url"] == row["rate_limit"]["url"] == row["capabilities"][0] == expected
    assert meta.api_endpoint == original and meta.metadata["url"] == original
    assert ToolMetadata.from_dict(row).to_dict() == row  # projection idempotent


def test_url_scope_does_not_rewrite_opaque_or_prose_or_unknown_names():
    # These synthetic markers intentionally remain outside the recognized
    # policy; this is a limitation control, not a claim of comprehensive safety.
    values = [
        f"local://llm?token={SENTINEL}",
        f"prose containing https://example.invalid/?token={SENTINEL}",
        f"https://example.invalid/path/{SENTINEL}#opaque-{SENTINEL}",
        f"https://example.invalid/#/client?token={SENTINEL}",
        f"https://example.invalid/#section?token={SENTINEL}",
        f"https://example.invalid/?key={SENTINEL}&code={SENTINEL}&sig={SENTINEL}&custom={SENTINEL}",
    ]
    meta = ToolMetadata("url", "synthetic", "local", values[0], metadata={"values": values})
    assert meta.to_dict()["metadata"]["values"] == values


@pytest.mark.parametrize("malformed", [
    f"https://user:{SENTINEL}@/path",
    f"https://user:{SENTINEL}@@example.invalid/path",
    f"https://user:{SENTINEL}@bad|host.invalid/path",
    f"https://user:{SENTINEL}@bad%7Chost.invalid/path",
    f"https://user|name:{SENTINEL}@example.invalid/path",
    f"https: //user:{SENTINEL}@example.invalid/path",
    f"https://user:{SENTINEL}@example.invalid:bad/path",
    f"https://user:{SENTINEL}@example.invalid:99999/path",
    f"https://user:{SENTINEL}@[2001:db8::1/path",
    f"https://user:{SENTINEL}@[2001:db8::1]junk/path",
    f"https://user:{SENTINEL}@example.invalid\\other/path",
    f"https://user:{SENTINEL}@example.invalid/p?good=1;api_key={SENTINEL}",
    f"https://example.invalid/p#good=1;token={SENTINEL}",
    f"https://example.invalid/p?api%ZZkey={SENTINEL}",
    f"https://example.invalid/p?%FF={SENTINEL}",
    f"https://example.invalid/p?safe%26api_key={SENTINEL}",
    f"https://example.invalid/p?%2561pi_key={SENTINEL}",
    f"https://example.invalid/p?%00token={SENTINEL}",
    f"https://example.invalid%40{SENTINEL}/p",
    f" https://user:{SENTINEL}@example.invalid",
    f"https://user:{SENTINEL}@example.invalid/p\n?x=1",
    f"https:/user:{SENTINEL}@example.invalid",
])
def test_malformed_url_refuses_before_existing_outputs(tmp_path, caplog, malformed):
    path, explicit = tmp_path / "registry.json", tmp_path / "explicit.json"
    registry = ToolRegistry(str(path))
    _register(registry, key=None)
    default = Path(registry.export_config())
    registry.export_config(str(explicit))
    originals = {p: p.read_bytes() for p in (path, explicit, default)}
    meta = registry.get_tool_metadata("example")
    for field in ("api_endpoint", "metadata", "rate_limit", "capabilities"):
        old = getattr(meta, field)
        setattr(meta, field, malformed if field == "api_endpoint" else
                [malformed] if field == "capabilities" else {"url": malformed})
        for op in (meta.to_dict, registry.save, registry.export_config,
                   lambda: registry.export_config(str(explicit))):
            with pytest.raises(ValueError, match="registry URL") as caught:
                op()
            assert SENTINEL not in str(caught.value)
            assert all(p.read_bytes() == before for p, before in originals.items())
        setattr(meta, field, old)
    assert SENTINEL not in caplog.text


def test_legacy_url_load_export_and_explicit_save(tmp_path, monkeypatch):
    path = tmp_path / "legacy.json"
    endpoint = f"https://user:{SENTINEL}@example.invalid:8443/api?token={SENTINEL}&region=west#docs"
    clean = "https://example.invalid:8443/api?region=west#docs"
    raw = {"tools": [{"name": "old", "description": "synthetic historical", "provider": "local",
                      "api_endpoint": endpoint, "api_key_env": ENV_NAME,
                      "metadata": {"endpoint": endpoint}, "rate_limit": {"docs": endpoint},
                      "capabilities": [{"url": endpoint}]}]}
    path.write_text(json.dumps(raw), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setenv(ENV_NAME, ENV_VALUE)
    registry = ToolRegistry(str(path))
    meta = registry.get_tool_metadata("old")
    assert meta.api_endpoint == endpoint and path.read_bytes() == before
    projected = meta.to_dict()
    assert projected["api_endpoint"] == clean
    assert projected["metadata"] == {"endpoint": clean}
    assert projected["rate_limit"] == {"docs": clean}
    assert projected["capabilities"] == [{"url": clean}]
    for target in (registry.export_config(), registry.export_config(str(tmp_path / "explicit.json"))):
        assert _read_projection(target) == [projected] and path.read_bytes() == before
    registry.save()
    assert _read_projection(path) == [projected]
    assert meta.api_endpoint == endpoint
    reopened = ToolRegistry(str(path))
    assert reopened.get_tool_metadata("old").to_dict() == projected
    assert reopened.get_tool("old").api_key == ENV_VALUE
