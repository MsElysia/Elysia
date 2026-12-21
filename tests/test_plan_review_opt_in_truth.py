"""Actual authenticated proposal route; inert Ollama transport, disposable data."""
import json

import pytest

from project_guardian import local_memory_chat as chat
from test_control_panel_restricted_runtime import _auth, _memory, _panel

ROUTE = "/api/composition/propose"
GOAL = "Compare fictional flooring quotes"
CONSTRAINTS = ["Exclude freight."]


@pytest.fixture
def circuit(tmp_path, monkeypatch):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    created = client.post("/api/conversations", headers=headers, json={
        "objective": GOAL, "constraints": CONSTRAINTS})
    assert created.status_code == 201
    cid = created.get_json()["conversation_id"]
    calls = []
    def inert(model, method, path, payload=None):
        calls.append((model.model, method, path, payload))
        assert model.model == "fixture-planner:1"
        if path == "/api/tags":
            return {"models": [{"name": model.model}]}
        if path == "/api/show":
            return {"model_info": {"general.architecture": "fixture"}}
        assert path == "/api/chat"
        return {"done": True, "model": model.model, "message": {"content": json.dumps({
            "objective": GOAL, "steps": [{"capability": "local.documents.search",
                                           "expected_outcome": "Find quotes"}]})}}
    monkeypatch.setattr(chat.LocalOllama, "_request", inert)
    body = {"goal": GOAL, "constraints": CONSTRAINTS, "conversation_id": cid,
            "expected_revision": 0, "completion_condition": ""}
    original = panel._conversation_store().get(cid)
    def ask(extra=None, auth=True):
        response = client.post(ROUTE, headers=headers if auth else {}, json={**body, **(extra or {})})
        assert panel._conversation_store().get(cid) == original
        assert not (tmp_path / "memory.json").exists()
        return response
    return ask, calls


@pytest.mark.parametrize("extra,count", [
    ({"run_local_reviews": True}, 3),
    ({"preview_review_prompts": True}, 1),
])
def test_explicit_review_request_is_advisory(circuit, extra, count):
    ask, calls = circuit
    result = ask(extra)
    assert result.status_code == 200, result.get_json()
    body = result.get_json()
    assert body["success"] and body["review_previews"]
    assert body["review_calls"] == count - 1
    assert body["authorization_granted"] is False
    assert len([c for c in calls if c[2] == "/api/chat"]) == count

@pytest.mark.parametrize("extra", [
    {"run_local_reviews": "false"}, {"run_local_reviews": 1}, {"run_local_reviews": None},
    {"preview_review_prompts": []}, {"preview_review_prompts": "true"},
    {"checker_model": True}, {"checker_model": {"name": "fixture"}},
    {"checker_model": "fixture-checker:2"},
])
def test_malformed_review_options_fail_without_inference(circuit, extra):
    ask, calls = circuit
    result = ask(extra)
    assert result.status_code == 400
    assert result.get_json()["error"] == "invalid_plan_review_options"
    assert result.get_json()["authorization_granted"] is False
    assert not calls


def test_ordinary_and_explicit_opt_out_are_same_single_call(circuit):
    ask, calls = circuit
    normal = ask()
    assert normal.status_code == 200, normal.get_json()
    expected = normal.get_json()
    assert expected["validated"]["objective"] == GOAL
    assert expected["validated"]["constraints"] == CONSTRAINTS
    assert expected["authorization_granted"] is False
    assert len([c for c in calls if c[2] == "/api/chat"]) == 1
    first_messages = calls[-1][3]["messages"]
    calls.clear()
    opt_out = ask({"run_local_reviews": False, "preview_review_prompts": False, "checker_model": None})
    assert opt_out.status_code == 200, opt_out.get_json()
    assert opt_out.get_json() == expected
    assert len([c for c in calls if c[2] == "/api/chat"]) == 1
    assert calls[-1][3]["messages"] == first_messages


def test_review_options_do_not_override_auth_or_conversation_constraints(circuit):
    ask, calls = circuit
    denied = ask({"run_local_reviews": True}, auth=False)
    assert denied.status_code in (401, 403)
    conflict = ask({"run_local_reviews": True, "constraints": ["Use freight."]})
    assert conflict.status_code == 400
    assert "constraints" in conflict.get_json()["error"].casefold()
    assert not calls


