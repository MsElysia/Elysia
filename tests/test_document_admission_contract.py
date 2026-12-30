"""Offline admission contract: execute the real route and gate AST with inert requests.

No Flask listener, real dashboard credentials, or model endpoint. The separate
Flask integration tests cover the complete application when dependencies exist.
"""
import ast
import hashlib
import hmac
import io
from pathlib import Path
import shutil
import subprocess
import sys
import types
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "project_guardian" / "ui_control_panel.py"
ROUTES = {
    "api_documents": ("GET", "POST"),
    "api_documents_preview": ("POST",),
    "api_documents_search": ("POST",),
    "api_local_documents_search": ("POST",),
}


class _Request:
    def __init__(self, peer, headers, method, payload=None, *, admitted=False, upload=None):
        self.remote_addr = peer
        self.headers = headers
        self.method = method
        self.payload = payload
        self.admitted = admitted
        self.upload = upload

    def get_json(self, **kwargs):
        if not self.admitted:
            raise AssertionError("denied request parsed JSON")
        return self.payload

    @property
    def files(self):
        if not self.admitted or self.upload is None:
            raise AssertionError("unexpected multipart access")
        return {"file": self.upload}

    @property
    def form(self):
        if not self.admitted:
            raise AssertionError("denied request parsed form")
        return types.SimpleNamespace(getlist=lambda name: [])


def _route_namespace():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    names = {"_normalize_loopback_addr", "_is_loopback_addr", "_restricted_routes_enabled",
             "_contained_startup_active", "_dashboard_operator_token_matches",
             "_dashboard_operator_auth_failure", "_contained_data_admission_failure",
             "document_request_gate", *ROUTES}
    nodes = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            node.decorator_list = []
            nodes.append(node)
    ns = {"Optional": __import__("typing").Optional, "hashlib": hashlib, "hmac": hmac,
          "_LOOPBACK_HOSTS": {"127.0.0.1", "localhost", "::1"},
          "_DASHBOARD_OPERATOR_IDENTITY": "dashboard-operator",
          "jsonify": lambda obj: obj}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), ns)
    methods = {name: ns[name] for name in names if name.startswith("_") and name not in
               {"_normalize_loopback_addr", "_is_loopback_addr"}}
    methods["_dashboard_operator_token"] = lambda self: "synthetic-token-only"
    methods["_runtime_memory_core"] = lambda self: (_ for _ in ()).throw(
        AssertionError("denied request accessed memory"))
    return ns, type("SyntheticPanel", (), methods)


