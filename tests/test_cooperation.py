"""Two disposable Elysia processes can exchange a rule without sharing a job."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

import types
if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "project_guardian")]
    sys.modules["project_guardian"] = package
from project_guardian import cooperation as peer


def test_v1_format_matches_fixed_example():
    packet = (
        '{"cases":[{"expected_count":0,"included":true},{"expected_count":0,"included":false},'
        '{"expected_count":null,"included":null}],"format":"elysia.check","method":"exclude_once",'
        '"version":1,"when":{"included":"subtract","separate":"keep","unknown":"ask"}}'
    )
    assert peer.export_method() == packet
    assert peer.review_method(packet)["decision"] == "ask"


@pytest.mark.parametrize("method, decisions", [
    ("exclude_once", ["subtract", "keep", "ask"]),
    ("include_once", ["keep", "add", "ask"]),
])
def test_portable_check_in_fresh_process(tmp_path, method, decisions, monkeypatch):
    marker = "PRIVATE-FIXTURE-912"
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", marker)
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("unexpected network"))
    packet = peer.export_method(method)
    assert packet.isascii() and len(packet) <= 512 and marker not in packet
    assert json.dumps(json.loads(packet), sort_keys=True, separators=(",", ":")) == packet
    child = """
import contextlib, io, json, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
with patch("socket.socket.connect", side_effect=AssertionError("offline")), contextlib.redirect_stdout(io.StringIO()):
    import types, pathlib
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(pathlib.Path(sys.argv[1]) / "project_guardian")]
    sys.modules["project_guardian"] = package
    from project_guardian.cooperation import review_method
    packet = sys.stdin.read()
    results = [review_method(packet, included=i) for i in (True, False, None)]
print(json.dumps(results))
"""
    proc = subprocess.run([sys.executable, "-B", "-c", child, str(Path(__file__).resolve().parents[1])],
                          input=packet, text=True, cwd=tmp_path, capture_output=True, timeout=60, check=True)
    results = json.loads(proc.stdout)
    assert results[-1] == peer.review_method(packet)
    assert [row["decision"] for row in results] == decisions
    assert {row["cases_passed"] for row in results} == {3}
    assert {row["method"] for row in results} == {method}
    assert {row["version"] for row in results} == {1}
    assert len({row["frontier_prompt"] for row in results}) == 1
    assert marker not in proc.stdout
    assert packet == peer.export_method(method)


@pytest.mark.parametrize("packet", [
    None, {}, 1, b"bad", "", "[", "[" * 513, " " + peer.export_method(), peer.export_method() + "\n",
    peer.export_method().replace('"version":1', '"version":true'),
    peer.export_method().replace('"version":1', '"version":2'),
    peer.export_method().replace('"version":1', '"version":1,"version":1'),
    peer.export_method().replace('"expected_count":0', '"expected_count":false'),
    peer.export_method().replace('"ask"', '"keep"'),
    peer.export_method().replace('"subtract"', '"run"'),
    peer.export_method().replace('"exclude_once"', '"include_once"'),
    peer.export_method().replace('"exclude_once"', '"еxclude_once"'),  # Cyrillic e
    peer.export_method().replace('"included":true', '"included":1'),
    peer.export_method()[:-1] + ',"authorization":true,"context":"PRIVATE-TEST"}',
])
def test_reject_unknown_or_noncanonical_packet_without_echo(packet):
    with pytest.raises(ValueError, match="^Expected a supported Elysia check") as exc:
        peer.review_method(packet)
    assert "PRIVATE" not in str(exc.value)


@pytest.mark.parametrize("choice", [1, 0, "true", {}, [], "PRIVATE-TEST"])
def test_no_coercion_or_custom_method(choice):
    with pytest.raises(ValueError, match="^Choose included"):
        peer.review_method(peer.export_method(), included=choice)
    with pytest.raises(ValueError, match="^Expected a supported"):
        peer.export_method(choice)


def test_check_all_cases_independently_even_if_local_exporter_is_wrong(monkeypatch):
    # A matching sender and receiver bug must not let a bad unused branch pass.
    packet = peer.export_method().replace('"subtract"', '"add"')
    monkeypatch.setattr(peer, "export_method", lambda name: packet)
    with pytest.raises(ValueError):
        peer.review_method(packet, included=False)
