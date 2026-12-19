"""Exercise the exact contained-chat method with an offline model and HTTP shim.

The method and loopback helpers are loaded from source so this focused test
also runs without Flask or the unrelated dashboard startup dependencies.
"""
import ast
import ipaddress
import json
import logging
import os
from pathlib import Path
import sys
import types
from typing import Any, Dict, Optional
import unittest
from unittest.mock import patch

import test_resumed_document_totals as fixtures


class ResumedModelPayloadTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ResumedTotals()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def invoke(self, grant=True):
        from project_guardian.conversation_continuity import ConversationStore
        from project_guardian.local_memory_chat import LocalOllama
        from project_guardian.restricted_runtime_adapter import (
            LocalPrincipal, RestrictedRuntimeAdapter, OPERATOR_FACT_PERMISSIONS,
        )
        f = self.fixture
        source = Path(__file__).resolve().parents[1] / "project_guardian/ui_control_panel.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                      and n.name == "_contained_local_model_chat")
        helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name in ("_is_loopback_addr", "_normalize_loopback_addr")]
        scope = {
            "ipaddress": ipaddress, "Optional": Optional, "Dict": Dict, "Any": Any,
            "os": os, "json": json, "logger": logging.getLogger("offline"),
            "_LOOPBACK_HOSTS": frozenset(("127.0.0.1", "localhost", "::1")),
            "_DASHBOARD_OPERATOR_IDENTITY": "dashboard-operator",
            "jsonify": lambda x: x, "request": types.SimpleNamespace(remote_addr="127.0.0.1"),
        }
        exec(compile(ast.Module(helpers + [method], type_ignores=[]), str(source), "exec"), scope)

        class Panel:
            chat = scope["_contained_local_model_chat"]

            def _conversation_store(self):
                return ConversationStore(f.root)

            def _restricted_adapter(self):
                return RestrictedRuntimeAdapter(
                    principals=[LocalPrincipal("dashboard-operator", "offline",
                                               OPERATOR_FACT_PERMISSIONS)],
                    memory_filepath=str(f.root.parent / "memory.json"))

            def _dashboard_operator_token(self):
                return "offline"

        with patch.dict(os.environ, {"ELYSIA_LOCAL_MODEL": "fixture",
                                    "ELYSIA_CONTEXT_BUDGET_TOKENS": "8192"}), patch.object(
                LocalOllama, "generate", return_value=json.dumps({"answer": "Recheck evidence"})) as gen:
            response = Panel().chat("What is the current event total?", allow_calculator=False,
                                    operator_headers={"X-Elysia-Identity": "dashboard-operator",
                                                      "X-Elysia-Token": "offline"},
                                    allow_documents_search=grant,
                                    documents_folder=str(f.folder) if grant else None,
                                    conversation_id=f.cid)
            self.assertIsInstance(response, dict)
            self.assertTrue(response["success"], response)
            self.assertTrue(gen.call_count)
            payloads = [json.loads(call.args[0][1]["content"]) for call in gen.call_args_list]
            for payload in payloads:
                self.assertNotIn("memory_store", payload["context_bundle"])
            return payloads[0]

    def test_history_independent_of_latest_bundle(self):
        f = self.fixture
        f.store.append_message(f.cid, role="user", content="What is the travel and lodging total?")
        f.store.append_message(f.cid, role="assistant", content="HISTORICAL_TOTAL_200.00")
        healthy = self.invoke()
        self.assertEqual(healthy["continuity"]["estimate_bundle"]["subtotal_usd"], "200.00")
        self.assertIn("HISTORICAL_TOTAL_200.00", json.dumps(healthy))
        rec = f.store.get(f.cid)
        lodging = rec["task_steps"][1]["step_id"]
        rec = f.store.commit_operator_task_state(
            f.cid, expected_revision=rec["checkpoint_revision"],
            outstanding_steps=["Lodging only subtotal"],
            next_safe_action="Lodging only subtotal")["conversation"]
        step = next(s for s in rec["task_steps"] if s["description"] == "Lodging only subtotal")
        rec = f.store.bind_operator_step(
            f.cid, step_id=step["step_id"], expected_revision=rec["checkpoint_revision"],
            capability="compose.aggregate_usd", arguments={
                "source_step_ids": [lodging], "component_labels": ["Lodging"]})["conversation"]
        rec = f.store.execute_verified_bound_step(
            f.cid, step_id=step["step_id"], expected_revision=rec["checkpoint_revision"],
            authorize_compose_aggregate=True, authorize_record_completion=True)["conversation"]
        f.store.append_message(f.cid, role="assistant", content="Earlier: HISTORICAL_TOTAL_200.00")
        (f.folder / "Travel.txt").write_text("Travel USD 150")
        before = f.store.get(f.cid)
        payload = self.invoke()
        self.assertNotIn("HISTORICAL_TOTAL_200.00", json.dumps(payload))
        ctx = payload["continuity"]
        self.assertEqual(ctx["estimate_bundle"]["subtotal_usd"], "80.00")
        ops = ctx["operator_task_state"]
        self.assertEqual({s["description"] for s in ops["completed_steps"]},
                         {"Lodging", "Lodging only subtotal"})
        self.assertIn("Recheck", ctx["next_safe_action"])
        self.assertIn("Recheck", ops["next_safe_action"])
        after = f.store.get(f.cid)
        self.assertEqual(before["task_steps"], after["task_steps"])
        self.assertEqual(before["estimate_bundle"], after["estimate_bundle"])
        self.assertEqual(before["messages"], after["messages"][:len(before["messages"])])
        with patch("project_guardian.local_documents_search.folder_fingerprint",
                   side_effect=AssertionError("unauthorized source read")):
            denied = self.invoke(False)
        self.assertTrue(denied["continuity"]["estimate_bundle"]["stale"])
        self.assertNotIn("HISTORICAL_TOTAL_200.00", json.dumps(denied))
        (f.folder / "Travel.txt").write_text("Travel USD 120")
        self.assertEqual(self.invoke()["continuity"]["estimate_bundle"]["subtotal_usd"], "80.00")
        # Reopening the historical source preserves its receipt, even though
        # the latest 80-dollar bundle still has an independent valid owner.
        rec = f.store.get(f.cid)
        f.store.reopen_operator_step(
            f.cid, step_id=rec["task_steps"][0]["step_id"],
            expected_revision=rec["checkpoint_revision"])
        f.store.append_message(f.cid, role="assistant", content="Earlier: HISTORICAL_TOTAL_200.00")
        reopened = self.invoke()
        self.assertEqual(reopened["continuity"]["estimate_bundle"]["subtotal_usd"], "80.00")
        self.assertNotIn("HISTORICAL_TOTAL_200.00", json.dumps(reopened))

    def test_summary_mismatch_fails_closed(self):
        f = self.fixture
        path = f.store._conv_path(f.cid)
        clean = path.read_text(encoding="utf-8")
        for field in ("subtotal_usd", "inputs", "components", "approved", "owner_inputs"):
            with self.subTest(field=field):
                record = json.loads(clean)
                bundle = record["estimate_bundle"]
                if field == "owner_inputs":
                    bundle["inputs"]["Travel"]["execution_receipt_id"] = "exec_" + "0"*16
                    record["task_steps"][-1]["result_reference"]["inputs"] = bundle["inputs"]
                else:
                    bundle[field] = {"subtotal_usd": "999.00", "inputs": {},
                                     "components": {"Travel": "999.00"}, "approved": True}[field]
                path.write_text(json.dumps(record), encoding="utf-8")
                payload = self.invoke()
                self.assertTrue(payload["continuity"]["estimate_bundle"]["stale"])
                self.assertNotIn("999.00", json.dumps(payload))
                self.assertEqual(f.store.get(f.cid)["estimate_bundle"], bundle)

    def test_ordinary_chat_history_not_withheld(self):
        f = self.fixture
        f.cid = f.store.create(objective="Ordinary chat")["conversation_id"]
        f.store.append_message(f.cid, role="assistant", content="ORDINARY_CHAT_HISTORY")
        self.assertIn("ORDINARY_CHAT_HISTORY", json.dumps(self.invoke(False)))


if __name__ == "__main__":
    unittest.main()