class TestDocumentAdmissionContract(unittest.TestCase):
    def setUp(self):
        self.ns, panel_type = _route_namespace()
        self.panel = panel_type()
        self.ns["self"] = self.panel
        self.headers = {"X-Elysia-Identity": "dashboard-operator",
                        "X-Elysia-Token": "synthetic-token-only"}

    def _request(self, route, method, bind, peer, contained, headers, **kwargs):
        self.panel.host = bind
        self.panel.orchestrator = types.SimpleNamespace(config={"contained_startup": contained})
        self.ns["request"] = _Request(peer, headers, method, **kwargs)
        return self.ns[route]()

    def test_all_routes_deny_before_payload_or_import(self):
        cases = [
            ("0.0.0.0", "127.0.0.1", True, self.headers, 403),
            ("::", "::1", True, self.headers, 403),
            ("127.0.0.1", "192.0.2.7", True, self.headers, 403),
            ("127.0.0.1", "127.0.0.1", False, self.headers, 400),
            ("127.0.0.1", "127.0.0.1", True, {}, 401),
            ("127.0.0.1", "127.0.0.1", True, {**self.headers, "X-Elysia-Token": "wrong"}, 401),
            ("127.0.0.1", "127.0.0.1", True, {**self.headers, "X-Elysia-Identity": "wrong"}, 401),
        ]
        import builtins
        real_import = builtins.__import__
        def guard(name, *args, **kwargs):
            if name.startswith(("project_guardian.", "werkzeug")):
                raise AssertionError("denied request imported a protected dependency")
            return real_import(name, *args, **kwargs)
        with patch("builtins.__import__", side_effect=guard):
            for route, methods in ROUTES.items():
                for method in methods:
                    for bind, peer, contained, headers, expected in cases:
                        with self.subTest(route=route, method=method, bind=bind, peer=peer,
                                          contained=contained, expected=expected):
                            headers = {**headers, "X-Forwarded-For": "127.0.0.1", "X-Real-IP": "::1"}
                            body, code = self._request(route, method, bind, peer, contained, headers)
                            self.assertEqual(code, expected)
                            self.assertFalse(body["success"])

    def test_authenticated_local_search_still_requires_exact_request_grant(self):
        import builtins
        real_import = builtins.__import__
        def guard(name, *args, **kwargs):
            if name.startswith("project_guardian."):
                raise AssertionError("ungranted search imported a protected dependency")
            return real_import(name, *args, **kwargs)
        with patch("builtins.__import__", side_effect=guard):
            for grant in (None, False, 1, "true", [], {}):
                with self.subTest(grant=grant):
                    body, code = self._request("api_local_documents_search", "POST",
                        "127.0.0.1", "127.0.0.1", True, self.headers,
                        payload={"authorize_search": grant, "folder": "fixture", "query": "needle"},
                        admitted=True)
                    self.assertEqual(code, 403)
                    self.assertFalse(body["executed"])
                    self.assertFalse(body["authorization_inherited"])

    def test_shared_gate_positive_loopback(self):
        for address in ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"):
            self.panel.host = address
            self.panel.orchestrator = types.SimpleNamespace(config={"contained_startup": True})
            self.ns["request"] = _Request(address, self.headers, "GET")
            self.assertIsNone(self.ns["document_request_gate"]())

    def test_disposable_authorized_round_trip_and_refusal_restart(self):
        # Run actual document extraction, persistence, indexed and folder search.
        # Only unavailable framework exception and telemetry boundaries are inert.
        package = types.ModuleType("project_guardian")
        package.__path__ = [str(SOURCE.parent)]
        capability = types.ModuleType("project_guardian.capability_awareness")
        events = []
        capability.record_capability_success = lambda *a, **k: events.append("success")
        capability.record_capability_failure = lambda *a, **k: events.append("failure")
        exceptions = types.ModuleType("werkzeug.exceptions")
        exceptions.RequestEntityTooLarge = type("RequestEntityTooLarge", (Exception,), {})
        import builtins
        real_import = builtins.__import__
        def guard(name, *a, **k):
            if name.startswith("pilot"):
                raise ImportError("no installed pilot identity access in fixture")
            if name == "project_guardian.local_memory_chat":
                raise AssertionError("unexpected model dependency")
            return real_import(name, *a, **k)
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {
            "project_guardian": package,
            "project_guardian.capability_awareness": capability,
            "werkzeug.exceptions": exceptions,
        }), patch("builtins.__import__", side_effect=guard):
            from project_guardian.memory import MemoryCore
            from project_guardian.document_ingestion import DocumentLibrary
            root = Path(temp)
            memory_path = root / "memory.json"
            def memory():
                return MemoryCore(filepath=str(memory_path), enable_timeline_logging=False,
                                  enable_vector_search=False)
            owner = memory()
            self.panel._runtime_memory_core = lambda: owner
            fact = b"The fictional Lumenport compass is stored in the observatory."
            def upload():
                return types.SimpleNamespace(filename="compass.txt", stream=io.BytesIO(fact))
            def call(route, method="POST", headers=None, bind="127.0.0.1", **kwargs):
                return self._request(route, method, bind, "127.0.0.1", True,
                                     self.headers if headers is None else headers, **kwargs)
            preview = call("api_documents_preview", admitted=True, upload=upload())
            self.assertTrue(preview["success"])
            saved = call("api_documents", admitted=True, upload=upload())
            self.assertTrue(saved["success"])
            receipt = saved["document"]
            self.assertEqual(receipt["status"], "completed")
            listed = call("api_documents", method="GET", admitted=True)
            self.assertEqual(listed["documents"][0]["source_id"], receipt["source_id"])
            hits = call("api_documents_search", admitted=True, payload={"query": "Lumenport compass"})
            self.assertEqual(hits["matches"][0]["source_id"], receipt["source_id"])
            folder = root / "selected"
            folder.mkdir()
            (folder / "compass.txt").write_bytes(fact)
            data = {"query": "Lumenport", "folder": str(folder), "authorize_search": True}
            result = call("api_local_documents_search", admitted=True, payload=data)
            self.assertTrue(result["success"])
            self.assertGreater(result["match_count"], 0)
            self.assertFalse(result["authorization_inherited"])
            before = memory_path.read_bytes()
            source_bytes = (DocumentLibrary(owner).root / receipt["managed_copy"]).read_bytes()
            for route, methods in ROUTES.items():
                for method in methods:
                    _, code = call(route, method, headers={})
                    self.assertEqual(code, 401)
                    _, code = call(route, method, bind="0.0.0.0")
                    self.assertEqual(code, 403)
            denied, code = call("api_local_documents_search", admitted=True,
                                payload={**data, "authorize_search": False})
            self.assertEqual(code, 403)
            self.assertFalse(denied["executed"])
            self.assertEqual(events, ["success"])
            self.assertEqual(memory_path.read_bytes(), before)
            owner = memory()
            self.assertEqual(DocumentLibrary(owner).receipts()[0]["source_id"], receipt["source_id"])
            self.assertEqual((DocumentLibrary(owner).root / receipt["managed_copy"]).read_bytes(), source_bytes)
            self.assertEqual(memory_path.read_bytes(), before)
            retry = call("api_documents_search", admitted=True, payload={"query": "Lumenport compass"})
            self.assertEqual(retry["matches"][0]["source_id"], receipt["source_id"])
            _, code = call("api_local_documents_search", admitted=True, payload={**data, "authorize_search": None})
            self.assertEqual(code, 403)
            self.assertEqual((folder / "compass.txt").read_bytes(), fact)

    def test_windows_acceptance_http_helpers_keep_separate_folder_grant(self):
        # Exercise both real _http helpers through an inert HTTP adapter that
        # executes the actual server route AST. Neither starts a native runtime.
        import importlib.util
        import json
        import urllib.error
        import urllib.parse
        import urllib.request
        package = types.ModuleType("project_guardian")
        package.__path__ = [str(SOURCE.parent)]
        capability = types.ModuleType("project_guardian.capability_awareness")
        events = []
        capability.record_capability_success = lambda *a, **k: events.append("success")
        capability.record_capability_failure = lambda *a, **k: events.append("failure")

        class Response(io.BytesIO):
            status = 200

        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {
                "project_guardian": package,
                "project_guardian.capability_awareness": capability,
        }):
            folder = Path(temp) / "selected"
            folder.mkdir()
            fixture = folder / "needle.txt"
            fixture.write_text("Synthetic needle in a compass.", encoding="utf-8")
            payload = {"folder": str(folder), "query": "needle", "answer_with_local_model": False}
            for script in ("accept_local_documents_search_windows", "accept_document_task_execution_windows"):
                with self.subTest(script=script):
                    path = SOURCE.parents[1] / "scripts" / (script + ".py")
                    spec = importlib.util.spec_from_file_location(script, path)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    module.TOKEN = self.headers["X-Elysia-Token"]
                    calls = []

                    def urlopen(req, *, timeout):
                        parts = urllib.parse.urlsplit(req.full_url)
                        self.assertEqual(parts.hostname, "127.0.0.1")
                        self.assertEqual(parts.port, module.PORT)
                        normalized = {k.lower(): v for k, v in req.header_items()}
                        headers = {k: normalized[k.lower()] for k in self.headers if k.lower() in normalized}
                        data = json.loads(req.data) if req.data is not None else None
                        calls.append((parts.path, headers, data))
                        if parts.path != "/api/local-documents/search":
                            return Response(b'{}')
                        result = self._request("api_local_documents_search", req.method,
                            "127.0.0.1", "127.0.0.1", True, headers,
                            payload=data, admitted=True)
                        body, status = result if isinstance(result, tuple) else (result, 200)
                        raw = json.dumps(body).encode("utf-8")
                        if status >= 400:
                            raise urllib.error.HTTPError(req.full_url, status, "synthetic", {}, io.BytesIO(raw))
                        return Response(raw)

                    with patch.object(urllib.request, "urlopen", side_effect=urlopen):
                        for grant in (False, 1, "true"):
                            code, denied = module._http("POST", "/api/local-documents/search",
                                                       {**payload, "authorize_search": grant})
                            self.assertEqual(code, 403)
                            self.assertFalse(denied["executed"])
                            self.assertFalse(denied["authorization_inherited"])
                        code, accepted = module._http("POST", "/api/local-documents/search",
                                                     {**payload, "authorize_search": True})
                        self.assertEqual(code, 200)
                        self.assertTrue(accepted["executed"])
                        self.assertGreater(accepted["match_count"], 0)
                        self.assertTrue(accepted["receipt"]["verified"])
                        code, denied = module._http("POST", "/api/local-documents/search", payload)
                        self.assertEqual(code, 403)
                        self.assertFalse(denied["authorization_inherited"])
                        module._http("GET", "/api/ping")
                        module._http("POST", "/api/local-documents/search-extra", payload)
                    self.assertEqual([headers for _, headers, _ in calls[:5]], [self.headers] * 5)
                    self.assertEqual([entry[1] for entry in calls[5:]], [{}, {}])
                    self.assertEqual(calls[4][2], payload)
            self.assertEqual(events, ["success", "success"])
            self.assertEqual(fixture.read_text(encoding="utf-8"), "Synthetic needle in a compass.")

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    def test_browser_local_search_headers_and_one_shot_grant(self):
        source = SOURCE.read_text(encoding="utf-8")
        start = source.index("window.runLocalDocumentsSearch = function()")
        end = source.index("window.refreshWalletAccounts = function()", start)
        browser = source[start:end]
        start = source.index("window.clearChatToolGrants = function()")
        end = source.index("window.sendLocalModelChat = function()", start)
        browser += source[start:end]
        start = source.index("function restrictedHeaders()")
        end = source.index("function restrictedReady()", start)
        browser += source[start:end]
        harness = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs'); const vm = require('node:vm');
