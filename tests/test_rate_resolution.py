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


class RateResolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse((ROOT / "project_guardian/ui_control_panel.py").read_text(encoding="utf-8"))
        names = {"_contained_local_model_chat", "_conversation_store",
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
        self.chat, self.runtime = chat, runtime
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        principal = runtime.LocalPrincipal("dashboard-operator", "offline", runtime.OPERATOR_FACT_PERMISSIONS)
        self.adapter = adapter = runtime.RestrictedRuntimeAdapter(
            principals=[principal], memory_filepath=str(root / "memory.json"))
        self.panel = types.SimpleNamespace(
            orchestrator=types.SimpleNamespace(config={"disposable_root": str(root)}),
            _contained_startup_active=lambda: True, _dashboard_operator_token=lambda: "offline",
            _restricted_adapter=lambda: adapter, _conversation_store=self.store)
        self.scope = dict(globals(), self=self.panel, jsonify=lambda data: data,
                          request=types.SimpleNamespace(remote_addr="127.0.0.1", method="GET"),
                          logger=logging.getLogger("offline"), _LOOPBACK_HOSTS={"127.0.0.1"},
                          _DASHBOARD_OPERATOR_IDENTITY="dashboard-operator")
        exec(self.code, self.scope)
        self.cid = self.store().create(objective="Estimate a job")["conversation_id"]

    def store(self):
        return self.scope["_conversation_store"](self.panel)

    def save(self, rate, project=None, *, tagged=True, prior=None, prefix="Fictional labor"):
        r = self.runtime
        body = {"statement": f"{prefix} rate is USD {rate} per hour."}
        if tagged:
            body[r.SEMANTIC_LINKS_FIELD] = [{
                "concept": "#crew_cost", "aliases": ["atlas crew"], "state": "selected_existing",
                **({"project_id": project} if project else {}),
            }]
        route = r.API_PREFIX + "/facts" + ("/" + prior + "/corrections" if prior else "")
        result = self.adapter.handle("POST", route, {"X-Elysia-Identity": "dashboard-operator",
                                                     "X-Elysia-Token": "offline"}, body)
        self.assertEqual(result.status, 200 if prior else 201, result.body)
        return result.body["fact"]["fact_id"]

    query = "Calculate Atlas crew labor for 2 painters for 3 days and 8 hours per day"

    def ask(self, source, suffix="", *, grant=True, during=None, query=None):
        def propose(messages, **kwargs):
            if during:
                during()
            return json.dumps({"tool": "calculator.labor", "arguments": {
                "rate_source_id": source, "painters": 2, "days": 3, "hours_per_day": 8}})

        with patch.object(self.chat.LocalOllama, "generate", side_effect=propose) as generate, \
                patch.object(self.chat, "calculate_local", wraps=self.chat.calculate_local) as calc:
            result = self.scope["_contained_local_model_chat"](
                self.panel, (query or self.query) + suffix, allow_calculator=grant, conversation_id=self.cid)
        self.generated, self.calculated = generate.call_count, calc.call_count
        return result

    def check_blocked(self, result):
        self.assertEqual(self.calculated, 0)
        self.assertIsInstance(result, dict, result)
        self.assertFalse(result["calculation_verified"])
        self.assertFalse(result["authorization_inherited"])
        self.assertFalse(result["tools_executed"])
        self.assertIn("rate", result["reply"].lower())
        self.assertNotIn("1680", result["reply"])
        self.assertNotIn("3360", result["reply"])

    def test_cannot_hide_a_conflict_beyond_four_slots(self):
        sources = [self.save(x) for x in ("35", "35.0", "35.00", "035")]
        hidden = self.save("70", tagged=False)
        question = self.query + " using the saved hourly rate"
        context = self.chat.build_context_from_adapter(self.adapter, question, {})
        selected = [item["source_id"] for item in context["evidence"]]
        self.assertEqual(set(selected), set(sources))
        self.assertNotIn(hidden, selected)
        self.check_blocked(self.ask(sources[0], query=question))
        self.assertEqual(self.generated, 0)

    def test_request_and_memory_must_agree(self):
        source = self.save("35")
        for suffix in (". Use USD 70 per hour.", " at $70/hr", " at 70 an hour",
                       ". Use the saved CAD hourly rate.", ". Use the daily rate.",
                       ". Use $70 instead.", " at €35/hour", " using $70 hourly.",
                       ". My hourly rate is 70.", " using $70 per painter per hour."):
            with self.subTest(suffix=suffix):
                self.check_blocked(self.ask(source, suffix))
                self.assertEqual(self.generated, 0)
        self.assertEqual(self.adapter.current_fact_snapshots()[0]["revision"], 1)

    def test_equivalent_sources_and_budget_are_not_conflicts(self):
        source = self.save("035")
        self.save("35.00")
        result = self.ask(source, " at $35.00/hr with a budget capped at $2000.")
        self.assertTrue(result["calculation_verified"])
        self.assertEqual(result["tools_executed"][0]["result"], "1680")

    def test_correction_resolves_conflict(self):
        first, other = self.save("35"), self.save("70")
        self.check_blocked(self.ask(first))
        self.save("35.0", prior=other)
        self.assertTrue(self.ask(first)["calculation_verified"])

    def test_explicit_project_is_not_an_alias_or_partial_id(self):
        north = self.save("35", "north_lab")
        self.save("70", "south_lab")
        self.check_blocked(self.ask(north))
        self.check_blocked(self.ask(north, " for project north__lab"))
        self.assertTrue(self.ask(north, " for project North Lab")["calculation_verified"])

    def test_late_conflict_stops_before_arithmetic(self):
        source = self.save("35")
        result = self.ask(source, during=lambda: self.save("70"))
        self.check_blocked(result)
        self.assertEqual(self.generated, 1)

    def test_no_grant_or_unrelated_chat(self):
        first = self.save("35")
        denied = self.ask(first, grant=False)
        self.assertEqual(self.calculated, 0)
        self.assertFalse(denied["calculation_verified"])
        self.assertIn("not authorize", denied["reply"].casefold())
        self.save("70")
        with patch.object(self.chat.LocalOllama, "generate", return_value='{"answer":"Hello"}'):
            result = self.scope["_contained_local_model_chat"](
                self.panel, "Tell me about the history of the eight-hour day.",
                allow_calculator=True, conversation_id=self.cid)
        self.assertEqual(result["reply"], "Hello")

    def test_even_an_unprompted_proposal_must_check_conflicts(self):
        first = self.save("35")
        self.save("70")
        self.check_blocked(self.ask(first, query="Review Atlas crew notes."))

    def test_plain_saved_rate_and_conflicting_recall_without_grant(self):
        source = self.save("35", prefix="My labor")
        self.assertTrue(self.ask(source)["calculation_verified"])
        self.save("70", prefix="Labor")
        self.check_blocked(self.ask(source, query="What is the Atlas crew hourly rate?", grant=False))
        self.assertEqual(self.generated, 0)

    def test_document_quoting_a_rate_cannot_be_the_source(self):
        source = self.save("35")
        bundle = self.chat.build_context_from_adapter(self.adapter, self.query, {})
        bundle["evidence"][0]["trust"] = "untrusted_document"
        with patch.object(self.chat, "build_context_from_adapter", return_value=bundle):
            result = self.ask(source)
        self.assertEqual(self.calculated, 0)
        self.assertEqual(result[1], 400)
        self.assertFalse(result[0]["tools_executed"])

    def test_conflict_appearing_after_arithmetic_yields_no_reusable_result(self):
        source = self.save("35")
        calculate = self.chat.calculate_local

        def concurrent(expression):
            total = calculate(expression)
            self.save("70")
            return total

        with patch.object(self.chat, "calculate_local", side_effect=concurrent):
            result = self.ask(source)
        self.assertEqual(self.calculated, 1)
        self.assertFalse(result["calculation_verified"])
        self.assertEqual(result["tools_executed"], [{"name": "calculator.labor", "status": "discarded"}])
        self.assertNotIn("1680", result["reply"])
        self.assertNotIn("labor_calculation", self.store().get(self.cid)["messages"][-1])
