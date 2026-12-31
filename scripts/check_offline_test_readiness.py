#!/usr/bin/env python3
"""Read-only, standard-library preflight for offline Elysia test subsets.

No third-party packages or project code are imported; no subprocess or network is used.
A discoverable dependency is not an import/collection/test success.
"""
from __future__ import annotations

import argparse
import ast
import importlib.metadata as metadata
import importlib.util
import json
from pathlib import Path, PureWindowsPath
import re
import shutil
import sys


# Distribution name -> top-level import name. These are direct prerequisites,
# not a lockfile or a guarantee of compatible transitive dependencies.
DEPENDENCIES = {
    "pytest": "pytest", "pytest-asyncio": "pytest_asyncio",
    "Flask": "flask", "flask-cors": "flask_cors",
    "Flask-SocketIO": "flask_socketio", "Werkzeug": "werkzeug", "httpx": "httpx",
    "fastapi": "fastapi", "starlette": "starlette", "jinja2": "jinja2",
    "python-multipart": "multipart", "uvicorn": "uvicorn",
    "requests": "requests", "openai": "openai", "PyYAML": "yaml",
    "cryptography": "cryptography", "psutil": "psutil",
    "beautifulsoup4": "bs4", "lxml": "lxml", "pyttsx3": "pyttsx3",
    "pypdf": "pypdf", "python-docx": "docx", "reportlab": "reportlab",
}
PROFILES = {
    "startup-stdlib": ((), ("tests/test_contained_startup_prewrite.py",
                            "project_guardian/contained_startup.py")),
    "receipt-pytest": (("pytest",), ("tests/test_document_search_receipt_freshness.py",
                                    "tests/test_composition_outcome_feedback.py",
                                    "project_guardian/local_documents_search.py")),
    "review-pytest": (
        ("pytest", "fastapi", "starlette", "httpx", "jinja2", "python-multipart"),
        ("tests/test_review_decision_endpoints.py", "tests/test_approval_store_smoke.py",
         "tests/test_approval_history_integrity.py", "tests/test_approval_history_missing.py",
         "tests/test_review_queue.py", "tests/test_review_queue_smoke.py",
         "project_guardian/ui/app.py", "project_guardian/approval_store.py",
         "project_guardian/review_queue.py")),
    "review-storage": (
        ("fastapi", "starlette", "httpx", "jinja2", "python-multipart"),
        ("tests/test_review_storage_admission.py", "project_guardian/ui/app.py",
         "project_guardian/contained_startup.py", "project_guardian/review_queue.py",
         "project_guardian/approval_store.py")),
    "flask-memory": (
        ("pytest", "Flask", "Flask-SocketIO", "requests"),
        ("tests/test_memory_storage_refusal_contract.py", "tests/test_memory_storage_admission.py",
         "tests/test_control_panel_restricted_runtime.py", "project_guardian/ui_control_panel.py",
         "project_guardian/memory.py")),
    # Direct focused document fixtures only; not an import/collection or
    # complete transitive dependency proof. Node discovery is checked below.
    "document-focused": (
        ("pytest", "Flask", "Werkzeug", "Flask-SocketIO", "requests"),
        ("pytest.ini", "tests/conftest.py", "requirements.txt", "requirements-documents.txt",
         "tests/test_document_exact_chunk_preview.py", "tests/test_document_ai_suggestion.py",
         "tests/test_document_exact_chunk_preview_ui.js", "tests/test_document_save_queue.js",
         "tests/test_control_panel_restricted_runtime.py", "tests/test_conversation_store_containment.py",
         "tests/test_ea11a_local_chat_circuit.py", "project_guardian/__init__.py",
         "project_guardian/ui_control_panel.py", "project_guardian/document_ingestion.py",
         "project_guardian/memory.py", "project_guardian/memory_paths.py",
         "project_guardian/contained_startup.py", "project_guardian/local_memory_chat.py",
         "project_guardian/approved_fact_recall.py", "project_guardian/restricted_runtime_adapter.py")),
    "rc-slice": (
        ("pytest", "pytest-asyncio", "Flask", "flask-cors", "Flask-SocketIO",
         "cryptography", "PyYAML", "psutil", "httpx", "beautifulsoup4", "lxml",
         "requests", "openai", "pyttsx3", "pypdf", "python-docx", "reportlab"),
        ("requirements.txt", "requirements-documents.txt", "pytest.ini",
         "scripts/run_windows_intel_rc_tests.py")),
}


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def dependency_state(distribution: str, module: str) -> dict:
    """Inspect discovery and metadata independently; never import the package."""
    try:
        discoverable = importlib.util.find_spec(module) is not None
    except (ImportError, AttributeError, ValueError, OSError):
        discoverable = False
    try:
        version = metadata.version(distribution)
    except (metadata.PackageNotFoundError, ValueError, OSError):
        version = None
    # Metadata alone may be stale; import discovery alone may be a stub.
    status = ("DISCOVERABLE" if discoverable and version else
              "MISSING" if not discoverable and not version else "INCOMPLETE")
    return {"module": module, "version": version, "status": status}


