"""Contained voice is disabled without a speech SDK or audio engine."""
import builtins
import importlib.util
import sys
from pathlib import Path

import pytest

from test_control_panel_restricted_runtime import _memory


@pytest.fixture
def voice_module(monkeypatch):
    original = builtins.__import__
    attempted = []

    def import_without_voice(name, *args, **kwargs):
        if name == "pyttsx3" or name.startswith("pyttsx3."):
            attempted.append(name)
            raise ModuleNotFoundError("synthetic speech SDK absent", name="pyttsx3")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_voice)
    source = Path(__file__).resolve().parents[1] / "project_guardian" / "external.py"
    spec = importlib.util.spec_from_file_location("project_guardian._voice_boundary_probe", source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert attempted == []
    return module, attempted


def test_external_import_and_disabled_voice_never_load_sdk(
    voice_module, monkeypatch, tmp_path, capsys
):
    module, attempted = voice_module
    memory = _memory(tmp_path / "memory.json")
    voice = module.VoiceThread(memory, enabled=False)
    assert voice.engine is None
    assert voice.get_voice_stats()["engine_available"] is False

    def unexpected(*args, **kwargs):
        pytest.fail("unavailable voice must not create an audio thread")

    monkeypatch.setattr(module.threading, "Thread", unexpected)
    voice.set_mode("sharp_analyst")
    voice.speak("synthetic message")
    assert "engine not available" in capsys.readouterr().out
    assert voice.get_voice_stats()["speech_count"] == 0
    assert voice.get_voice_stats()["current_mode"] == "sharp_analyst"
    assert voice.get_voice_stats()["recent_speech"] == []
    assert attempted == []


def test_normal_voice_missing_sdk_reports_unavailable(voice_module, tmp_path, capsys):
    module, attempted = voice_module
    memory = _memory(tmp_path / "memory.json")
    voice = module.VoiceThread(memory, "poetic_oracle", 2)
    assert attempted == ["pyttsx3"]
    assert voice.engine is None
    assert any("Failed to initialize" in row["thought"]
               for row in memory.get_memories_by_category("error"))
    voice.speak("synthetic message")
    assert "engine not available" in capsys.readouterr().out
    assert voice.get_voice_stats() == {
        "speech_count": 0,
        "current_mode": "poetic_oracle",
        "voice_index": 2,
        "engine_available": False,
        "recent_speech": [],
    }
    assert attempted == ["pyttsx3"]


def test_real_contained_core_disables_voice_even_if_sdk_were_available(tmp_path):
    """Fresh real package/core startup, without a fake SDK or audio driver."""
    import os
    import subprocess

    root = Path(__file__).resolve().parents[1]
    state = tmp_path / "state"
    state.mkdir()
    probe = r"""
import builtins
from pathlib import Path
import sys
import threading

attempts = []
original = builtins.__import__
def guard_import(name, *args, **kwargs):
    if name == "pyttsx3" or name.startswith("pyttsx3."):
        attempts.append(name)
        raise AssertionError("contained startup attempted voice import")
    return original(name, *args, **kwargs)
builtins.__import__ = guard_import

def audit(event, args):
    if event in ("socket.connect", "socket.bind", "socket.getaddrinfo",
                 "socket.gethostbyname", "subprocess.Popen", "os.system", "os.posix_spawn"):
        raise PermissionError("contained test denies " + event)
sys.addaudithook(audit)
from project_guardian.contained_startup import start_contained_guardian
from project_guardian.guardian_singleton import reset_singleton
before = {t.ident for t in threading.enumerate()}
guardian, config = start_contained_guardian(Path(sys.argv[1]), ui_enabled=True)
try:
    assert guardian.config["contained_startup"]
    assert not config["autonomy_config"]["enabled"]
    assert not config["start_background_workers"]
    assert guardian.ui_panel is not None
    assert guardian.voice.engine is None
    assert guardian.voice.get_voice_stats()["engine_available"] is False
    guardian.speak_message("synthetic message")
    assert guardian.voice.get_voice_stats()["speech_count"] == 0
    assert not attempts, attempts
finally:
    guardian.shutdown()
    reset_singleton()
assert not attempts, attempts
assert {t.ident for t in threading.enumerate()} == before
"""
    env = {key: value for key, value in os.environ.items()
           if key in {"PATH", "SystemRoot", "SYSTEMROOT", "WINDIR",
                      "COMSPEC", "PATHEXT", "LD_LIBRARY_PATH", "PYTHONPATH"}}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), TMPDIR=str(tmp_path),
               TMP=str(tmp_path), TEMP=str(tmp_path), PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join([str(root), env.get("PYTHONPATH", "")]))
    result = subprocess.run([sys.executable, "-c", probe, str(state)],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
