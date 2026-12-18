"""Import/preflight only; never start the orchestrator or enable capabilities."""

import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest


def test_package_imports_offline_in_fresh_process(tmp_path):
    root = Path(__file__).resolve().parents[1]
    code = """
import socket
import threading

def forbidden(*args, **kwargs):
    raise AssertionError('startup or network forbidden')

threading.Thread.start = forbidden
socket.socket.connect = forbidden
socket.socket.connect_ex = forbidden
socket.socket.bind = forbidden
from project_guardian.system_orchestrator import SystemOrchestrator
from project_guardian.__main__ import SystemOrchestrator as PackageOrchestrator
from project_guardian.api_server import SystemOrchestrator as ApiOrchestrator
assert PackageOrchestrator is ApiOrchestrator is SystemOrchestrator
system = SystemOrchestrator()
system._validate_optional_imports()
for name in ('chatgpt_export_import', 'mutation_review_manager',
             'mutation_router', 'mutation_publisher', 'ai_mutation_validator'):
    assert getattr(system, name) is None
assert not system._initialized and not system._running
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(root), env.get("PYTHONPATH", "")])
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("feature,module,symbol", [
    ("enable_chatgpt_export_import", "chatgpt_export_import", "import_chatgpt_export"),
    ("enable_mutation_review_manager", "mutation_review_manager", "configure_mutation_review_manager"),
    ("enable_mutation_router", "mutation_router", "configure_mutation_router"),
    ("enable_mutation_publisher", "mutation_publisher", "configure_mutation_publisher"),
])
def test_missing_optional_contract_fails_before_initialization(tmp_path, feature, module, symbol):
    import asyncio
    from project_guardian.system_orchestrator import SystemOrchestrator

    system = SystemOrchestrator({"storage_path": str(tmp_path), feature: True})
    with pytest.raises(ImportError, match=f"{module}\\.{symbol}") as failure:
        system._validate_optional_imports()
    assert isinstance(failure.value.__cause__, (ImportError, AttributeError))
    with patch.object(system, "_initialize_core_components", side_effect=AssertionError("core startup forbidden")) as core:
        assert asyncio.run(system.initialize()) is False
        core.assert_not_called()
    assert not system._initialized and not system._running
    assert not list(tmp_path.iterdir())


def test_export_surface_rejects_missing_contract_before_creating_directory(tmp_path):
    from project_guardian.system_orchestrator import ChatGptExportImportSurface

    output = tmp_path / "not-created"
    with pytest.raises(ImportError, match="chatgpt_export_import"):
        ChatGptExportImportSurface(output)
    assert not output.exists()


def test_validator_alone_does_not_require_missing_review_integration():
    from project_guardian.system_orchestrator import SystemOrchestrator

    system = SystemOrchestrator({"enable_ai_mutation_validator": True})
    system._validate_optional_imports()
    system.mutation_review_manager = object()
    with pytest.raises(ImportError, match="configure_ai_validator_integration"):
        system._validate_optional_imports()


@pytest.mark.parametrize("entrypoint", ["project_guardian.system_orchestrator", "project_guardian.__main__", "project_guardian.api_server"])
def test_required_import_error_is_not_replaced_by_absolute_fallback(tmp_path, entrypoint):
    root = Path(__file__).resolve().parents[1]
    code = """
import builtins
import importlib
import sys
original = builtins.__import__

def intercept(name, globals=None, locals=None, fromlist=(), level=0):
    if name == 'module_registry':
        if level == 1 and (globals or {}).get('__name__') == 'project_guardian.system_orchestrator':
            raise ImportError('primary dependency failure')
        if level == 0:
            raise AssertionError('absolute fallback attempted')
    return original(name, globals, locals, fromlist, level)

builtins.__import__ = intercept
try:
    importlib.import_module(sys.argv[1])
except ImportError as exc:
    assert str(exc) == 'primary dependency failure', repr(exc)
else:
    raise AssertionError('import should fail')
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(root), env.get("PYTHONPATH", "")])
    result = subprocess.run(
        [sys.executable, "-c", code, entrypoint],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