@pytest.mark.parametrize("phase,expected", [
    ("normal", 3), ("preview", 1), ("stale_revision", 0),
    ("first_reply", 2), ("second_reply", 3), ("second_show", 2),
    ("second_connect", 2), ("send_error", 3), ("length", 3),
])
def test_strict_http_and_durable_task_fence(tmp_path, monkeypatch, phase, expected):
    from unittest.mock import MagicMock
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    cid = client.post("/api/conversations", headers=headers, json={
        "objective": GOAL, "constraints": CONSTRAINTS, "completion_condition": "Show sources."
    }).get_json()["conversation_id"]
    store = panel._conversation_store()
    original = store.get(cid)
    sent = []
    def edit():
        store.update_task_fields(cid, {"completion_condition": "New condition."})
    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11434)
            self.sock = self
        def connect(self): pass
        def settimeout(self, seconds): pass
        def close(self): pass
        def request(self, method, path, body=None, headers=None):
            payload = json.loads(body) if body else {}
            self.path = path
            if path == "/api/tags":
                value = {"models": [{"name": "fixture-planner:1"}]}
            elif path == "/api/show":
                value = {"model_info": {"general.architecture": "fixture"}}
            else:
                assert path == "/api/chat"
                sent.append(payload)
                n = len(sent)
                assert payload["options"]["num_predict"] == 512
                if n == 1:
                    answer = {"objective": GOAL, "steps": [
                        {"capability": "local.documents.search", "expected_outcome": "Private fixture"}]}
                elif n == 2:
                    answer = {"decision": "check", "step": 1, "reason": "missing_input"}
                else:
                    answer = {"decision": "check", "operation": "find evidence", "check": "source_match"}
                self.n = n
                if phase == "send_error" and n == 2:
                    raise OSError("synthetic send failure")
                value = {"model": payload["model"], "done": True,
                         "done_reason": "length" if phase == "length" and n == 2 else "stop",
                         "message": {"content": json.dumps(answer)}}
            self.response = MagicMock()
            self.response.status = 200
            self.response.read.return_value = json.dumps(value).encode()
        def getresponse(self):
            if ((phase == "first_reply" and getattr(self, "n", 0) == 2)
                    or (phase == "second_reply" and getattr(self, "n", 0) == 3)
                    or (phase == "second_show" and self.path == "/api/show" and len(sent) == 2)):
                edit()
            if phase == "second_connect" and self.path == "/api/show" and len(sent) == 2:
                Connections.change_next = True
            return self.response
    class Connections(Connection):
        change_next = False
        def connect(self):
            if type(self).change_next:
                type(self).change_next = False
                edit()
    monkeypatch.setattr(chat.http.client, "HTTPConnection", Connections)
    response = client.post(ROUTE, headers=headers, json={
        "goal": GOAL, "constraints": CONSTRAINTS, "conversation_id": cid,
        "expected_revision": 1 if phase == "stale_revision" else 0,
        "completion_condition": "Show sources.", "run_local_reviews": phase != "preview",
        "preview_review_prompts": True})
    data = response.get_json()
    assert len(sent) == expected
    assert data["review_calls"] == max(0, expected - 1)
    assert data["planner_calls"] == min(1, expected)
    assert data["authorization_granted"] is False
    if phase in ("stale_revision", "first_reply", "second_reply", "second_show", "second_connect"):
        assert response.status_code == 409, data
        assert not ({"validated", "proposed", "review_previews", "local_review"} & data.keys())
    else:
        assert response.status_code == 200, data
        assert store.get(cid) == original
        if phase != "preview":
            assert data["local_review"]["same_model_name"] is True
            assert data["local_review"]["sequencing"]["status"] == (
                "unavailable" if phase in ("send_error", "length") else "check")
    for payload in sent[1:]:
        assert GOAL not in json.dumps(payload)
        assert "Private fixture" not in json.dumps(payload)
        assert CONSTRAINTS[0] not in json.dumps(payload)
    assert not (tmp_path / "memory.json").exists()


