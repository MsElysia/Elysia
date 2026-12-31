"""Real Flask workflow admission without listeners, providers or operator data."""
import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel


CID = "/api/conversations/conv_synthetic"
STEP = CID + "/task-steps/step_synthetic"
ROUTES = [
    ("GET", "/api/conversations"), ("POST", "/api/conversations"),
    ("GET", CID), ("PATCH", CID), ("POST", CID + "/resume"),
    ("GET", CID + "/checkpoint"), ("POST", CID + "/checkpoint"),
    ("GET", CID + "/task-state"), ("POST", CID + "/task-state"),
    *[("POST", STEP + "/" + action) for action in ("bind", "complete", "execute", "reopen")],
    *[("POST", "/api/composition/" + action) for action in (
        "propose", "evaluate-step", "rank-capabilities", "propose-replan", "apply-replan",
        "outcome-feedback", "check-inclusion", "receive-reviews", "browser-review",
    )],
    ("GET", "/api/composition/outcome-feedback"),
]


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("bind,peer,identity,contained,status", [
    ("127.0.0.1", "127.0.0.1", "missing", True, 401),
    ("127.0.0.1", "127.0.0.1", "bad_token", True, 401),
    ("127.0.0.1", "127.0.0.1", "bad_identity", True, 401),
    ("127.0.0.1", "192.0.2.3", "valid", True, 403),
    ("0.0.0.0", "127.0.0.1", "valid", True, 403),
    ("127.0.0.1", "127.0.0.1", "valid", False, 400),
])
def test_workflow_denial_before_parse_or_state(tmp_path, monkeypatch, method, path,
                                               bind, peer, identity, contained, status):
    from flask import Request
    from project_guardian.local_memory_chat import LocalOllama
    panel = _panel(_memory(tmp_path / "memory.json"), host=bind,
                   config={"contained_startup": contained, "disposable_root": str(tmp_path)})
    def forbidden(*args, **kwargs):
        pytest.fail("denied workflow accessed state, parsed request, or invoked model")
    monkeypatch.setattr(panel, "_conversation_store", forbidden)
    monkeypatch.setattr(panel, "_restricted_adapter", forbidden)
    monkeypatch.setattr(LocalOllama, "generate", forbidden)
    monkeypatch.setattr(Request, "get_json", forbidden)
    before = {str(p.relative_to(tmp_path)): p.read_bytes()
              for p in tmp_path.rglob("*") if p.is_file()}
    headers = {} if identity == "missing" else _auth(panel)
    if identity == "bad_token":
        headers["X-Elysia-Token"] = "incorrect"
    if identity == "bad_identity":
        headers["X-Elysia-Identity"] = "incorrect"
    headers.update({"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "::1"})
    response = panel.app.test_client().open(
        path, method=method, data='not json', content_type="application/json",
        headers=headers, environ_overrides={"REMOTE_ADDR": peer},
    )
    assert response.status_code == status
    body = response.get_json()
    assert body["success"] is False
    assert body.get("saved", False) is False
    assert body.get("executed", False) is False
    assert before == {str(p.relative_to(tmp_path)): p.read_bytes()
                      for p in tmp_path.rglob("*") if p.is_file()}


def test_authorized_task_lifecycle_and_restart(tmp_path):
    config = {"contained_startup": True, "disposable_root": str(tmp_path)}
    panel = _panel(_memory(tmp_path / "memory.json"), config=config)
    client = panel.app.test_client()
    auth = _auth(panel)
    def call(method, path, data=None, status=200):
        response = client.open(path, method=method, json=data, headers=auth)
        assert response.status_code == status, response.get_json()
        return response.get_json()
    created = call("POST", "/api/conversations", {"title": "Synthetic estimate"}, 201)
    cid = created["conversation_id"]
    base = "/api/conversations/" + cid
    assert any(c["conversation_id"] == cid for c in call("GET", "/api/conversations")["conversations"])
    call("PATCH", base, {"objective": "Calculate synthetic labor"})
    assert call("GET", base)["conversation"]["objective"] == "Calculate synthetic labor"
    saved = call("POST", base + "/task-state", {
        "expected_revision": 0, "outstanding_steps": ["Calculate labor", "Review estimate"],
        "next_safe_action": "Calculate labor",
    })
    step_id = saved["conversation"]["task_steps"][0]["step_id"]
    rev = saved["conversation"]["checkpoint_revision"]
    step = base + "/task-steps/" + step_id
    bound = call("POST", step + "/bind", {
        "expected_revision": rev, "capability": "calculator.labor",
        "arguments": {"hourly_rate_usd": "35", "painters": 2, "days": 3, "hours_per_day": 8},
    })
    rev = bound["conversation"]["checkpoint_revision"]
    assert call("POST", step + "/execute", {"expected_revision": rev,
                "authorize_calculator": False, "authorize_record_completion": True}, 403)["success"] is False
    assert call("GET", base + "/task-state")["task_steps"][0]["status"] == "pending"
    before = {str(p.relative_to(tmp_path)): p.read_bytes()
              for p in tmp_path.rglob("*") if p.is_file()}
    denied = client.post(step + "/execute", json={"expected_revision": rev,
                         "authorize_calculator": True, "authorize_record_completion": True})
    assert denied.status_code == 401
    assert before == {str(p.relative_to(tmp_path)): p.read_bytes()
                      for p in tmp_path.rglob("*") if p.is_file()}
    done = call("POST", step + "/execute", {
        "expected_revision": rev, "authorize_calculator": True,
        "authorize_record_completion": True, "execution_id": "exec_" + "f" * 16,
    })
    assert done["saved"] and done["verified"] and done["receipt"]["result"] == "1680"
    rev = done["conversation"]["checkpoint_revision"]
    assert call("GET", base + "/checkpoint")["checkpoint"]["revision"] == rev
    assert call("GET", "/api/composition/outcome-feedback")["success"]
    ranking = call("POST", "/api/composition/rank-capabilities", {
        "conversation_id": cid, "step_id": step_id, "expected_revision": rev,
    })
    assert ranking["success"] and not ranking["authorization_granted"]
    evaluation = call("POST", "/api/composition/evaluate-step", {
        "conversation_id": cid, "step_id": step_id,
    })
    assert evaluation["success"]
    assert call("POST", "/api/composition/outcome-feedback", {"fabricated": True},
                422)["success"] is False
    assert call("POST", base + "/resume")["authorization_inherited"] is False
    # Fresh panel/store on the same disposable root; permissions are not inherited.
    panel = _panel(_memory(tmp_path / "memory.json"), config=config)
    client = panel.app.test_client()
    auth = _auth(panel)
    assert call("GET", base + "/task-state")["task_steps"][0]["status"] == "completed"
    reopened = call("POST", step + "/reopen", {"expected_revision": rev})
    assert reopened["saved"] and reopened["authorization_inherited"] is False
    rev = reopened["conversation"]["checkpoint_revision"]
    assert call("POST", step + "/execute", {"expected_revision": rev,
                "authorize_calculator": False, "authorize_record_completion": True}, 403)["success"] is False


def test_browser_workflow_wrapper_refuses_missing_credentials(tmp_path):
    import re
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable")
    panel = _panel(_memory(tmp_path / "memory.json"),
                   config={"contained_startup": True, "disposable_root": str(tmp_path)})
    html = panel.app.test_client().get("/").get_data(as_text=True)
    source = []
    for name in ("restrictedHeaders", "restrictedReady", "containedWorkflowFetch"):
        match = re.search(r"^        function " + name + r"\([^\n]*\) \{.*?^        \}",
                          html, flags=re.S | re.M)
        assert match, name
        source.append(match.group())
    # Every production fetch to either workflow family goes through the wrapper.
    assert not re.search(r"\bfetch\('/api/(?:conversations|composition)", html)
    assert len(re.findall(r"containedWorkflowFetch\('/api/(?:conversations|composition)", html)) == 30
    harness = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const requests = [];
const ctx = {CONTAINED_DASHBOARD: true, RESTRICTED_IDENTITY: 'dashboard-operator',
  RESTRICTED_TOKEN: '', fetch: (url, opts) => { requests.push({url,opts}); return Promise.resolve({ok:true}); }};
vm.runInNewContext(fs.readFileSync(0, 'utf8'), ctx);
async function check() {
    const route = '/api/conversations/conv_fixture/task-steps/step_fixture/execute';
    const reviewer = '/api/composition/browser-review';
    const body = JSON.stringify({authorize_calculator:true, authorize_record_completion:true, expected_revision:3});
    await assert.rejects(ctx.containedWorkflowFetch(route, {method:'POST',body}), /authentication/);
    await assert.rejects(ctx.containedWorkflowFetch(reviewer, {method:'POST',body}), /authentication/);
    assert.equal(requests.length, 0);
    ctx.RESTRICTED_TOKEN = 'synthetic-credential';
    ctx.CONTAINED_DASHBOARD = false;
    await assert.rejects(ctx.containedWorkflowFetch(route, {method:'POST',body}), /authentication/);
    await assert.rejects(ctx.containedWorkflowFetch(reviewer, {method:'POST',body}), /authentication/);
    assert.equal(requests.length, 0);
    ctx.CONTAINED_DASHBOARD = true;
    await ctx.containedWorkflowFetch(route, {method:'POST',body,headers:{'X-Elysia-Token':'untrusted'}});
    await ctx.containedWorkflowFetch('/api/conversations');
    await ctx.containedWorkflowFetch(reviewer, {method:'POST',body});
    assert.equal(requests.length, 3);
    for (const {opts} of requests) {
        assert.equal(opts.headers['X-Elysia-Identity'],'dashboard-operator');
        assert.equal(opts.headers['X-Elysia-Token'],'synthetic-credential');
    }
    assert.equal(requests[0].opts.body, body);
    assert.equal(requests[0].opts.method, 'POST');
    assert.equal(requests[1].opts.method, undefined);
}
check().catch(error => {console.error(error); process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", harness], input="\n".join(source), text=True,
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("script,helper", [
    ("authorized_task_execution", "_http"), ("conversation_continuity", "_http"),
    ("operator_task_control", "_http"), ("local_documents_search", "_http"),
    ("document_task_execution", "_http"), ("multi_tool_estimate", "_http"),
    ("task_step_completion", "_http"), ("dashboard_plan_progress", "http"),
    ("adaptive_replan", "_http"), ("comparable_outcome_learning", "_http"),
    ("extract_records", "_http"), ("general_capability_composition", "_http"),
    ("outcome_feedback", "_http"), ("structured_field_extraction", "_http"),
    ("windows_release_candidate_e2e", "http"),
])
def test_windows_acceptance_workflow_request_auth(monkeypatch, script, helper):
    import runpy
    import urllib.request
    from pathlib import Path
    filename = f"accept_{script}_windows.py" if script != "windows_release_candidate_e2e" else f"accept_{script}.py"
    scope = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / filename))
    seen = []
    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return b"{}"
    def offline(req, **kwargs):
        seen.append(req)
        return Response()
    monkeypatch.setattr(urllib.request, "urlopen", offline)
    for path in ("/api/conversations", CID, STEP + "/execute", "/api/composition/rank-capabilities",
                 "/api/composition/browser-review"):
        assert scope[helper]("POST", path, {"expected_revision": 1})[0] == 200
    assert scope[helper]("GET", "/api/ping")[0] == 200
    for req in seen[:-1]:
        assert req.get_header("X-elysia-identity") == "dashboard-operator"
        assert req.get_header("X-elysia-token") == scope["TOKEN"]
    assert seen[-1].get_header("X-elysia-token") is None
