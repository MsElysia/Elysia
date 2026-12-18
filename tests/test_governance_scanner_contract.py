"""Inert source strings only: no execution of the AST fixtures."""
from collections import Counter
from pathlib import Path
from textwrap import dedent

import pytest

from governance_scan import scan_repository, scan_source


def scan(source, path="project_guardian/sample.py"):
    return scan_source(dedent(source).lstrip("\n"), path)


def operations(findings, category):
    return [f for f in findings if f.category == category and f.kind not in ("import", "setup")]


def test_import_inventory_and_parser_are_not_external_operations():
    fs = scan("""
        import requests as r
        import urllib.parse as p
        from subprocess import run as launch
        from http.client import HTTPConnection
        p.urlparse("https://example.invalid")
        r.Session()
        HTTPConnection("127.0.0.1")
    """)
    assert Counter(f.kind for f in fs) == {"import": 4, "setup": 2}
    assert not any(f.unresolved for f in fs)


def test_network_alias_nested_calls_and_exact_locations():
    fs = scan("""
        import requests as r
        from httpx import get as fetch
        def work():
            collect(r.get("x"), fetch("x"))
            fn = r.post
            fn("x")
            with r.Session() as session:
                session.get("x")
    """)
    got = operations(fs, "network")
    assert [(f.line, f.symbol) for f in got] == [
        (4, "requests.get"), (4, "httpx.get"), (6, "requests.post"), (8, "requests.Session.get")
    ]
    assert got[0].column == 13 and all(f.scope == ("def:work",) and f.unresolved for f in got)


def test_async_context_and_instance_receivers_are_detected():
    fs = scan("""
        import httpx as h
        import requests as r
        class A:
            def __init__(self):
                self.session = r.Session()
            async def operate(self):
                async with h.AsyncClient() as c:
                    await c.post("x")
                self.session.get("x")
    """)
    assert [(f.line, f.symbol) for f in operations(fs, "network")] == [
        (8, "httpx.AsyncClient.post"), (9, "requests.Session.get")
    ]


def test_gateway_requires_exact_path_and_lexical_function_body():
    source = """
        import requests as r
        class WebReader:
            async def fetch(self):
                r.get("x")
                def nested():
                    r.get("x")
                lambda: r.get("x")
            def sibling(self):
                r.get("x")
        class Other:
            def fetch(self):
                r.get("x")
        def fetch():
            r.get("x")
    """
    got = operations(scan(source, "project_guardian/external.py"), "network")
    assert [(f.line, f.classification) for f in got] == [
        (4, "gateway"), (6, "unresolved"), (7, "unresolved"), (9, "unresolved"),
        (12, "unresolved"), (14, "unresolved")
    ]
    assert all(f.unresolved for f in operations(scan(source), "network"))


def test_gateway_default_and_decorator_are_not_gateway_body():
    got = operations(scan("""
        import requests as r
        class WebReader:
            @decorate(r.get("x"))
            def fetch(self, x=r.get("x")):
                r.get("x")
    """, "project_guardian/external.py"), "network")
    assert [f.classification for f in got] == ["unresolved", "unresolved", "gateway"]


def test_import_alias_scope_and_parameter_shadowing():
    fs = scan("""
        import requests as r
        def left():
            from httpx import get as only_here
            only_here("x")
        def right(only_here, r):
            only_here("x")
            r.get("x")
        def separate():
            r.get("x")
    """)
    assert [(f.line, f.symbol) for f in operations(fs, "network")] == [(4, "httpx.get"), (9, "requests.get")]


def test_file_modes_aliases_mutations_and_reads():
    fs = scan("""
        from builtins import open as op
        from pathlib import Path as P
        from os import rename as move
        import shutil as sh
        op("x", "r")
        op("x", mode="x")
        op("x", "r+")
        op("x", mode=unknown)
        P("x").open("wb")
        P("x").read_text()
        p = P("base") / "x"
        p.open(mode="a")
        move("x", "y")
        sh.copy2("x", "y")
        p.write_text("sample")
    """)
    got = operations(fs, "file_write")
    assert [f.line for f in got] == [6, 7, 8, 9, 12, 13, 14, 15]
    assert got[2].kind == "uncertain" and all(f.unresolved for f in got)