def test_rendered_dashboard_review_handlers(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node required for rendered dashboard test")
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    for marker in ('onclick="proposeCapabilityPlan(false, true)"',
                   'onclick="proposeCapabilityPlan(true, true)"',
                   'id="plan-review-preview" hidden'):
        assert marker in html
    target = tmp_path / "rendered.html"
    target.write_text(html, encoding="utf-8")
    run = subprocess.run([node, "--test", "tests/test_plan_review_preview_ui.js"],
                         cwd=Path(__file__).resolve().parents[1],
                         env=dict(os.environ, ELYSIA_TEST_RENDERED_DASHBOARD=str(target)),
                         capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize("mode", ["preview", "review"])
@pytest.mark.parametrize("state", [
    "initial", "committed", "missing", "revision_mismatch", "checkpoint_bool",
    "checkpoint_float", "checkpoint_schema", "checkpoint_identity", "checkpoint_json",
    "record_bool", "record_float", "record_missing_revision", "record_schema", "record_identity",
    "record_json", "record_missing", "initial_directory", "initial_null",
    "initial_missing_revision", "record_negative", "checkpoint_negative",
])
def test_committed_checkpoint_admission(tmp_path, monkeypatch, mode, state):
    _checkpoint_circuit(tmp_path, monkeypatch, mode, state)


@pytest.mark.parametrize("mode,phase", [
    ("preview", "healthy"), ("review", "healthy"),
    ("preview", "planner_delete"), ("review", "planner_delete"),
    ("preview", "planner_alias"), ("review", "planner_alias"),
    ("review", "first_delete"), ("review", "second_delete"),
    ("review", "first_alias"), ("review", "second_alias"),
    ("preview", "planner_unrelated"), ("review", "first_unrelated"),
    ("review", "second_recordalias"), ("review", "first_recorddelete"),
    ("review", "checker_tags_delete"), ("review", "checker_show_delete"),
    ("review", "checker_tags_alias"), ("review", "checker_show_alias"),
    ("ordinary", "healthy"), ("ordinary", "missing"),
    ("denied", "missing"),
])
def test_checkpoint_mutation_fence(tmp_path, monkeypatch, mode, phase):
    _checkpoint_circuit(tmp_path, monkeypatch, mode, phase)


@pytest.mark.parametrize("mode", ["preview", "review"])
@pytest.mark.parametrize("state", [
    "truncated", "nohash", "malformedhash", "wronghash", "changedfield",
    "duplicateconflict", "duplicateidentical", "duplicateescaped", "duplicatenested",
])
def test_checkpoint_integrity_matrix(tmp_path, monkeypatch, mode, state):
    _checkpoint_circuit(tmp_path, monkeypatch, mode, state)


@pytest.mark.parametrize("mode,phase", [
    ("preview", "planner_digest"), ("preview", "planner_duplicate"),
    ("review", "checker_tags_digest"), ("review", "checker_show_duplicate"),
    ("review", "planner_tags_duplicate"), ("review", "planner_show_digest"),
    ("review", "first_tags_digest"), ("review", "first_show_duplicate"),
    ("review", "second_tags_duplicate"), ("review", "second_show_digest"),
    ("review", "planner_digest"), ("review", "first_digest"),
    ("review", "second_duplicate"), ("review", "first_duplicate"),
    ("review", "planner_objective"), ("review", "first_constraints"),
    ("review", "second_completion"), ("review", "first_recordidentity"),
    ("preview", "initial_unreadable"), ("review", "initial_unreadable"),
])
def test_checkpoint_integrity_late_fence(tmp_path, monkeypatch, mode, phase):
    _checkpoint_circuit(tmp_path, monkeypatch, mode, phase)


def _checkpoint_circuit(tmp_path, monkeypatch, mode, state):
    """Actual persisted records and real HTTP adapter with intercepted wire."""
    from unittest.mock import MagicMock
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    cid = client.post("/api/conversations", headers=headers, json={
        "objective": GOAL, "constraints": CONSTRAINTS, "completion_condition": "Show sources."
    }).get_json()["conversation_id"]
    store = panel._conversation_store()
    cpath = store._checkpoint_path(cid)
    rpath = store._conv_path(cid)
    revision = 0 if state.startswith("initial") else 1
    if revision:
        assert store.write_checkpoint(cid, reason="operator")["revision"] == 1
    def change(path, key, value):
        obj = json.loads(path.read_text(encoding="utf-8"))
        obj[key] = value
        path.write_text(json.dumps(obj), encoding="utf-8")
    initial_changes = {
        "revision_mismatch": (cpath, "revision", 0),
        "checkpoint_bool": (cpath, "revision", True),
        "checkpoint_float": (cpath, "revision", 1.0),
        "checkpoint_schema": (cpath, "schema", "invalid"),
        "checkpoint_identity": (cpath, "conversation_id", "other"),
        "record_bool": (rpath, "checkpoint_revision", True),
        "record_float": (rpath, "checkpoint_revision", 1.0),
        "record_negative": (rpath, "checkpoint_revision", -1),
        "checkpoint_negative": (cpath, "revision", -1),
        "record_schema": (rpath, "schema", "invalid"),
        "record_identity": (rpath, "conversation_id", "other"),
    }
    if state in initial_changes:
        change(*initial_changes[state])
    elif state == "missing":
        cpath.unlink()
    elif state in ("record_missing_revision", "initial_missing_revision"):
        obj = json.loads(rpath.read_text()); del obj["checkpoint_revision"]
        rpath.write_text(json.dumps(obj))
    elif state == "checkpoint_json":
        cpath.write_text("{")
    elif state == "record_json":
        rpath.write_text("{")
    elif state == "record_missing":
        rpath.unlink()
    elif state == "initial_directory":
        cpath.mkdir()
    elif state == "initial_null":
        cpath.write_text("null")

    def damage(kind):
        payload = json.loads(cpath.read_bytes())
        raw = json.dumps(payload)
        if kind == "truncated":
            raw = json.dumps({k: payload[k] for k in ("schema", "conversation_id", "revision")})
        elif kind == "nohash":
            del payload["content_sha256"]
            raw = json.dumps(payload)
        elif kind in ("malformedhash", "wronghash", "digest", "changedfield"):
            if kind == "malformedhash":
                payload["content_sha256"] = "wrong"
            elif kind == "wronghash":
                payload["content_sha256"] = "0" * 64
            else:
                payload["completion_condition"] = "Synthetic altered condition."
            raw = json.dumps(payload)
        else:
            prefix = {
                "duplicate": '"revision":99',
                "duplicateconflict": '"revision":99',
                "duplicateidentical": '"revision":1',
                "duplicateescaped": r'"\u0072evision":99',
                "duplicatenested": '"reason":{"discarded":[{"x":0,"x":1}]}',
            }[kind]
            raw = "{" + prefix + "," + raw[1:]
            assert json.loads(raw) == payload
        cpath.write_text(raw, encoding="utf-8")

    if state in ("truncated", "nohash", "malformedhash", "wronghash", "changedfield",
                 "duplicateconflict", "duplicateidentical", "duplicateescaped", "duplicatenested"):
        damage(state)
    if state == "initial_unreadable":
        from pathlib import Path
        cpath.write_text("{}", encoding="utf-8")
        real_read_text = Path.read_text
        def unreadable(self, *args, **kwargs):
            if self == cpath:
                raise PermissionError("synthetic inaccessible checkpoint")
            return real_read_text(self, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", unreadable)

    # Compare the complete disposable footprint, not just the selected record.
    from test_conversation_store_containment import snapshot as full_snapshot
    store.create(objective="Unrelated synthetic conversation")
    def snapshot():
        return full_snapshot(tmp_path)
    expected_bytes = snapshot()
    wire = []; sent = []
    def mutate(kind):
        nonlocal expected_bytes
        if kind == "delete":
            cpath.unlink()
        elif kind == "recordalias":
            change(rpath, "checkpoint_revision", True)
        elif kind == "recorddelete":
            rpath.unlink()
        elif kind == "unrelated":
            change(cpath, "advancement_needs_review", 0)
        elif kind in ("digest", "duplicate"):
            damage(kind)
        elif kind == "objective":
            change(rpath, "objective", "Changed objective.")
        elif kind == "constraints":
            change(rpath, "constraints", ["Changed constraint."])
        elif kind == "completion":
            change(rpath, "completion_condition", "Changed completion.")
        elif kind == "recordidentity":
            change(rpath, "conversation_id", "conv_0000000000000000")
        else:
            change(cpath, "revision", True)
        expected_bytes = snapshot()
    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11434)
            self.sock = self
        def connect(self): pass
        def settimeout(self, seconds): pass
        def close(self): pass
        def request(self, method, path, body=None, headers=None):
            payload = json.loads(body) if body else {}
            wire.append(path)
            self.path = path
            if path == "/api/tags":
                value = {"models": [{"name": "fixture-planner:1"}, {"name": "fixture-checker:2"}]}
            elif path == "/api/show":
                value = {"model_info": {"general.architecture": "fixture"}}
            else:
                assert path == "/api/chat"
                sent.append(payload)
                n = len(sent)
                answers = [
                    {"objective": GOAL, "steps": [{"capability": "local.documents.search",
                                                  "expected_outcome": "Find quotes"}]},
                    {"decision": "check", "step": 1, "reason": "missing_input"},
                    {"decision": "check", "operation": "find evidence", "check": "source_match"},
                ]
                value = {"model": payload["model"], "done": True, "done_reason": "stop",
                         "message": {"content": json.dumps(answers[n-1])}}
            self.response = MagicMock()
            self.response.status = 200
            self.response.read.return_value = json.dumps(value).encode()
        def getresponse(self):
            phase, _, kind = state.rpartition("_")
            if ((self.path == "/api/chat" and phase == {1: "planner", 2: "first", 3: "second"}[len(sent)])
                    or (len(sent) == 0 and phase == "checker_tags" and self.path == "/api/tags")
                    or (len(sent) == 0 and phase == "checker_show" and self.path == "/api/show")
                    or (phase == {0: "planner", 1: "first", 2: "second"}.get(len(sent), "") + "_tags"
                        and self.path == "/api/tags" and wire[:2] == ["/api/tags", "/api/show"]
                        and len(wire) > 2)
                    or (phase == {0: "planner", 1: "first", 2: "second"}.get(len(sent), "") + "_show"
                        and self.path == "/api/show" and len(wire) > 2)):
                mutate(kind)
            return self.response
    monkeypatch.setattr(chat.http.client, "HTTPConnection", Connection)
    body = {"goal": GOAL, "constraints": CONSTRAINTS, "conversation_id": cid,
            "expected_revision": revision, "completion_condition": "Show sources."}
    if mode == "preview":
        body["preview_review_prompts"] = True
    elif mode in ("review", "denied"):
        body.update(run_local_reviews=True, checker_model="fixture-checker:2")
    response = client.post(ROUTE, headers={} if mode == "denied" else headers, json=body)
    data = response.get_json()
    assert snapshot() == expected_bytes
    assert not (tmp_path / "memory.json").exists()
    if mode == "denied":
        assert response.status_code in (401, 403) and not wire
        return
    if mode == "ordinary" or state in ("initial", "committed", "healthy"):
        assert response.status_code == 200, data
        assert len(sent) == (3 if mode == "review" else 1)
        assert data["authorization_granted"] is False
        if mode == "ordinary":
            assert "review_calls" not in data and "review_previews" not in data
            assert "planner_calls" not in data
        else:
            assert data["planner_calls"] == 1
        return
    assert response.status_code == 409, data
    assert data["authorization_granted"] is False
    assert not ({"validated", "proposed", "review_previews", "local_review"} & data.keys())
    assert data["review_calls"] == max(0, len(sent)-1)
    expected_sends = {"planner": 1, "first": 2, "second": 3,
                      "planner_tags": 0, "planner_show": 0,
                      "first_tags": 1, "first_show": 1,
                      "second_tags": 2, "second_show": 2}
    phase = state.rpartition("_")[0]
    assert len(sent) == expected_sends.get(phase, 0)
    assert data["planner_calls"] == min(1, len(sent))
    if phase == "checker_tags":
        assert wire == ["/api/tags"]
    elif phase == "checker_show":
        assert wire == ["/api/tags", "/api/show"]
    elif phase.endswith("_tags") and phase in expected_sends:
        assert wire[-1] == "/api/tags"
    elif phase.endswith("_show") and phase in expected_sends:
        assert wire[-1] == "/api/show"
    elif phase not in expected_sends:
        assert not wire
