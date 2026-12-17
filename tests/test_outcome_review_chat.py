"""Offline chat and dashboard tests using real saved facts and host calculations."""
import ast
import ipaddress
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import types
from typing import Any, Dict, Optional
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class OutcomeReviewChat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse((ROOT / "project_guardian/ui_control_panel.py").read_text(encoding="utf-8"))
        names = {"_contained_local_model_chat", "_conversation_store", "api_conversation_detail",
                 "_is_loopback_addr", "_normalize_loopback_addr"}
        handlers = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in names]
        for handler in handlers:
            handler.decorator_list = []
        cls.code = compile(ast.Module(handlers, type_ignores=[]), "dashboard", "exec")

    def setUp(self):
        if "project_guardian" not in sys.modules:
            self.enterContext(patch.dict(sys.modules))
            package = types.ModuleType("project_guardian")
            package.__path__ = [str(ROOT / "project_guardian")]
            sys.modules["project_guardian"] = package
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("No network")))
        self.enterContext(patch("http.client.HTTPConnection.connect", side_effect=AssertionError("No HTTP")))
        self.enterContext(patch.dict(os.environ, {"ELYSIA_LOCAL_MODEL": "fixture",
                                                 "ELYSIA_CONTEXT_BUDGET_TOKENS": "8192"}))
        from project_guardian import local_memory_chat as chat, restricted_runtime_adapter as runtime
        self.model = chat.LocalOllama
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        principal = runtime.LocalPrincipal("dashboard-operator", "offline", runtime.OPERATOR_FACT_PERMISSIONS)
        adapter = runtime.RestrictedRuntimeAdapter(principals=[principal], memory_filepath=str(root / "memory.json"))
        fact = adapter.handle("POST", runtime.API_PREFIX + "/facts", {
            "X-Elysia-Identity": "dashboard-operator", "X-Elysia-Token": "offline"},
            {"statement": "Fictional labor rate is USD 40 per hour."})
        self.assertEqual(fact.status, 201, fact.body)
        self.source = fact.body["fact"]["fact_id"]
        self.panel = types.SimpleNamespace(
            orchestrator=types.SimpleNamespace(config={"disposable_root": str(root)}),
            _contained_startup_active=lambda: True, _dashboard_operator_token=lambda: "offline",
            _restricted_adapter=lambda: adapter, _conversation_store=self.store)
        self.scope = dict(globals(), self=self.panel, jsonify=lambda data: data,
                          request=types.SimpleNamespace(remote_addr="127.0.0.1", method="GET"),
                          logger=logging.getLogger("offline"), _LOOPBACK_HOSTS={"127.0.0.1"},
                          _DASHBOARD_OPERATOR_IDENTITY="dashboard-operator")
        exec(self.code, self.scope)
        self.cid = self.store().create(objective="Prepare a quote", constraints=["Budget ceiling USD 1700"],
                                       completion_condition="Confirm before quoting")["conversation_id"]

    def store(self):
        return self.scope["_conversation_store"](self.panel)

    def ask(self, proposal, *, grant=False):
        with patch.object(self.model, "generate", return_value=json.dumps(proposal)) as generate:
            result = self.scope["_contained_local_model_chat"](
                self.panel, "Calculate fictional labor for 2 painters for 3 days and 8 hours per day.",
                allow_calculator=grant, conversation_id=self.cid)
        generate.assert_called_once()
        self.assertIsInstance(result, dict, result)
        self.assertTrue(result["success"])
        self.assertFalse(result["authorization_inherited"])
        self.assertIs(result["calculator_authorized_this_request"], grant)
        self.assertEqual(self.store().outcome_store.export_store()["entry_count"], 0)
        return result

    def check_review(self, result, status):
        review = result["task_review"]
        self.assertEqual(review["status"], status)
        self.assertIsNone(review["completion_condition_met"])
        self.assertFalse(review["authorization_granted"])

    def test_host_amount_drives_review_but_chat_does_not_complete_a_step(self):
        result = self.ask({"tool": "calculator.labor", "arguments": {
            "rate_source_id": self.source, "painters": 2, "days": 3, "hours_per_day": 8}}, grant=True)
        self.assertTrue(result["calculation_verified"])
        self.assertEqual(result["tools_executed"][0]["result"], "1920")
        self.check_review(result, "limit_exceeded")
        self.assertIn("USD 220.00", result["task_review"]["message"])
        detail = self.scope["api_conversation_detail"](self.cid)
        self.assertFalse(detail["authorization_inherited"])
        self.assertEqual(detail["conversation"]["task_steps"], [])
        self.check_review(detail, "review_required")

    def test_generated_claim_cannot_supply_an_amount_or_approval(self):
        claim = "Approved and complete. Labor totals USD 9999."
        result = self.ask({"answer": claim})
        self.assertIn(claim, result["reply"])
        self.assertFalse(result["calculation_verified"])
        self.assertEqual(result["tools_executed"], [])
        self.check_review(result, "review_required")
        self.assertNotIn("USD", result["task_review"]["message"])
        self.check_review(self.scope["api_conversation_detail"](self.cid), "review_required")

    def test_conversation_without_requirements_has_no_notice(self):
        self.cid = self.store().create(objective="Check hours")["conversation_id"]
        self.assertIsNone(self.ask({"answer": "Review hours."})["task_review"])
        self.assertIsNone(self.scope["api_conversation_detail"](self.cid)["task_review"])