def wheelhouse_state(directory: Path | None) -> tuple[str, set[str]]:
    """List only explicitly selected local wheel filenames, never cache contents."""
    if directory is None:
        return "NOT_INSPECTED", set()
    try:
        if not directory.is_dir():
            return "UNAVAILABLE", set()
        candidates = set()
        for entry in directory.iterdir():
            # PEP 427 wheel filename: distribution-version(-build)-tags.whl.
            # File presence does not establish compatible tags, hashes or closure.
            stem = entry.name[:-4]
            parts = stem.split("-")
            if entry.name.endswith(".whl") and len(parts) in (5, 6) and entry.is_file():
                candidates.add(normalized(parts[0]))
        return "INSPECTED_FILENAMES_ONLY", candidates
    except OSError:
        return "UNAVAILABLE", set()


def cache_directory_state(directory: Path | None) -> str:
    """Report only cache directory presence, not resolver/package availability."""
    if directory is None:
        return "NOT_INSPECTED"
    try:
        if not directory.exists():
            return "MISSING"
        if not directory.is_dir():
            return "UNAVAILABLE"
        return "PRESENT_NOT_RESOLVED" if next(iter(directory.iterdir()), None) else "EMPTY"
    except OSError:
        return "UNAVAILABLE"


def _rc_manifest_has_other_binding(tree: ast.Module, declaration: ast.Name) -> bool:
    """Reject explicit competing bindings and direct mutations, not arbitrary code."""
    name = declaration.id
    named_bindings = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                      ast.ExceptHandler, ast.MatchAs, ast.MatchStar)
    mutators = {"append", "clear", "extend", "insert", "pop", "remove", "reverse",
                "sort", "__init__", "__setitem__", "__delitem__", "__iadd__", "__imul__"}
    for node in ast.walk(tree):
        # Assignment, augmented assignment, loop targets, del, walrus, etc.
        if (isinstance(node, ast.Name) and node.id == name and node is not declaration
                and isinstance(node.ctx, (ast.Store, ast.Del))):
            return True
        # Subscript/attribute targets carry Store/Del on the outer expression,
        # while the list's Name itself carries Load.
        if isinstance(node, (ast.Subscript, ast.Attribute)):
            base = node.value
            if isinstance(base, ast.Name) and base.id == name:
                if isinstance(node.ctx, (ast.Store, ast.Del)):
                    return True
                if isinstance(node, ast.Attribute) and node.attr in mutators:
                    return True
        # These explicit bindings are stored as strings instead of ast.Name.
        if isinstance(node, named_bindings) and node.name == name:
            return True
        if isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == name:
            return True
        if isinstance(node, ast.MatchMapping) and node.rest == name:
            return True
        if isinstance(node, ast.arg) and node.arg == name:
            return True
    return False


