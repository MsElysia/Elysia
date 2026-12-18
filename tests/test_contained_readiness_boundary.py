"""Real contained entry and restricted UI, isolated subprocesses without listeners."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROBE = r'''
import json
import os
from pathlib import Path
import runpy
import sys
import threading
import traceback

root, mode, entry = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
attempts = []
def audit(event, args):
    if event in ("socket.connect", "subprocess.Popen", "os.system", "socket.bind"):
        # Refuse before any real external operation, including capability probes.
        raise PermissionError("contained test denies " + event)
sys.addaudithook(audit)

import requests
def no_legacy_get(url, *args, **kwargs):
    attempts.append((str(url), "".join(traceback.format_stack(limit=12))))
    raise ConnectionError("synthetic offline transport")
requests.get = no_legacy_get

from project_guardian.local_memory_chat import LocalOllama, ChatBoundaryError
local_calls = []
catalog = {"models": [{"name": "synthetic:1b"}]}
def local_request(self, method, path, payload=None):
    local_calls.append((method, path))
    assert method == "GET" and path == "/api/tags"
    if catalog is None:
        raise ChatBoundaryError("synthetic local model unavailable")
    return catalog
LocalOllama._request = local_request

if mode == "cli":
    sys.argv = [entry, "--disposable-root", str(root), "--enable-ui", "--json-status"]
    try:
        runpy.run_path(entry, run_name="__main__")
    except SystemExit as exc:
        assert exc.code == 0, exc.code
    assert not attempts, attempts
    assert not local_calls, local_calls
    assert len(threading.enumerate()) == 1, threading.enumerate()
    sys.exit(0)

from project_guardian.contained_startup import start_contained_guardian
from project_guardian.guardian_singleton import reset_singleton
threads = {t.ident for t in threading.enumerate()}
guardian, cfg = start_contained_guardian(root, ui_enabled=True, ui_auto_start=False)
try:
    assert not cfg["autonomy_config"]["enabled"]
    assert not cfg["start_background_workers"]
    assert not cfg["ui_config"]["auto_start"]
    assert Path(cfg["memory_filepath"]).is_relative_to(root)
    assert not attempts, attempts
    assert not local_calls, local_calls
    # Seed stale legacy readiness to ensure contained reports do not borrow it.
    from project_guardian import planner_readiness as readiness
    readiness._canonical_model = "historical:1b"
    readiness._installed_names = ["historical:1b"]
    readiness._ollama_reachable = readiness._model_installed = readiness._startup_health_ok = True
    guardian._startup_operational_state_cache_ts = 0
    for planner in (guardian.get_planner_runtime_status(),
                    guardian.get_startup_operational_state()["planner_runtime_status"]):
        assert planner["planner_readiness"] == "unavailable", planner
        assert planner["planner_enabled"] is False
        assert planner["autonomy_planner_mode"] == "disabled"
        assert not planner["ollama_reachable"] and not planner["ollama_installed_match"]
        assert not planner["canonical_ollama_model"] and not planner["installed_model_tags_sample"]

    panel = guardian.ui_panel
    client = panel.app.test_client()
    headers = {"X-Elysia-Identity": "dashboard-operator",
               "X-Elysia-Token": panel._dashboard_operator_token()}
    assert client.get("/api/status").status_code == 200
    status = client.get("/api/local-model/status", headers=headers).get_json()
    assert not status["configured"] and not status["connected"] and not status["available"]
    assert status["cloud_fallback"] is False
    assert not local_calls and not attempts

    statement = "The harbor city of the fictional country Veridia is Silverhaven."
    if mode == "save":
        saved = client.post("/api/restricted/v1/facts", headers=headers, json={
            "statement": "The harbor city of the fictional country Veridia is Amberport."})
        assert saved.status_code == 201, saved.get_json()
        fact_id = saved.get_json()["fact"]["fact_id"]
        corrected = client.post(f"/api/restricted/v1/facts/{fact_id}/corrections",
                                headers=headers, json={"statement": statement})
        assert corrected.status_code == 200, corrected.get_json()
        (root / "test-fact-id.txt").write_text(fact_id)
    else:
        fact_id = (root / "test-fact-id.txt").read_text()
    data = {"message": "Which harbor city is in the country Veridia?",
            "use_local_model": False, "saved_facts_only": True}
    reply = client.post("/api/chat", headers=headers, json=data)
    assert reply.status_code == 200, reply.get_json()
    body = reply.get_json()
    assert body["provider"] == "restricted-memory"
    assert [(m["fact_id"], m["revision"], m["statement"]) for m in body["matches"]] == [(fact_id, 2, statement)]
    assert "Amberport" not in body["reply"]
    assert client.get(f"/api/restricted/v1/facts/{fact_id}/history", headers=headers).status_code == 200
    assert client.post("/api/chat", json=data).status_code == 401
    assert client.get("/api/local-model/status", environ_base={"REMOTE_ADDR": "192.0.2.3"},
                      headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403
    assert not attempts and not local_calls

    # Explicitly selected local model uses the existing loopback-only catalog path,
    # not the legacy planner or cloud transport. Test exact tag, missing tag, offline.
    os.environ["ELYSIA_LOCAL_MODEL"] = "synthetic:1b"
    status = client.get("/api/local-model/status", headers=headers).get_json()
    assert status["configured"] and status["connected"] and status["available"]
    assert status["cloud_fallback"] is False
    catalog = {"models": [{"name": "synthetic:2b"}]}
    status = client.get("/api/local-model/status", headers=headers).get_json()
    assert status["configured"] and status["connected"] and not status["available"]
    catalog = None
    status = client.get("/api/local-model/status", headers=headers).get_json()
    assert status["configured"] and not status["connected"] and not status["available"]
    assert status["cloud_fallback"] is False
    assert local_calls == [("GET", "/api/tags")] * 3 and not attempts
finally:
    guardian.shutdown()
    reset_singleton()
assert {t.ident for t in threading.enumerate()} == threads, threading.enumerate()
assert not attempts, attempts
'''


def _run(tmp_path, mode):
    root = tmp_path / "state"
    root.mkdir(exist_ok=True)
    env = os.environ.copy()
    for name in ("ELYSIA_LOCAL_MODEL", "ELYSIA_OLLAMA_MODEL", "OLLAMA_MODEL", "OLLAMA_BASE_URL", "OLLAMA_HOST"):
        env.pop(name, None)
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), TMPDIR=str(tmp_path),
               PYTHONPATH=os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")]))
    proc = subprocess.run([sys.executable, "-c", PROBE, str(root), mode,
                           str(ROOT / "scripts/start_contained_browser_memory.py")],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


def test_contained_cli_no_unsolicited_readiness_transport(tmp_path):
    _run(tmp_path, "cli")


def test_contained_fact_restart_and_explicit_model_status(tmp_path):
    _run(tmp_path, "save")
    _run(tmp_path, "restart")