const window = {};
// Model the native details.open boolean and summary's default toggle action.
function eventTarget(properties = {}) {
  const listeners = {};
  return Object.assign(properties, {
    addEventListener:(name, fn)=>{(listeners[name] ||= []).push(fn);},
    dispatch:name=>{for (const fn of listeners[name] || []) fn();}
  });
}
const details = eventTarget({open:false});
const summary = eventTarget();
function toggleTools() {
  summary.dispatch('click');
  details.open = !details.open;
  details.dispatch('toggle');
}
const fields = {'api-chat-message': {value:'needle'}, 'api-chat-result': {},
  'chat-optional-tools': details, 'chat-optional-tools-summary': summary,
  'allow-labor-calculator': {checked:true}, 'allow-documents-search': {checked:true},
  'documents-search-folder': {value:'fixture'}};
const grant = fields['allow-documents-search'];
const labor = fields['allow-labor-calculator'];
const result = fields['api-chat-result'];
const sent = [];
vm.runInNewContext(fs.readFileSync(0,'utf8'), {window,
  document:{getElementById:id=>fields[id]}, RESTRICTED_IDENTITY:'dashboard-operator',
  RESTRICTED_TOKEN:'synthetic-token-only',
  fetch:(url,opt)=>{sent.push({url,opt}); return Promise.reject(new Error('synthetic failure'));}});