def rc_required_files(root: Path) -> tuple[str, ...] | None:
    """Admit one unambiguous portable literal list, without executing the runner."""
    try:
        tree = ast.parse((root / "scripts/run_windows_intel_rc_tests.py").read_text(encoding="utf-8"))
        assignments = [
            node for node in tree.body if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "RC_REQUIRED"
        ]
        if len(assignments) != 1:
            return None
        assignment = assignments[0]
        # Keep admission conservative even for nested explicit bindings.
        if _rc_manifest_has_other_binding(tree, assignment.targets[0]):
            return None
        paths = ast.literal_eval(assignment.value)
        if not isinstance(paths, list) or not paths:
            return None
        seen = set()
        for path in paths:
            if not isinstance(path, str) or not path.startswith("tests/"):
                return None
            # Check raw components before pathlib can normalize dots, empty
            # segments or host-specific separators. Reject Windows aliases and
            # names that cannot be used as ordinary files on both platforms.
            if any(part in ("", ".", "..") or part.endswith((" ", "."))
                   or re.search(r'[<>:"\\|?*\x00-\x1f\x7f\ud800-\udfff]', part)
                   or PureWindowsPath(part).is_reserved()
                   for part in path.split("/")):
                return None
            key = path.casefold()
            if key in seen:
                return None
            seen.add(key)
        return tuple(paths)
    except (OSError, SyntaxError, ValueError, TypeError, UnicodeError):
        return None


def inspect(root: Path, selected: tuple[str, ...], wheelhouse: Path | None = None,
            cache_dir: Path | None = None) -> dict:
    needed = {name for profile in selected for name in PROFILES[profile][0]}
    deps = {name: dependency_state(name, DEPENDENCIES[name]) for name in sorted(needed)}
    wheel_status, wheels = wheelhouse_state(wheelhouse)
    for name, info in deps.items():
        info["wheel_filename_present"] = (
            normalized(name) in wheels if wheel_status == "INSPECTED_FILENAMES_ONLY" else None
        )
    profiles = {}
    for name in selected:
        packages, files = PROFILES[name]
        unknown_rc_list = False
        if name == "rc-slice":
            rc = rc_required_files(root)
            unknown_rc_list = rc is None
            files += rc or ()
        missing_files = [p for p in files if not (root / p).is_file()]
        unavailable = [p for p in packages if deps[p]["status"] != "DISCOVERABLE"]
        unavailable_executables = []
        if name == "document-focused":
            # A PATH lookup is not execution, a version check, or trust proof.
            # Never disclose the resolved absolute executable path.
            try:
                node_available = shutil.which("node") is not None
            except OSError:
                node_available = False
            if not node_available:
                unavailable_executables.append("node")
        status = ("BLOCKED" if missing_files or unavailable or unknown_rc_list or unavailable_executables else
                  "PREREQUISITES_DISCOVERABLE")
        profiles[name] = {"status": status, "unavailable_dependencies": unavailable,
                          "missing_source_files": missing_files,
                          "rc_test_list_unreadable": unknown_rc_list}
        if name == "document-focused":
            profiles[name]["unavailable_executables"] = unavailable_executables
    return {
        "python": ".".join(map(str, sys.version_info[:3])),
        "isolated_python": bool(sys.flags.isolated),
        "wheelhouse": wheel_status,
        "cache_directory": cache_directory_state(cache_dir),
        "cache_resolution": "NOT_ATTEMPTED",
        "dependencies": deps,
        "profiles": profiles,
        "tests_executed": False,
        "acceptance": "NOT_RUN",
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="Explicit disposable source checkout (default: script's checkout)")
    parser.add_argument("--profile", choices=tuple(PROFILES), action="append",
                        help="Check named subset(s); default: all profiles")
    parser.add_argument("--wheelhouse", type=Path, help="Optional existing local wheel directory")
    parser.add_argument("--cache-dir", type=Path, help="Optional known local package cache directory")
    args = parser.parse_args(argv)
    report = inspect(args.root, tuple(args.profile or PROFILES), args.wheelhouse, args.cache_dir)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 2 if any(p["status"] == "BLOCKED" for p in report["profiles"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
