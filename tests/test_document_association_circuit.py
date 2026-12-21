"""Real embedded queue form -> extracted import routes -> durable reopened chat.

DOM, HTTP envelope and Ollama wire are synthetic; importer and stored data are real.
"""
import ast
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import types
import unittest
from unittest.mock import patch
import test_structured_memory_answer as fixtures

ROOT = Path(__file__).resolve().parents[1]
RAW = b"Vendor selected recycled cork insulation."
NAME = "decision.txt"
FIELD = "approved_document_association_v1"
HEADERS = {"X-Elysia-Identity": "dashboard-operator", "X-Elysia-Token": "offline"}
LOOKUP = "Which thermal barrier did we decide on?"

class AssociationCircuit(unittest.TestCase):
    setUpClass = classmethod(fixtures.StructuredMemoryAnswerChat.setUpClass.__func__)
    store = fixtures.StructuredMemoryAnswerChat.store
    other = fixtures.StructuredMemoryAnswerChat.other

    def setUp(self):
        fixtures.StructuredMemoryAnswerChat.setUp(self)
        paths = {"document_request_gate", "api_documents", "api_documents_preview",
                 "_contained_data_admission_failure", "_restricted_routes_enabled",
                 "_dashboard_operator_auth_failure", "_dashboard_operator_token_matches"}
        nodes = [n for n in ast.walk(ast.parse((ROOT / "project_guardian/ui_control_panel.py").read_text()))
                 if isinstance(n, ast.FunctionDef) and n.name in paths]
        for n in nodes:
            n.decorator_list = []
        self.scope.update(self=self.panel, hashlib=hashlib, hmac=hmac)
        exec(compile(ast.Module(nodes, type_ignores=[]), "exact document routes", "exec"), self.scope)
        self.panel._runtime_memory_core = lambda: self.adapter.memory
        self.panel.host = "127.0.0.1"
        self.panel._restricted_routes_enabled = types.MethodType(self.scope["_restricted_routes_enabled"], self.panel)
        self.panel._contained_data_admission_failure = types.MethodType(
            self.scope["_contained_data_admission_failure"], self.panel)
        self.panel._dashboard_operator_auth_failure = lambda: self.scope["_dashboard_operator_auth_failure"](self.panel)
        self.panel._dashboard_operator_token_matches = lambda a,b: self.scope["_dashboard_operator_token_matches"](self.panel,a,b)
        # HTTP exception class only: no Flask/Werkzeug installed in this runner.
        try:
            import werkzeug.exceptions
        except ImportError:
            werkzeug = types.ModuleType("werkzeug")
            exceptions = types.ModuleType("werkzeug.exceptions")
            exceptions.RequestEntityTooLarge = type("RequestEntityTooLarge", (Exception,), {})
            werkzeug.exceptions = exceptions
            self.enterContext(patch.dict(sys.modules, {"werkzeug":werkzeug,"werkzeug.exceptions":exceptions}))

    def route(self, name, approvals=(), *, headers=HEADERS, raw=RAW, remote="127.0.0.1", reviewed=()):
        self.scope["request"] = types.SimpleNamespace(
            remote_addr=remote, method="POST", headers=headers,
            files={"file":types.SimpleNamespace(filename=NAME,stream=io.BytesIO(raw))},
            form=types.SimpleNamespace(getlist=lambda key:list(approvals) if key==FIELD else list(reviewed) if key=="preview_sha256" else []))
        return self.scope[name]()

    def preview(self):
        r = self.route("api_documents_preview")
        self.assertTrue(r["success"],r)
        return r["preview"]

    def form(self, preview):
        output = subprocess.check_output(["node","tests/test_document_association_ui.js","--emit"],
            cwd=ROOT,input=json.dumps({NAME:preview}),text=True)
        calls=json.loads(output)
        self.assertEqual(len(calls),1,calls)
        call=calls[0]
        self.assertEqual(call["file"]["name"],NAME)
        self.assertEqual(call["file"]["text"].encode(),RAW)
        return call

    def ask(self, model, question, source, expected):
        self.adapter=self.other()
        self.cid=self.store().create()["conversation_id"]
        self.scope["request"]=types.SimpleNamespace(remote_addr="127.0.0.1")
        before=Path(self.adapter.memory.filepath).read_bytes()
        captured=[]
        def wire(method,path,payload=None):
            if path=="/api/tags": return {"models":[{"name":model}]}
            if path=="/api/show":
                self.assertEqual(payload["model"],model)
                return {"model_info":{"general.architecture":"fixture"}}
            if path=="/api/chat":
                self.assertEqual(payload["model"],model)
                bundle=json.loads(payload["messages"][1]["content"])["context_bundle"]
                captured.append(bundle)
                evidence=bundle["evidence"]
                proposal=({"answer":RAW.decode(),"citations":[{"source_id":source,"revision":1}]}
                          if evidence else {"answer":"No matching evidence."})
                return {"done":True,"model":model,"message":{"content":json.dumps(proposal)}}
            raise AssertionError((method,path))
        with patch.dict(os.environ,ELYSIA_LOCAL_MODEL=model),patch.object(self.model,"_request",side_effect=wire):
            response=self.scope["_contained_local_model_chat"](self.panel,question,operator_headers={"X-Elysia-Identity":"dashboard-operator", "X-Elysia-Token":self.panel._dashboard_operator_token()},allow_calculator=False,conversation_id=self.cid)
        self.assertTrue(response["success"],response)
        self.assertEqual(len(captured),1)
        self.assertEqual(response["evidence_supplied"],captured[0]["evidence"])
        self.assertEqual(Path(self.adapter.memory.filepath).read_bytes(),before)
        self.assertFalse(response["memory_written"]);self.assertFalse(response["tools_executed"])
        saved=self.store().get(self.cid)["messages"][-1]
        self.assertEqual(saved["content"],response["reply"])
        if expected:
            self.assertEqual([r["source_id"] for r in response["evidence_supplied"]],[source])
            self.assertEqual(response["answer_sources"][0]["source_id"],source)
            self.assertEqual(saved["source_references"][0]["revision"],"1")
            self.assertEqual(saved["source_references"][0]["chunk_id"],response["evidence_supplied"][0]["chunk_id"])
            if question==LOOKUP:
                row=response["evidence_supplied"][0]
                self.assertEqual(row["matched_tokens"],[])
                self.assertEqual(row["recall_reasons"][0]["matched_alias"],"thermal barrier")
        else:
            self.assertFalse(response["evidence_supplied"]);self.assertFalse(response["answer_sources"])
        return response

    def test_form_to_authenticated_import_and_reopened_recall(self):
        preview=self.preview()
        call=self.form(preview)
        approvals=[call["approval"]] if call["approval"] else []
        imported=self.route("api_documents",approvals,headers=call["headers"],reviewed=[call["preview_sha256"]])
        self.assertTrue(imported["success"],imported)
        source=preview["source_id"]
        self.assertEqual(imported["document"]["source_id"],source)
        self.ask("llama3.2:3b","What recycled cork insulation did the vendor select?",source,True)
        for model in ("llama3.2:3b","qwen3:4b"):
            self.ask(model,LOOKUP,source,True)
        self.assertEqual(imported["document"][FIELD]["raw_sha256"],preview["sha256"])
        self.assertFalse(self.preview()["association_available"])

    def test_validation_auth_dedupe_and_untagged(self):
        from project_guardian.document_ingestion import DocumentLibrary
        preview=self.preview()
        approved={"preview_sha256":preview["sha256"],"links":[{"concept":"#insulation_choice","aliases":["thermal barrier"],"state":"selected_existing"}]}
        good=json.dumps(approved)
        wrong=json.dumps(dict(approved,preview_sha256="0"*64))
        pending=json.dumps(dict(approved,links=[dict(approved["links"][0],state="candidate_proposed")]))
        for payload, opts, code in [([wrong],{},400),([pending],{},400),([good,good],{},400),
                                   ([good],{"headers":{}},401),([good],{"remote":"192.0.2.1"},403),
                                   ([good],{"raw":RAW+b" changed"},400)]:
            result,status=self.route("api_documents",payload,**opts)
            self.assertEqual(status,code,result)
            self.assertFalse(result["success"])
            self.assertEqual(DocumentLibrary(self.adapter.memory).receipts(),[])
        imported=self.route("api_documents")
        self.assertTrue(imported["success"])
        self.assertNotIn(FIELD,imported["document"])
        self.ask("llama3.2:3b",LOOKUP,preview["source_id"],False)
        result,status=self.route("api_documents",[good])
        self.assertEqual(status,400)
        self.assertIn("cannot be retagged",result["error"])
        self.assertFalse(self.preview()["association_available"])

    def test_interrupted_import_never_retagged(self):
        from project_guardian.document_ingestion import DocumentLibrary, ImportFailure
        preview=self.preview()
        approved=json.dumps({"preview_sha256":preview["sha256"],"links":[
            {"concept":"insulation_choice","aliases":["thermal barrier"],"state":"selected_existing"}]})
        with patch.object(DocumentLibrary,"_run_extract_worker",side_effect=ImportFailure("synthetic extraction interruption")):
            result,status=self.route("api_documents")
        self.assertEqual(status,400)
        self.assertFalse(result["success"])
        self.adapter=self.other()
        retry_preview=self.preview()
        self.assertFalse(retry_preview["association_available"])
        self.assertFalse(retry_preview["already_imported"])
        result,status=self.route("api_documents",[approved])
        self.assertEqual(status,400)
        self.assertIn("cannot be retagged",result["error"])
        call=self.form(retry_preview)
        self.assertIsNone(call["approval"])
        result=self.route("api_documents")
        self.assertTrue(result["success"])
        self.assertNotIn(FIELD,result["document"])