def test_subprocess_aliases_nested_and_gateway_sibling():
    fs = scan("""
        import subprocess as s
        from subprocess import run as launch
        import os as system
        class SubprocessRunner:
            def run_command(self):
                launch(["placeholder"])
            def other(self):
                consume(s.Popen(["placeholder"]), system.system("placeholder"))
    """, "project_guardian/subprocess_runner.py")
    assert [(f.line, f.symbol, f.classification) for f in operations(fs, "subprocess")] == [
        (6, "subprocess.run", "gateway"), (8, "subprocess.Popen", "unresolved"),
        (8, "os.system", "unresolved")
    ]


def test_dynamic_literal_and_unknown_imports():
    fs = scan("""
        import importlib as il
        __import__("requests").get("x")
        mod = il.import_module("subprocess")
        getattr(mod, "run")(["placeholder"])
        il.import_module(name)
        getattr(mod, method)()
    """)
    assert [(f.line, f.symbol) for f in operations(fs, "network")] == [(2, "requests.get")]
    assert [(f.line, f.symbol) for f in operations(fs, "subprocess")] == [(4, "subprocess.run")]
    assert [f.line for f in fs if f.category == "analysis" and f.unresolved] == [5, 6]


def test_review_candidate_remains_blocking_and_exact():
    fs = scan("""
        class ApprovalStore:
            def _save_store(self):
                open("x", "w")
            def elsewhere(self):
                open("x", "w")
    """, "project_guardian/approval_store.py")
    assert [f.classification for f in fs] == ["review_candidate", "unresolved"]
    assert all(f.unresolved for f in fs)


def test_parse_and_read_failure_are_visible(tmp_path):
    src = tmp_path / "project_guardian"
    src.mkdir()
    (src / "valid.py").write_text("import requests; requests.get('x')", encoding="utf-8")
    (src / "malformed.py").write_text("def (", encoding="utf-8")
    (src / "unreadable.py").write_bytes(b"\xff")
    (src / "test_ignored.py").write_text("def (", encoding="utf-8")
    files, fs = scan_repository(tmp_path)
    assert len(files) == 3
    errors = [f for f in fs if f.classification == "analysis_error"]
    assert [(f.path, f.kind, f.line) for f in errors] == [
        ("project_guardian/malformed.py", "parse_error", 1),
        ("project_guardian/unreadable.py", "read_error", 1),
    ]
    assert all(f.unresolved for f in errors)
    assert any(f.category == "network" and f.unresolved for f in fs)


def test_actual_repository_scans_sources_and_classifies_gateway_evidence():
    root = Path(__file__).resolve().parents[1]
    files, fs = scan_repository(root)
    assert "project_guardian/external.py" in files
    assert len(files) > 200
    assert not any(f.kind in ("read_error", "parse_error") for f in fs)
    for category in ("network", "file_write", "subprocess"):
        assert any(f.category == category and f.classification == "gateway" for f in fs)
    # Do not require outstanding violations to remain after future repairs.
    assert all(f.unresolved for f in fs if f.classification == "review_candidate")
    assert all(f.path in files and f.line > 0 and f.column > 0 for f in fs)


def test_unknown_file_mode_and_reflective_os_call_remain_blocking():
    fs = scan("""
        import os
        open(*args)
        getattr(os, operation)("x")
        os.open("x", os.O_RDONLY)
        os.open("x", flags)
    """)
    assert [(f.line, f.kind) for f in operations(fs, "file_write")] == [(2, "uncertain"), (5, "uncertain")]
    assert any(f.line == 3 and f.category == "analysis" and f.unresolved for f in fs)
