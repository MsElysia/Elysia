"""Dashboard Apply -> stored task -> ordered local search. All files are disposable."""
import ast
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SEARCH = "local.documents.search"


class ApplyRoute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = (ROOT / "project_guardian/ui_control_panel.py").read_text(encoding="utf-8")
        names = {"api_conversation_task_state", "api_conversation_detail", "api_bind_task_step",
                 "api_execute_task_step", "api_reopen_task_step"}
        handlers = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name in names]
        for h in handlers:
            h.decorator_list = []
        cls.code = compile(ast.Module(handlers, type_ignores=[]), "dashboard", "exec")

    def setUp(self):
        if "project_guardian" not in sys.modules:
            package = types.ModuleType("project_guardian")
            package.__path__ = [str(ROOT / "project_guardian")]
            self.enterContext(patch.dict(sys.modules, project_guardian=package))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        from project_guardian.conversation_continuity import ConversationStore
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = lambda: ConversationStore(self.root / "tasks")
        self.cid = self.store().create(objective="Prepare an exhibition")["conversation_id"]
        self.request = types.SimpleNamespace(remote_addr="127.0.0.1")
        host = types.SimpleNamespace(_contained_startup_active=lambda: True, _conversation_store=self.store)
        self.scope = dict(request=self.request, self=host, jsonify=lambda value: value,
                          _is_loopback_addr=lambda addr: addr == "127.0.0.1")
        exec(self.code, self.scope)

    def call(self, action, *args, status=200, **body):
        self.request.method = "GET" if action == "conversation_detail" else "POST"
        body.setdefault("expected_revision", self.store().get(self.cid)["checkpoint_revision"])
        self.request.get_json = lambda silent: dict(body)
        result = self.scope["api_" + action](self.cid, *args)
        response, code = result if isinstance(result, tuple) else (result, 200)
        self.assertEqual(code, status, response.get("error"))
        self.assertEqual(response["success"], status == 200)
        return response

    @unittest.skipUnless(shutil.which("node"), "requires Node to extract the dashboard POST")
    def test_exhibition_search_sequence(self):
        payload = json.loads(subprocess.check_output(
            [shutil.which("node"), str(ROOT / "tests/test_plan_application.js"), "--payload"],
            text=True, timeout=15))
        applied = self.call("conversation_task_state", **payload)
        self.assertFalse(applied["authorization_inherited"])
        first, last = [s["step_id"] for s in applied["conversation"]["task_steps"]]
        docs = self.root / "docs"
        docs.mkdir()
        for sid, phrase in ((first, "Gallery agreement"), (last, "Installer confirmation")):
            filename = sid + ".txt"
            (docs / filename).write_text(phrase + " received.", encoding="utf-8")
            self.call("bind_task_step", sid, capability=SEARCH, arguments={
                "query": phrase, "expected_relative_path": filename, "min_matches": 1})
        granted = dict(authorize_record_completion=True, authorize_documents_search=True,
                       documents_folder=str(docs))
        self.assertEqual(self.call("conversation_detail")["blocked_plan_steps"], [last])
        before = self.store().get(self.cid)
        self.call("execute_task_step", last, status=400, **granted)
        self.assertEqual(self.store().get(self.cid), before)
        self.assertTrue(self.call("execute_task_step", first, **granted)["verified"])
        self.assertEqual(self.call("conversation_detail")["blocked_plan_steps"], [])
        self.call("execute_task_step", last, status=403, authorize_record_completion=True)
        self.assertTrue(self.call("execute_task_step", last, **granted)["verified"])
        self.call("reopen_task_step", first)
        detail = self.call("conversation_detail")
        self.assertEqual(detail["blocked_plan_steps"], [last])
        self.assertEqual(detail["conversation"]["outstanding_steps"], payload["outstanding_steps"])
        self.assertTrue(detail["conversation"]["task_steps"][1]["result_reference"]["stale"])
        self.assertNotIn(str(docs), json.dumps(detail["conversation"]))

    def test_invalid_plan_and_changed_labels_cannot_fall_back_to_plain_text(self):
        a, b = ({"capability": SEARCH, "expected_outcome": name} for name in ["Find", "Check"])
        labels = [SEARCH + ": Find", SEARCH + ": Check"]
        before = self.store().get(self.cid)
        for edges in (None, {}, 0, [False], [0.0], [0, 0], [1], [-1], [7], [0] * 9):
            with self.subTest(edges=edges):
                self.call("conversation_task_state", status=400, outstanding_steps=labels,
                          validated_steps=[a, dict(b, depends_on=edges)])
        self.call("conversation_task_state", status=400, validated_steps=None, outstanding_steps=labels)
        self.call("conversation_task_state", status=400, validated_steps=[a, b], outstanding_steps=labels[::-1])
        self.assertEqual(self.store().get(self.cid), before)

    def test_replacement_does_not_inherit_old_binding_or_client_authority(self):
        planned = [{"capability": SEARCH, "expected_outcome": "Agreement", "step_id": "step_aaaaaaaaaaaa",
                    "authorization_granted": True, "arguments": {"query": "wrong"},
                    "status": "completed", "verification_status": "verified"}]
        first = self.call("conversation_task_state", validated_steps=planned)["conversation"]["task_steps"][0]
        self.call("bind_task_step", first["step_id"], capability=SEARCH, arguments={"query": "gallery"})
        new = self.call("conversation_task_state", validated_steps=planned)["conversation"]["task_steps"][0]
        self.assertNotIn(new["step_id"], {first["step_id"], planned[0]["step_id"]})
        self.assertIsNone(new["arguments"])
        self.assertEqual(new["status"], "pending")
        self.assertNotIn("authorization_granted", new)
        self.assertEqual(new["verification_status"], "none")


if __name__ == "__main__":
    unittest.main()
