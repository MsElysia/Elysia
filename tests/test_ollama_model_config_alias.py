"""Offline regression coverage for canonical Ollama config alias resolution."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


MODULE_PATH = Path(__file__).parents[1] / "project_guardian" / "ollama_model_config.py"


def _load_module(tmp_path, monkeypatch, config=None, *, malformed=False):
    monkeypatch.delenv("ELYSIA_OLLAMA_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    spec = importlib.util.spec_from_file_location("isolated_ollama_model_config", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    config_path = tmp_path / "mistral_decider.json"
    module._MISTRAL_DECIDER_PATH = config_path
    module.reset_log_flag_for_tests()
    if malformed:
        config_path.write_text("{not-json", encoding="utf-8")
    elif config is not None:
        config_path.write_text(json.dumps(config), encoding="utf-8")
    return module


@pytest.mark.parametrize("primary", ["", "   ", 42, None, [], [1], {}, {"bad": True}])
def test_first_usable_configured_model_uses_legacy_alias(
    tmp_path, monkeypatch, primary
):
    module = _load_module(
        tmp_path,
        monkeypatch,
        {"mistral_decider_model": primary, "ollama_model": " qwen3:4b "},
    )

    assert module.get_canonical_ollama_model(log_once=False) == "qwen3:4b"


def test_valid_primary_precedes_alias_and_is_stripped(tmp_path, monkeypatch):
    module = _load_module(
        tmp_path,
        monkeypatch,
        {
            "mistral_decider_model": " llama3.2:3b ",
            "ollama_model": "qwen3:4b",
        },
    )

    assert module.get_canonical_ollama_model(log_once=False) == "llama3.2:3b"


@pytest.mark.parametrize(
    ("config", "malformed"),
    [
        ({"mistral_decider_model": " ", "ollama_model": 7}, False),
        (None, False),
        (None, True),
    ],
)
def test_unusable_or_missing_config_uses_exact_default(
    tmp_path, monkeypatch, config, malformed
):
    module = _load_module(
        tmp_path, monkeypatch, config, malformed=malformed
    )

    assert module.get_canonical_ollama_model(log_once=False) == "mistral:7b"


def test_environment_precedence_and_blank_environment(tmp_path, monkeypatch):
    module = _load_module(
        tmp_path,
        monkeypatch,
        {
            "mistral_decider_model": "llama3.2:3b",
            "ollama_model": "qwen3:4b",
        },
    )
    monkeypatch.setenv("ELYSIA_OLLAMA_MODEL", "  ")
    monkeypatch.setenv("OLLAMA_MODEL", " env-fallback:1 ")
    assert module.get_canonical_ollama_model(log_once=False) == "env-fallback:1"

    monkeypatch.setenv("ELYSIA_OLLAMA_MODEL", " env-primary:2 ")
    assert module.get_canonical_ollama_model(log_once=False) == "env-primary:2"


def test_session_override_applies_without_env_but_env_wins(tmp_path, monkeypatch):
    module = _load_module(
        tmp_path,
        monkeypatch,
        {"mistral_decider_model": "", "ollama_model": "qwen3:4b"},
    )
    module.set_effective_ollama_model_from_planner(" session:9 ")
    assert module.get_canonical_ollama_model(log_once=False) == "session:9"

    monkeypatch.setenv("ELYSIA_OLLAMA_MODEL", "env:10")
    assert module.get_canonical_ollama_model(log_once=False) == "env:10"


def test_provider_ref_preserves_resolved_model_identity(tmp_path, monkeypatch):
    module = _load_module(
        tmp_path,
        monkeypatch,
        {"mistral_decider_model": None, "ollama_model": "qwen3:4b"},
    )

    assert module.ollama_provider_ref() == "ollama:qwen3:4b"