(async()=>{
window.bindChatToolDisclosure();
assert.equal(grant.checked,false);
assert.equal(labor.checked,false);
grant.checked = labor.checked = true;
window.runLocalDocumentsSearch();
assert.equal(sent.length,0);
assert.match(result.textContent,/Open Optional tools/);
assert.equal(grant.checked,false);
assert.equal(labor.checked,false);
toggleTools();
assert.equal(details.open,true);
window.runLocalDocumentsSearch();
assert.equal(sent.length,0);
assert.match(result.textContent,/Authorize local.documents.search/);

// A missing disclosure fails closed even if stale checkboxes are checked.
delete fields['chat-optional-tools'];
grant.checked = labor.checked = true;
window.runLocalDocumentsSearch();
assert.equal(sent.length,0);
assert.match(result.textContent,/Open Optional tools/);
assert.equal(grant.checked,false);
assert.equal(labor.checked,false);
fields['chat-optional-tools'] = details;

// A close and explicit reopen revoke a grant before a new search.
grant.checked = labor.checked = true;
toggleTools();
assert.equal(details.open,false);
assert.equal(grant.checked,false);
assert.equal(labor.checked,false);
toggleTools();
window.runLocalDocumentsSearch();
assert.equal(sent.length,0);
assert.match(result.textContent,/Authorize local.documents.search/);

// A fresh explicit grant permits exactly one synthetic request.
grant.checked = true;
window.runLocalDocumentsSearch();
assert.equal(sent.length,1);
assert.equal(sent[0].url,'/api/local-documents/search');
assert.equal(sent[0].opt.headers['X-Elysia-Identity'],'dashboard-operator');
assert.equal(sent[0].opt.headers['X-Elysia-Token'],'synthetic-token-only');
assert.equal(JSON.parse(sent[0].opt.body).authorize_search,true);
assert.equal(grant.checked,false);
assert.equal(window._chatPending,true);
await new Promise(setImmediate);
assert.equal(window._chatPending,false);
assert.match(result.textContent,/Error:.*synthetic failure/);
window.runLocalDocumentsSearch();
assert.equal(sent.length,1);
assert.match(result.textContent,/Authorize local.documents.search/);
assert.equal(grant.checked,false);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        result = subprocess.run([shutil.which("node"), "-e", harness], input=browser,
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
