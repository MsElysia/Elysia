"""Missing watcher dependency must not suppress pure proposal functionality.

Load a fresh copy of the production module with actual imports deliberately
blocked. No replacement watchdog package, handler, observer, or threads.
"""
import builtins
import importlib.util
import runpy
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

@pytest.mark.parametrize("existing", [False, True])
def test_cli_list_reports_unavailable_without_writes(
        proposal_without_watcher, tmp_path, monkeypatch, capsys, existing):
    script = Path(__file__).resolve().parents[1] / "elysia_proposals_cli.py"
    root = tmp_path / "proposals"
    if existing:
        root.mkdir()
        (root / "sentinel.txt").write_bytes(b"unchanged")
    before = {p.relative_to(tmp_path): p.read_bytes() if p.is_file() else None
              for p in tmp_path.rglob("*")}
    threads_before = set(threading.enumerate())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(script), "list"])
    monkeypatch.setattr(sys, "path", list(sys.path))
    # Execute the exact CLI entry point. No command should run when the
    # integrated system is unavailable.
    with pytest.raises(SystemExit) as failure:
        runpy.run_path(str(script), run_name="__main__")
    assert failure.value.code == 1
    captured = capsys.readouterr()
    assert "Proposal watcher unavailable" in captured.err
    assert "watchdog" in captured.err
    assert "Traceback" not in captured.err
    assert not captured.out
    after = {p.relative_to(tmp_path): p.read_bytes() if p.is_file() else None
             for p in tmp_path.rglob("*")}
    assert after == before
    assert set(threading.enumerate()) == threads_before


def test_configured_cli_root_not_created_on_unavailable(
        proposal_without_watcher, tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "elysia_proposals_cli.py"
    monkeypatch.setattr(sys, "path", list(sys.path))
    cli = runpy.run_path(str(script))["ProposalCLI"]
    root = tmp_path / "configured"
    threads_before = set(threading.enumerate())
    with pytest.raises(ImportError, match="Proposal watcher unavailable.*watchdog"):
        cli(proposals_root=root)
    assert not root.exists()
    assert set(threading.enumerate()) == threads_before
