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


class DurableFactFreshnessChat(unittest.TestCase):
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

    def other(self):
        from project_guardian import restricted_runtime_adapter as runtime
        principal = runtime.LocalPrincipal("dashboard-operator", "offline", runtime.OPERATOR_FACT_PERMISSIONS)
        return runtime.RestrictedRuntimeAdapter(principals=[principal], memory_filepath=self.adapter.memory.filepath)

    def correct(self, adapter, source, amount=275):
        res=adapter.handle("POST", self.facts+"/"+source+"/corrections",{
            "X-Elysia-Identity":"dashboard-operator","X-Elysia-Token":"offline"},
            {"statement":f"The saved price for Atlas was ${amount}."})
        self.assertEqual(res.status,200,res.body)
        self.assertEqual(res.body["fact"]["revision"],2)
        return res

    def ask_wire(self, question=LOOKUP, during=None):
        """Actual contained handler and generate; only synthetic loopback HTTP."""
        captured=[]
        primary=Path(self.adapter.memory.filepath)
        before=primary.read_bytes() if primary.exists() else None
        previous=len(self.store().get(self.cid)["messages"])
        observed=[]
        def offline(method,path,payload=None):
            if (method,path)==("GET","/api/tags"):
                return {"models":[{"name":"fixture"}]}
            if (method,path)==("POST","/api/show"):
                return {"model_info":{"general.architecture":"fixture"}}
            if (method,path)==("POST","/api/chat"):
                bundle=json.loads(payload["messages"][1]["content"])["context_bundle"]
                captured.append(bundle)
                if during:
                    during()
                observed.append(primary.read_bytes() if primary.exists() else None)
                evidence=bundle["evidence"]
                answer=("No matching memory evidence." if question==LOOKUP else
                        "source_id: int declares an integer identifier.")
                proposal={"answer":answer}
                if evidence:
                    row=evidence[0]
                    proposal={"answer":row["highlights"][0]["text"], "citations":[
                        {key:row[key] for key in ("source_id","revision","chunk_id")}]}
                return {"done":True,"model":"fixture","message":{"content":json.dumps(proposal)}}
            raise AssertionError((method,path))
        with patch.object(self.model,"_request",side_effect=offline):
            result=self.scope["_contained_local_model_chat"](
                self.panel, question, operator_headers={"X-Elysia-Identity": "dashboard-operator",
                                                       "X-Elysia-Token": "offline"},
                allow_calculator=False, conversation_id=self.cid)
        payload=result[0] if isinstance(result,tuple) else result
        saved=self.store().get(self.cid)["messages"][previous:]
        self.assertEqual(primary.read_bytes() if primary.exists() else None,observed[-1] if observed else before)
        self.assertFalse(payload.get("memory_written"))
        self.assertFalse(payload.get("tools_executed"))
        return payload,saved,captured

    def check_healthy(self, expected, revision, **options):
        result,saved,prompt=self.ask_wire(**options)
        self.assertTrue(result["success"],result)
        self.assertIn(str(expected),result["reply"])
        self.assertEqual(prompt[0]["evidence"][0]["revision"],revision)
        self.assertEqual(saved[-1]["content"],result["reply"])
        self.assertEqual(result["answer_sources"][0]["revision"],revision)
        self.assertEqual(saved[-1]["source_references"][0]["revision"],str(revision))
        return result

    def check_unavailable(self, **options):
        result,saved,prompt=self.ask_wire(**options)
        print("unavailable scenario: ",result.get("success"),result.get("reply"),result.get("error"))
        self.assertFalse(result["success"],result)
        self.assertIsNone(result.get("reply"))
        self.assertIn("unavailable", result["error"].lower())
        self.assertFalse(any(m["role"]=="assistant" for m in saved))
        return prompt

    def test_healthy_and_same_before(self):
        source=self.save(125)
        self.check_healthy(125,1)
        self.correct(self.adapter,source)
        self.check_healthy(275,2)
        self.assertEqual(self.other().current_fact_snapshots()[0]["revision"],2)

    def test_separate_before_detached_current_without_reload(self):
        source=self.save(125)
        old_digest=self.adapter.memory._primary_digest
        self.correct(self.other(),source)
        print("before host cache revision",self.adapter.current_fact_snapshots()[0]["revision"])
        self.check_healthy(275,2)
        self.assertEqual(self.adapter.memory._primary_digest,old_digest)
        self.assertEqual(self.adapter.current_fact_snapshots()[0]["revision"],1)
        self.assertEqual(self.other().current_fact_snapshots()[0]["revision"],2)

    def test_separate_during(self):
        source=self.save(125)
        prompt=self.check_unavailable(during=lambda:self.correct(self.other(),source))
        self.assertEqual(prompt[0]["evidence"][0]["revision"],1)
        self.assertEqual(self.other().current_fact_snapshots()[0]["revision"],2)

    def test_same_during(self):
        source=self.save(125)
        prompt=self.check_unavailable(during=lambda:self.correct(self.adapter,source))
        self.assertEqual(prompt[0]["evidence"][0]["revision"],1)
        self.assertEqual(self.other().current_fact_snapshots()[0]["revision"],2)

    def test_fresh_reopen_before_and_unrelated_write_during(self):
        source=self.save(125)
        self.correct(self.other(),source)
        self.adapter=self.other()
        self.check_healthy(275,2)
        def unrelated():
            other=self.other()
            res=other.handle("POST",self.facts,{"X-Elysia-Identity":"dashboard-operator","X-Elysia-Token":"offline"},
                             {"statement":"A garden has a tree."})
            self.assertEqual(res.status,201,res.body)
        self.check_healthy(275,2,during=unrelated)

    def test_empty_and_ordinary(self):
        for question, answer in [(LOOKUP,"No matching memory evidence."),("Explain Python annotation source_id: int","source_id: int declares an integer identifier.")]:
            result,saved,prompt=self.ask_wire(question)
            self.assertTrue(result["success"])
            if question==LOOKUP:
                self.assertEqual(result["kind"],"memory_abstention")
                self.assertFalse(result["answer_sources"])
            else:
                self.assertEqual(result["reply"],answer)
            self.assertEqual(prompt[0]["evidence"],[])
            self.assertEqual(saved[-1]["content"],result["reply"])

    def test_corrupt_missing_blocked_and_lock_unavailable(self):
        source=self.save(125)
        primary=Path(self.adapter.memory.filepath)
        original=primary.read_bytes()
        for kind in ("missing","corrupt","blocked","lock"):
            with self.subTest(kind=kind):
                primary.write_bytes(original)
                self.adapter=self.other()
                if kind=="missing":
                    primary.unlink()
                elif kind=="corrupt":
                    primary.write_bytes(b"broken")
                elif kind=="blocked":
                    self.adapter.memory.persistence_blocked=True
                if kind=="lock":
                    with patch.object(self.adapter.memory,"_primary_process_lock",side_effect=TimeoutError("lock unavailable")):
                        prompt=self.check_unavailable()
                else:
                    prompt=self.check_unavailable()
                self.assertEqual(prompt,[])

    def test_missing_or_corrupt_during(self):
        source=self.save(125)
        primary=Path(self.adapter.memory.filepath)
        original=primary.read_bytes()
        for mutate in (lambda:primary.unlink(),lambda:primary.write_bytes(b"broken")):
            primary.write_bytes(original)
            self.adapter=self.other()
            self.check_unavailable(during=mutate)

    def test_same_revision_statement_hash_change_during(self):
        source=self.save(125)
        primary=Path(self.adapter.memory.filepath)
        def external_change():
            rows=json.loads(primary.read_text(encoding="utf-8"))
            for row in rows:
                meta=row.get("metadata") or {}
                if meta.get("fact_id")==source:
                    meta["statement"]="The saved price for Atlas was $275."
                    row["thought"]=f"Restricted fact {source} revision 1: {meta['statement']}"
            primary.write_text(json.dumps(rows),encoding="utf-8")
        self.check_unavailable(during=external_change)
        self.assertEqual(self.other().current_fact_snapshots()[0]["revision"],1)
        self.assertIn("$275",self.other().current_fact_snapshots()[0]["statement"])

    def test_real_sidecar_contention_and_path_identity(self):
        self.save(125)
        other=self.other()
        self.adapter.memory._primary_lock_timeout_seconds=0.03
        with other.memory._primary_process_lock():
            self.assertEqual(self.check_unavailable(),[])
        self.assertTrue(self.adapter.memory.persistence_blocked)
        self.adapter=self.other()
        self.adapter.memory.filepath=str(Path(self.adapter.memory.filepath).with_name("other.json"))
        self.assertEqual(self.check_unavailable(),[])

    def test_detached_observed_creation_then_missing_is_not_empty(self):
        self.assertFalse(Path(self.adapter.memory.filepath).exists())
        creator=self.other()
        res=creator.handle("POST",self.facts,{"X-Elysia-Identity":"dashboard-operator","X-Elysia-Token":"offline"},
                           {"statement":"The saved price for Atlas was $125."})
        self.assertEqual(res.status,201)
        self.check_healthy(125,1)
        self.assertIsNone(self.adapter.memory._primary_digest)
        Path(self.adapter.memory.filepath).unlink()
        self.assertEqual(self.check_unavailable(),[])

    def test_stale_writer_fence_unchanged(self):
        source=self.save(125)
        self.correct(self.other(),source)
        primary=Path(self.adapter.memory.filepath)
        before=primary.read_bytes()
        self.check_healthy(275,2)
        response = self.adapter.handle("POST",self.facts,{"X-Elysia-Identity":"dashboard-operator","X-Elysia-Token":"offline"},
                                {"statement":"Stale write must not commit."})
        self.assertEqual(response.status, 503)
        self.assertEqual(response.body["error"], "persistence_unavailable")
        self.assertTrue(self.adapter.memory.persistence_blocked)
        self.assertEqual(primary.read_bytes(),before)
        self.assertEqual(self.other().current_fact_snapshots()[0]["revision"],2)
        self.check_unavailable()

    def assert_empty_chat(self):
        for question, answer in [(LOOKUP, "No matching memory evidence."),
                                 ("Explain Python annotation source_id: int",
                                  "source_id: int declares an integer identifier.")]:
            result, saved, prompt = self.ask_wire(question)
            self.assertTrue(result["success"], result)
            self.assertEqual(len(prompt), 1)
            self.assertEqual(prompt[0]["evidence"], [])
            if question==LOOKUP:
                self.assertEqual(result["kind"],"memory_abstention")
                self.assertFalse(result["answer_sources"])
            else:
                self.assertEqual(result["reply"], answer)
            self.assertEqual(saved[-1]["content"], result["reply"])
            self.assertFalse(saved[-1].get("source_references"))

    def test_intentional_clear_empty_chat_reload_and_restart(self):
        self.save(125)
        self.check_healthy(125, 1)
        memory = self.adapter.memory
        primary = Path(memory.filepath)
        # Explicit existing lifecycle operation on this test-only temporary store.
        memory.forget()
        self.assertFalse(primary.exists())
        self.assertEqual(memory.memory_log, [])
        self.assertIsNone(memory._primary_digest)
        self.assertFalse(memory.persistence_blocked)
        self.assert_empty_chat()
        memory.load()
        self.assertFalse(memory.persistence_blocked)
        self.assert_empty_chat()
        memory.forget()  # idempotent absent-primary clear
        self.assert_empty_chat()
        self.adapter = self.other()
        self.assert_empty_chat()
        self.save(275)
        self.check_healthy(275, 1)
        self.adapter.memory.forget()
        self.assert_empty_chat()

    def test_failed_clear_preserves_observation_and_primary(self):
        self.save(125)
        self.check_healthy(125, 1)
        memory = self.adapter.memory
        path = Path(memory.filepath)
        before = path.read_bytes()
        digest = memory._primary_digest
        with patch("project_guardian.memory.os.remove", side_effect=PermissionError("fixture denied")):
            with self.assertRaises(PermissionError):
                memory.forget()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(memory._primary_digest, digest)
        self.assertTrue(memory._observed_primary_present)
        self.check_healthy(125, 1)
        # Even a false-success remove must not publish a clear.
        with patch("project_guardian.memory.os.remove", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "clear"):
                memory.forget()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(memory._primary_digest, digest)
        self.assertTrue(memory._observed_primary_present)
        self.check_healthy(125, 1)

    def test_observed_then_missing_cannot_be_reclassified_by_clear_or_reload(self):
        primary = Path(self.adapter.memory.filepath)
        self.assertFalse(primary.exists())
        creator = self.other()
        res = creator.handle("POST", self.facts,
                             {"X-Elysia-Identity":"dashboard-operator","X-Elysia-Token":"offline"},
                             {"statement":"The saved price for Atlas was $125."})
        self.assertEqual(res.status, 201)
        self.check_healthy(125, 1)
        memory = self.adapter.memory
        self.assertIsNone(memory._primary_digest)
        self.assertTrue(memory._observed_primary_present)
        primary.unlink()  # unexplained disappearance on disposable fixture
        with self.assertRaises(RuntimeError):
            memory.forget()
        self.assertTrue(memory._observed_primary_present)
        self.assertEqual(self.check_unavailable(), [])
        memory.load()
        self.assertTrue(memory.persistence_blocked)
        self.assertTrue(memory._observed_primary_present)
        self.assertEqual(self.check_unavailable(), [])

    def test_stale_clear_cannot_delete_newer_primary(self):
        source = self.save(125)
        self.check_healthy(125, 1)
        self.correct(self.other(), source)
        memory = self.adapter.memory
        primary = Path(memory.filepath)
        before = primary.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "stale writer blocked"):
            memory.forget()
        self.assertTrue(memory.persistence_blocked)
        self.assertTrue(memory._observed_primary_present)
        self.assertEqual(primary.read_bytes(), before)
        self.assertEqual(self.check_unavailable(), [])
        self.assertEqual(self.other().current_fact_snapshots()[0]["revision"], 2)


    def test_local_clear_during_generation_rejects_old_reply(self):
        self.save(125)
        self.check_healthy(125, 1)
        prompt = self.check_unavailable(during=self.adapter.memory.forget)
        self.assertEqual(prompt[0]["evidence"][0]["revision"], 1)
        self.assert_empty_chat()

    def test_other_adapter_clear_is_unexplained_to_stale_reader(self):
        self.save(125)
        self.check_healthy(125, 1)
        peer = self.other()
        peer.memory.forget()
        self.assertEqual(self.check_unavailable(), [])
        self.assertTrue(self.adapter.memory._observed_primary_present)
        self.adapter = peer
        self.assert_empty_chat()
        self.adapter = self.other()
        self.assert_empty_chat()

    def test_detached_observed_disappearance_fences_stale_creation(self):
        primary = Path(self.adapter.memory.filepath)
        creator = self.other()
        res = creator.handle("POST", self.facts,
                             {"X-Elysia-Identity":"dashboard-operator","X-Elysia-Token":"offline"},
                             {"statement":"The saved price for Atlas was $125."})
        self.assertEqual(res.status, 201)
        self.check_healthy(125, 1)
        self.assertIsNone(self.adapter.memory._primary_digest)
        primary.unlink()
        response = self.adapter.handle("POST", self.facts,
                                {"X-Elysia-Identity":"dashboard-operator","X-Elysia-Token":"offline"},
                                {"statement":"Must not recreate missing primary."})
        self.assertEqual(response.status, 503)
        self.assertEqual(response.body["error"], "persistence_unavailable")
        self.assertFalse(primary.exists())
        self.assertTrue(self.adapter.memory.persistence_blocked)
        self.assertEqual(self.check_unavailable(), [])


if __name__ == "__main__":
    unittest.main()
