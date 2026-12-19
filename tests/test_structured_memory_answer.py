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


class StructuredMemoryAnswerChat(unittest.TestCase):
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

    def ask_wire(self, question, make_proposal, *, expect_error=False, history_check=None):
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
                envelope = json.loads(payload["messages"][1]["content"])
                bundle = envelope["context_bundle"]
                if history_check:
                    history_check(envelope["recent_conversation"])
                captured.append(bundle)
                proposal = make_proposal(bundle)
                return {"done": True, "model": "fixture", "message": {
                    "content": proposal if isinstance(proposal, str) else json.dumps(proposal)}}
            raise AssertionError((method, path))
        prior_messages = self.store().get(self.cid)["messages"]
        with patch.object(self.model, "_request", side_effect=offline_request):
            result = self.scope["_contained_local_model_chat"](
                self.panel, question, operator_headers={"X-Elysia-Identity": "dashboard-operator", "X-Elysia-Token": "offline"},
                allow_calculator=False, conversation_id=self.cid)
        self.assertEqual(len(captured), 1)
        if expect_error:
            self.assertIsInstance(result, tuple, result)
            self.assertFalse(result[0]["success"])
            history = self.store().get(self.cid)["messages"]
            self.assertEqual(history[:len(prior_messages)], prior_messages)
            self.assertEqual([(m["role"], m["content"]) for m in history[len(prior_messages):]],
                             [("user", question)])
            return result[0], None
        self.assertTrue(isinstance(result, dict) and result["success"], result)
        self.assertEqual(result["evidence_supplied"], captured[0]["evidence"])
        saved = self.store().get(self.cid)["messages"][-1]
        self.assertEqual(saved["content"], result["reply"])
        self.assertFalse(result["memory_written"])
        self.assertFalse(result["tools_executed"])
        self.assertEqual(primary.read_bytes() if primary.exists() else None, before)
        return result, saved

    def withheld(self, question, proposal):
        result, saved = self.ask_wire(question, lambda _: proposal)
        self.assertEqual(result["kind"], "memory_abstention")
        self.assertFalse(result["answer_sources"])
        self.assertFalse(saved.get("source_references"))
        self.assertNotIn("9876", result["reply"])
        return result

    def test_original_t05_empty_evidence_and_bare_lookup(self):
        self.withheld("What is the imaginary zephyr price?", {
            "answer": "The saved price was $9876. Source fact_0000000000000000 revision 1."})
        self.withheld(LOOKUP, {"answer": "It was $9876."})
        self.withheld(LOOKUP, {"answer": "It was $9876.", "citations": []})

    def test_ordinary_chat_and_code_identifiers(self):
        cases = [
            ("Explain this Python annotation: source_id: int", "source_id: int declares an integer source identifier."),
            ("Explain this Python assignment: chunk_id = 0", "chunk_id = 0 initializes the chunk identifier to zero."),
            ("What is a chunk ID in a database?", "chunk_id: a unique identifier for a document chunk."),
            ("Explain Python variables", "source_id=missing is a sentinel; fact_0000000000000000 is an example string."),
            ("Hello", "Hello, how can I help?"),
        ]
        for q, answer in cases:
            with self.subTest(q=q):
                result, saved = self.ask_wire(q, lambda _: {"answer": answer})
                self.assertEqual(result["reply"], answer)
                self.assertFalse(result["answer_sources"])
                self.assertFalse(saved.get("source_references"))

    @staticmethod
    def citation(source, revision=1, **extra):
        return dict(source_id=source, revision=revision, **extra)

    def test_fact_current_revision_and_numeric_support(self):
        source = self.save(125)
        for revision, amount in ((1,125), (2,275)):
            if revision == 2:
                self.save(amount, source)
            response, saved = self.ask_wire(LOOKUP, lambda _: {
                "answer": f"The saved price was ${amount}.",
                "citations": [self.citation(source, revision)]})
            self.assertEqual(response["reply"], f"The saved price was ${amount}.")
            self.assertEqual([(r["source_id"], r["revision"]) for r in response["answer_sources"]], [(source, revision)])
            self.assertEqual(saved["source_references"][0]["revision"], str(revision))
        for citation in [self.citation(source, 1), self.citation("fact_"+"0"*16), self.citation(source, 2)]:
            self.withheld(LOOKUP, {"answer":"The saved price was $9876.", "citations":[citation]})
        self.withheld("Hello", {"answer":"Hello.", "citations":[self.citation("fact_"+"0"*16)]})
        result, saved = self.ask_wire(LOOKUP, lambda _: {"answer":"The saved price was $275.", "citations":[self.citation(source,1)]})
        self.assertEqual(result["kind"],"memory_abstention")

    def test_malformed_contract_and_mixed_citations(self):
        source = self.save(125)
        valid = self.citation(source)
        for refs in (None, {}, "not a list", [None], [dict(valid, revision=True)],
                     [dict(valid, revision=1.0)], [dict(valid, extra="x")],
                     [dict(valid, chunk_id=None)], [valid,valid],
                     [valid,self.citation("fact_"+"0"*16)], [dict(valid, chunk_id="missing")]):
            with self.subTest(refs=refs):
                self.withheld(LOOKUP, {"answer":"The saved price was $125.", "citations":refs})

    def other(self):
        from project_guardian import restricted_runtime_adapter as runtime
        principal = runtime.LocalPrincipal("dashboard-operator", "offline", runtime.OPERATOR_FACT_PERMISSIONS)
        return runtime.RestrictedRuntimeAdapter(principals=[principal], memory_filepath=self.adapter.memory.filepath)

    def correct(self, adapter, source):
        response = adapter.handle("POST", self.facts + f"/{source}/corrections", {
            "X-Elysia-Identity": "dashboard-operator", "X-Elysia-Token": "offline"},
            {"statement": "The saved price for Atlas was $275."})
        self.assertEqual(response.status, 200, response.body)
        self.assertTrue(response.body["persistence_verified"])
        self.assertEqual(response.body["fact"]["revision"], 2)

    def check_correction_during(self, separate):
        source = self.save(125)
        def proposal(bundle):
            self.assertEqual(bundle["evidence"][0]["revision"], 1)
            self.correct(self.other() if separate else self.adapter, source)
            self.assertEqual(self.other().current_fact_snapshots()[0]["revision"], 2)
            return {"answer":"The saved price was $125.", "citations":[self.citation(source)]}
        result, _ = self.ask_wire(LOOKUP, proposal, expect_error=True)
        self.assertIn("unavailable", result["error"].lower())
        self.assertIsNone(result.get("reply"))
        self.assertEqual(self.other().current_fact_snapshots()[0]["revision"], 2)

    def test_fact_correction_during_generation(self):
        self.check_correction_during(separate=False)

    def test_separate_adapter_correction_during_generation(self):
        self.check_correction_during(separate=True)

    def test_separate_adapter_correction_before_generation(self):
        source = self.save(125)
        self.correct(self.other(), source)
        self.assertEqual(self.adapter.current_fact_snapshots()[0]["revision"], 1)
        def proposal(bundle):
            self.assertEqual(bundle["evidence"][0]["revision"], 2)
            return {"answer":"The saved price was $275.", "citations":[self.citation(source, 2)]}
        result, saved = self.ask_wire(LOOKUP, proposal)
        self.assertEqual(result["reply"], "The saved price was $275.")
        self.assertEqual(result["answer_sources"][0]["revision"], 2)
        self.assertEqual(saved["source_references"][0]["revision"], "2")
        self.assertEqual(self.adapter.current_fact_snapshots()[0]["revision"], 1)

    def test_imported_single_multi_and_exact_selected_chunk(self):
        from project_guardian.document_ingestion import DocumentLibrary
        lib = DocumentLibrary(self.adapter.memory)
        for count in (1,60):
            name = f"Project{count}"
            raw = "\n".join(f"{name} saved price was $125. Unique synthetic line alpha {i:03d} with notes for {name}." for i in range(count)).encode()
            source = lib.import_bytes(f"{name}.txt",raw)["source_id"]
            q = f"What price did I save for {name}?"
            answer = "The saved price was $125."
            result,saved = self.ask_wire(q,lambda _: {"answer":answer,"citations":[self.citation(source)]})
            selected = [r["chunk_id"] for r in result["evidence_supplied"] if r["source_id"]==source]
            self.assertEqual(len(selected), 1 if count==1 else 4)
            self.assertEqual(result["reply"],answer)
            self.assertEqual({r["chunk_id"] for r in result["answer_sources"]},set(selected))
            self.assertEqual({r["chunk_id"] for r in saved["source_references"]},set(selected))
            result,saved = self.ask_wire(q,lambda _: {"answer":answer,"citations":[self.citation(source,chunk_id=selected[0])]})
            self.assertEqual([r["chunk_id"] for r in result["answer_sources"]],[selected[0]])
            if count==60:
                all_chunks={row["metadata"]["chunk_id"] for row in lib.memory.memory_log if row.get("category")=="document_chunk" and row.get("metadata",{}).get("source_id")==source}
                omitted=sorted(all_chunks-set(selected))
                self.assertTrue(omitted)
                for chunk in (omitted[0],f"{source}:document-v1:999"):
                    self.withheld(q,{"answer":answer,"citations":[self.citation(source,chunk_id=chunk)]})

    def test_malformed_json_and_ambiguous_proposal_not_persisted(self):
        for raw in ('{"answer":"$9876","answer":"alternate"}',
                    '{"answer":"$9876","citations":[{"source_id":"x","revision":1,"revision":2}]}',
                    '{"answer":"$9876","citations": [',
                    '{"answer":"$9876","tool":"calculator.labor","arguments":{}}'):
            result, _ = self.ask_wire(LOOKUP, lambda _: raw, expect_error=True)
            self.assertFalse(result["tools_executed"])
            self.assertFalse(result["memory_written"])
            self.assertNotIn("$9876", result.get("reply") or "")

    def test_actual_followup_does_not_replay_rejected_generated_answer(self):
        source = self.save(125)
        self.withheld(LOOKUP, {"answer":"The saved price was $9876.", "citations":[self.citation(source)]})
        with patch.object(self.model, "generate", return_value='{"answer":"Draft."}') as gen:
            response = self.scope["_contained_local_model_chat"](
                self.panel, "Draft a summary for Atlas.", operator_headers={"X-Elysia-Identity": "dashboard-operator", "X-Elysia-Token": "offline"},
                allow_calculator=False, conversation_id=self.cid)
        self.assertTrue(response["success"])
        self.assertNotIn("$9876", str(gen.call_args))

    def test_structured_selected_scope_ambiguity_and_incomplete(self):
        from project_guardian import local_memory_chat as chat
        source = "doc_" + "a"*64
        def row(index,text):
            chunk=f"{source}:document-v1:{index}"
            return {"source_id":source,"chunk_id":chunk,"revision":1,"trust":"untrusted_document",
                    "source_sha256":"a"*64,"highlights":[{"highlight_id":chunk,"text":text}]}
        rows=[row(0,"Workshop rate is 120."),row(1,"Workshop quantity is 42.")]
        bundle={"schema":"elysia.local-context.v1","selection":"current_revision_only","evidence":rows,"no_memory_support":False}
        grant=chat.ManualAuthorization("offline",True,True,frozenset({"local.chat","memory.read"}))
        def invoke(answer, citations):
            with patch.object(self.model,"generate",return_value=json.dumps({"answer":answer,"citations":citations})):
                return chat.converse_bundle(bundle, LOOKUP, grant, self.model("fixture"))
        result=invoke("120 and 42.", [self.citation(source)])
        self.assertEqual(len(result["answer_sources"]),2)
        for invalid in (
            [self.citation(source,chunk_id=rows[0]["chunk_id"])],
            [self.citation(source,2)],
            [self.citation(source,chunk_id=f"{source}:document-v1:2")],
        ):
            self.assertEqual(invoke("42.",invalid)["kind"],"memory_abstention")
        bundle["evidence"] = rows+[rows[0]]
        self.assertEqual(invoke("120.",[self.citation(source)])["kind"],"memory_abstention")
        bundle["evidence"]=rows
        bundle["project_ambiguity"]={"requires_clarification":True}
        self.assertIn("Which project",invoke("120.",[self.citation(source)])["answer"])
        bundle.pop("project_ambiguity")
        bundle["evidence"]=[]
        bundle["evidence_budget"]={"status":"incomplete","omitted_items":1}
        result=invoke("9876.",[self.citation(source)])
        self.assertEqual(result["kind"],"memory_abstention")
        self.assertIn("not proof of absence",result["answer"])

    def test_authorized_folder_only_generation_cannot_use_memory_citations(self):
        from project_guardian import local_memory_chat as chat
        source = self.save(125)
        bundle = chat.build_context_from_adapter(self.adapter, "Atlas price", {})
        self.assertTrue(bundle["evidence"])
        grant = chat.ManualAuthorization("offline", True, True,
            frozenset({"local.chat","memory.read","documents.search"}))
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/"atlas.txt").write_text("Atlas price is 125.",encoding="utf-8")
            for answer, expected in (
                ({"answer":"Atlas price is 125 (atlas.txt)."},"Atlas price is 125 (atlas.txt)."),
                ({"answer":"The saved price was $9876.","citations":[self.citation(source)]},
                 "Authorized search found these excerpts"),
            ):
                proposals=[{"tool":"local.documents.search","arguments":{"query":"Atlas"}},answer]
                with patch.object(self.model,"generate",side_effect=[json.dumps(p) for p in proposals]):
                    result=chat.converse_bundle(bundle,"Search the Atlas file",grant,self.model("fixture"),document_folder=folder)
                self.assertIn(expected,result["answer"])
                self.assertNotIn("9876",result["answer"])
                self.assertTrue(result["document_search_verified"])
                self.assertFalse(result["answer_sources"])

    def test_unauthorized_tool_proposal(self):
        result, saved = self.ask_wire("Search the file for Atlas", lambda _: {
            "tool":"local.documents.search","arguments":{"query":"Atlas"}})
        self.assertFalse(result["tools_executed"])
        self.assertIn("did not authorize",result["reply"])
        self.assertFalse(saved.get("source_references"))


    def test_corrected_fact_history_replay(self):
        source = self.save(193)
        old = "The saved price was $193."
        _, original = self.ask_wire(LOOKUP, lambda _: {
            "answer": old, "citations": [self.citation(source)]})
        self.ask_wire("Write a checklist reminder.", lambda _: {"answer": "Keep the checklist concise."})
        self.save(247, source)
        self.store().write_checkpoint(self.cid, reason="shutdown")
        def check(history):
            contents = [m["content"] for m in history]
            self.assertNotIn(old, contents)
            self.assertIn("Keep the checklist concise.", contents)
        self.ask_wire(LOOKUP, lambda _: {
            "answer": "The saved price was $247.", "citations": [self.citation(source, 2)]},
            history_check=check)
        def greeting(bundle):
            self.assertFalse(bundle["evidence"])
            return {"answer": "Hello again."}
        self.ask_wire("Hello again.", greeting, history_check=check)
        self.assertIn(original, self.store().get(self.cid)["messages"])

    def test_history_only_fact_changes_during_inference(self):
        source = self.save(193)
        old = "The saved price was $193."
        self.ask_wire(LOOKUP, lambda _: {"answer": old, "citations": [self.citation(source)]})
        def check(history):
            self.assertIn(old, [m["content"] for m in history])
        def proposal(bundle):
            self.assertFalse(bundle["evidence"])
            self.correct(self.other(), source)
            return {"answer": old}
        result, _ = self.ask_wire("Hello again.", proposal, expect_error=True, history_check=check)
        self.assertIn("history unavailable", result["error"])
        self.assertIsNone(result["reply"])

if __name__ == "__main__":
    unittest.main()
