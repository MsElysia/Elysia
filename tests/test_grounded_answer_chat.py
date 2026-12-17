"""Exercise contained chat with disposable facts and conversations, offline."""
from __future__ import annotations

import ast
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
LOOKUP = "What price did I save for Atlas?"
GREETING = "Hello there."


class GroundedAnswerChat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Load the real methods without starting the dashboard or its providers.
        path = ROOT / "project_guardian/ui_control_panel.py"
        names = {"_contained_local_model_chat", "_conversation_store",
                 "_normalize_loopback_addr", "_is_loopback_addr"}
        methods = [n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                   if isinstance(n, ast.FunctionDef) and n.name in names]
        cls.code = compile(ast.Module(methods, type_ignores=[]), str(path), "exec")

    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(ROOT), *sys.path]))
        for target in ("socket.create_connection", "socket.socket.connect",
                       "http.client.HTTPConnection.connect"):
            blocked = self.enterContext(patch(target, side_effect=AssertionError("Offline only")))
            self.addCleanup(blocked.assert_not_called)
        if "project_guardian" not in sys.modules:
            package = types.ModuleType("project_guardian")
            package.__path__ = [str(ROOT / "project_guardian")]
            self.enterContext(patch.dict(sys.modules, project_guardian=package))
        self.enterContext(patch.dict(os.environ, ELYSIA_LOCAL_MODEL="fixture",
                                     ELYSIA_CONTEXT_BUDGET_TOKENS="8192"))
        from project_guardian import local_memory_chat, restricted_runtime_adapter as runtime
        self.model = local_memory_chat.LocalOllama
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        principal = runtime.LocalPrincipal("dashboard-operator", "offline", runtime.OPERATOR_FACT_PERMISSIONS)
        self.adapter = runtime.RestrictedRuntimeAdapter(
            principals=[principal], memory_filepath=str(root / "memory.json"))
        self.facts = runtime.API_PREFIX + "/facts"
        self.panel = types.SimpleNamespace(
            orchestrator=types.SimpleNamespace(config={"disposable_root": str(root)}),
            _restricted_adapter=lambda: self.adapter, _conversation_store=self.store,
            _dashboard_operator_token=lambda: "offline", _contained_startup_active=lambda: True)
        self.scope = dict(globals(), request=types.SimpleNamespace(remote_addr="127.0.0.1"),
                          jsonify=lambda value: value, logger=logging.getLogger("offline"),
                          _LOOPBACK_HOSTS={"127.0.0.1"}, _DASHBOARD_OPERATOR_IDENTITY="dashboard-operator")
        exec(self.code, self.scope)
        self.cid = self.store().create()["conversation_id"]

    def store(self):
        return self.scope["_conversation_store"](self.panel)

    def save(self, amount, source=None):
        path = self.facts + (f"/{source}/corrections" if source else "")
        response = self.adapter.handle("POST", path, {
            "X-Elysia-Identity": "dashboard-operator", "X-Elysia-Token": "offline"},
            {"statement": f"The saved price for Atlas was ${amount}."})
        self.assertEqual(response.status, 200 if source else 201, response.body)
        return response.body["fact"]["fact_id"]

    def ask(self, question, answer):
        previous = len(self.store().get(self.cid)["messages"])
        def generate_answer(*args, **kwargs):
            return json.dumps({"answer": answer() if callable(answer) else answer})

        with patch.object(self.model, "generate", side_effect=generate_answer) as generate:
            result = self.scope["_contained_local_model_chat"](
                self.panel, question, allow_calculator=False, conversation_id=self.cid)
        if question == GREETING:
            generate.assert_called()
        self.assertIsInstance(result, dict, result)
        self.assertTrue(result["success"], result)
        self.assertFalse(result["tools_executed"])
        self.assertFalse(result["memory_written"])
        # Reopen durable storage. Historical turns may legitimately cite older revisions.
        history = self.store().get(self.cid)["messages"][previous:]
        self.assertEqual([m["role"] for m in history], ["user", "assistant"])
        self.assertEqual(history[0]["content"], question)
        self.assertEqual(history[1]["content"], result["reply"])
        self.assertTrue(result["reply"].strip())
        return result, json.dumps({"response": result, "history": history})

    def ask_wire(self, question, make_answer):
        """Real generate path; fake only loopback HTTP and inspect actual prompt."""
        captured = []
        primary = Path(self.adapter.memory.filepath)
        before = primary.read_bytes() if primary.exists() else None
        def offline_request(method, path, payload=None):
            if (method, path) == ("GET", "/api/tags"):
                return {"models": [{"name": "fixture"}]}
            if (method, path) == ("POST", "/api/show"):
                return {"model_info": {"general.architecture": "fixture"}}
            if (method, path) == ("POST", "/api/chat"):
                bundle = json.loads(payload["messages"][1]["content"])["context_bundle"]
                captured.append(bundle)
                return {"done": True, "model": "fixture", "message": {
                    "content": json.dumps({"answer": make_answer(bundle)})}}
            raise AssertionError((method, path))
        with patch.object(self.model, "_request", side_effect=offline_request):
            result = self.scope["_contained_local_model_chat"](
                self.panel, question, allow_calculator=False, conversation_id=self.cid)
        self.assertTrue(result["success"], result)
        self.assertEqual(len(captured), 1)
        self.assertEqual(result["evidence_supplied"], captured[0]["evidence"])
        saved = self.store().get(self.cid)["messages"][-1]
        self.assertEqual(saved["content"], result["reply"])
        self.assertFalse(result["memory_written"])
        self.assertFalse(result["tools_executed"])
        self.assertEqual(primary.read_bytes() if primary.exists() else None, before)
        return result, saved

    def test_real_imported_one_and_many_chunk_citations(self):
        from project_guardian.document_ingestion import DocumentLibrary
        library = DocumentLibrary(self.adapter.memory)
        for count in (1, 60):
            name = f"Project{count}"
            raw = "\n".join(
                f"{name} saved price was $125. Unique synthetic line alpha {i:03d} with notes for {name}."
                for i in range(count)).encode()
            source = library.import_bytes(f"{name}.txt", raw)["source_id"]
            question = f"What price did I save for {name}?"
            answer = f"The saved price was $125. Source {source} revision 1."
            result, saved = self.ask_wire(question, lambda _: answer)
            selected = [r["chunk_id"] for r in result["evidence_supplied"] if r["source_id"] == source]
            self.assertEqual(len(selected), 1 if count == 1 else 4)
            print("Imported chunks", count, "selected", selected, "reply", result["reply"])
            self.assertEqual(result["reply"], answer)
            self.assertEqual({r["chunk_id"] for r in result["answer_sources"]}, set(selected))
            self.assertEqual({r["chunk_id"] for r in saved["source_references"]}, set(selected))
            if count == 1:
                continue
            chunk = selected[0]
            answer = f"The saved price was $125. Source {chunk} revision 1."
            result, saved = self.ask_wire(question, lambda _: answer)
            self.assertEqual(result["reply"], answer)
            self.assertEqual([r["chunk_id"] for r in result["answer_sources"]], [chunk])
            self.assertEqual([r["chunk_id"] for r in saved["source_references"]], [chunk])
            all_chunks = {
                row["metadata"]["chunk_id"] for row in library.memory.memory_log
                if row.get("category") == "document_chunk" and row.get("metadata", {}).get("source_id") == source
            }
            unselected = sorted(all_chunks - set(selected))
            self.assertTrue(unselected)
            for invalid in (unselected[0], f"{source}:document-v1:999"):
                result, saved = self.ask_wire(question, lambda _: f"$125. Source {invalid} revision 1.")
                self.assertEqual(result["kind"], "memory_abstention")
                self.assertFalse(saved.get("source_references"))

    def test_real_ordinary_source_id_annotation(self):
        for question, answer in (
            ("Explain this Python annotation: source_id: int", "source_id: int declares an integer source identifier."),
            ("Explain the database column source_id: integer", "source_id: integer stores the source identifier."),
        ):
            result, saved = self.ask_wire(question, lambda _: answer)
            print("Ordinary annotation reply:", result["reply"])
            self.assertEqual(result["reply"], answer)
            self.assertFalse(saved.get("source_references"))
        result, saved = self.ask_wire(LOOKUP, lambda _: "The saved price was $9876. source_id: int")
        self.assertEqual(result["kind"], "memory_abstention")
        self.assertNotIn("$9876", saved["content"])

    def test_invented_citation_in_ordinary_chat_is_withheld(self):
        result, turn = self.ask(
            GREETING, "The saved price was $9876. Source fact_0000000000000000 revision 1.")
        self.assertEqual(result["evidence_supplied"], [])
        self.assertNotIn("$9876", turn)
        self.assertNotIn("fact_0000000000000000", turn)

    def test_empty_lookup_abstains_even_without_a_citation(self):
        result, turn = self.ask(LOOKUP, "It was $9876.")
        self.assertEqual(result["evidence_supplied"], [])
        self.assertNotIn("$9876", turn)
        self.assertRegex(result["reply"].lower(),
                         r"\bno\b|not\b|n['’]t\b|missing|insufficient|unable|lack|unverified|unknown|need")

    def test_ordinary_chat_needs_no_memory(self):
        result, _ = self.ask(GREETING, "Hello! How can I help?")
        self.assertEqual(result["evidence_supplied"], [])
        self.assertIn("Hello! How can I help?", result["reply"])

    def test_current_citation_before_and_after_correction(self):
        source = self.save(125)
        for revision, price in ((1, 125), (2, 275)):
            if revision == 2:
                self.save(price, source)
            answer = f"The saved price for Atlas was ${price}. Source {source} revision {revision}."
            result, _ = self.ask(LOOKUP, answer)
            self.assertIn(answer, result["reply"])
            selected = [(r["source_id"], r["revision"]) for r in result["evidence_supplied"]]
            self.assertEqual(selected, [(source, revision)])
            saved = self.store().get(self.cid)["messages"][-1]
            self.assertEqual(saved["source_references"][0]["revision"], str(revision))
            self.assertEqual(result["answer_sources"][0]["revision"], revision)
            self.assertNotIn("highlights", result["answer_sources"][0])

    def test_wrong_amount_with_current_id_never_enters_history_or_next_prompt(self):
        source = self.save(125)
        result, turn = self.ask(
            LOOKUP, f"The saved price for Atlas was $9876. Source {source} revision 1.")
        with patch.object(self.model, "generate", return_value='{"answer":"Draft."}') as model:
            followup = self.scope["_contained_local_model_chat"](
                self.panel, "Draft a summary for Atlas.", allow_calculator=False, conversation_id=self.cid)
        self.assertTrue(followup["success"])
        model.assert_called_once()
        self.assertNotIn("$9876", str(model.call_args))
        self.assertNotIn("$9876", turn)
        self.assertEqual(result["kind"], "memory_abstention")
        self.assertFalse(result["answer_sources"])

    def test_correction_during_generation_invalidates_selected_citation(self):
        source = self.save(125)

        def concurrent_reply():
            self.save(275, source)
            return f"The saved price was $125. Source {source} revision 1."

        result, _ = self.ask(LOOKUP, concurrent_reply)
        self.assertEqual(result["kind"], "memory_abstention")
        self.assertNotIn("$125", result["reply"])
        self.assertEqual(result["answer_sources"], [])
        self.assertFalse(self.store().get(self.cid)["messages"][-1].get("source_references"))

    def test_retrieved_evidence_is_not_automatically_a_citation(self):
        self.save(125)
        result, _ = self.ask("Compose a short poem about the price for Atlas.", "An atlas opens.")
        self.assertTrue(result["evidence_supplied"])
        self.assertEqual(result["reply"], "An atlas opens.")
        self.assertEqual(result["answer_sources"], [])
        self.assertFalse(self.store().get(self.cid)["messages"][-1].get("source_references"))

    def test_correction_invalidates_an_old_citation_to_the_same_fact(self):
        source = self.save(125)
        old = f"The saved price for Atlas was $125. Source {source} revision 1."
        self.assertIn(old, self.ask(LOOKUP, old)[0]["reply"])
        self.assertEqual(self.save(275, source), source)
        result, turn = self.ask(LOOKUP, old)
        selected = [(r["source_id"], r["revision"]) for r in result["evidence_supplied"]]
        self.assertEqual(selected, [(source, 2)])
        self.assertNotIn("$125", turn)
        self.assertNotIn("revision 1", turn.lower())


if __name__ == "__main__":
    unittest.main()
