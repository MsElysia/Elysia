"""Missing watcher dependency must not suppress pure proposal functionality.

Load a fresh copy of the production module with actual imports deliberately
blocked. No replacement watchdog package, handler, observer, or threads.
"""
import builtins
import importlib.util
import sys
import threading
from pathlib import Path

import pytest


@pytest.fixture(params=["missing", "incompatible"])
def proposal_without_watcher(monkeypatch, request):
    name = "project_guardian.proposal_system"
    source = Path(__file__).resolve().parents[1] / "project_guardian/proposal_system.py"
    original_import = builtins.__import__

    def blocked_import(module, *args, **kwargs):
        if module == "watchdog" or module.startswith("watchdog."):
            if request.param == "missing":
                raise ModuleNotFoundError("No module named 'watchdog'", name="watchdog")
            raise ImportError("incompatible optional watchdog")
        return original_import(module, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def test_pure_proposal_classes_without_dependency(proposal_without_watcher, tmp_path):
    module = proposal_without_watcher
    validator = module.ProposalValidator()
    assert validator.validate_structure(tmp_path)["valid"] is False
    manager = module.ProposalLifecycleManager(tmp_path)
    assert manager.find_similar_proposals("synthetic") == []
    assert manager.transition_to_design("missing")["status"] == "error"


def test_watcher_and_integrated_startup_fail_closed(proposal_without_watcher, tmp_path, caplog):
    module = proposal_without_watcher
    root = tmp_path / "not-created"
    before = set(threading.enumerate())
    assert module.Observer is None
    assert module.FileSystemEventHandler is None
    with pytest.raises(ImportError, match="Proposal watcher unavailable.*watchdog") as watcher:
        module.ProposalWatcher(module.ProposalLifecycleManager(root))
    with pytest.raises(ImportError, match="Proposal watcher unavailable.*watchdog") as system:
        module.ProposalSystem(proposals_root=root)
    assert isinstance(watcher.value.__cause__, ImportError)
    assert isinstance(system.value.__cause__, ImportError)
    assert not root.exists()
    assert set(threading.enumerate()) == before
    assert "Proposal system initialized" not in caplog.text


def test_existing_architect_reports_unavailable(proposal_without_watcher, tmp_path, monkeypatch, caplog):
    from core_modules.elysia_core_comprehensive.architect_core import ArchitectCore

    monkeypatch.chdir(tmp_path)
    # Existing optional proposals path only; explicitly disable WebScout.
    architect = ArchitectCore(enable_proposals=True, enable_webscout=False)
    assert architect.proposal_system is None
    assert architect.get_status_report()["ProposalSystem"] == {"status": "not_available"}
    assert architect.webscout is None
    assert not (tmp_path / "proposals").exists()
    assert "Proposal system not available" in caplog.text