def test_navigation_reapproval_payload_reaches_real_flask_import(tmp_path):
    """Actual navigation JS output -> authenticated Flask route, disposable data."""
    from test_control_panel_restricted_runtime import _auth, _memory, _panel
    from project_guardian.document_ingestion import DocumentLibrary
    path = tmp_path / "memory.json"
    panel = _panel(_memory(path), config={"contained_startup": True})
    client = panel.app.test_client()
    headers = _auth(panel)
    before = path.read_bytes() if path.exists() else None
    preview = client.post("/api/documents/preview", headers=headers,
                          data={"file": (io.BytesIO(RAW), NAME)})
    assert preview.status_code == 200, preview.get_json()
    p = preview.get_json()["preview"]
    output = subprocess.check_output(
        ["node", "tests/test_document_association_ui.js", "--emit-navigation"],
        cwd=ROOT, input=json.dumps({NAME: p}), text=True)
    result = json.loads(output)
    assert result["pendingCalls"] == result["settledCalls"] == 0
    assert len(result["calls"]) == 1
    call = result["calls"][0]
    assert call["file"]["text"].encode() == RAW
    assert call["file"]["name"] == NAME
    approval = json.loads(call["approval"])
    assert approval["preview_sha256"] == p["sha256"]
    assert approval["links"] == [{"concept": "#insulation_choice",
                                  "aliases": ["thermal barrier"],
                                  "state": "selected_existing"}]
    assert (path.read_bytes() if path.exists() else None) == before
    library = DocumentLibrary(panel._runtime_memory_core())
    assert library.receipts() == []
    uploaded = client.post("/api/documents", headers=headers,
                           data={"file": (io.BytesIO(RAW), NAME), FIELD: call["approval"], "preview_sha256": call["preview_sha256"]})
    assert uploaded.status_code == 200, uploaded.get_json()
    receipt = uploaded.get_json()["document"]
    assert receipt["source_id"] == p["source_id"]
    assert receipt[FIELD]["raw_sha256"] == p["sha256"]
    assert len(library.receipts()) == 1
