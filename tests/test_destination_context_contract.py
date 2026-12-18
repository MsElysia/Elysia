"""Contained local-context destination boundary, entirely synthetic/offline."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from project_guardian import local_memory_chat as chat
import test_structured_memory_answer as fixtures

PRIVATE = (
    "synthetic-credential-4417", "synthetic-private-address-4417",
    "synthetic-medical-record-4417", "synthetic-project-code-4417",
    "synthetic-history-4417", "synthetic-task-4417", "synthetic-tool-4417",
    "synthetic-store-path-4417", "synthetic-source-hash-4417",
)
HEADERS = {"X-Elysia-Identity": "dashboard-operator", "X-Elysia-Token": "offline"}

def grant(*extra):
    return chat.ManualAuthorization("offline-request", True, True,
        frozenset(("local.chat", "memory.read", *extra)))

def synthetic_messages():
    return [
        {"role":"system","content":"Host instructions"},
        {"role":"user","content":chat.canonical({
            "question": PRIVATE[0],
            "context_bundle": {"schema":"elysia.local-context.v1",
                "evidence":[{"text":PRIVATE[1], "metadata":PRIVATE[2],
                             "project":PRIVATE[3], "source_sha256":PRIVATE[8]}],
                "memory_store":{"filepath":PRIVATE[7]}},
            "recent_conversation":[{"role":"user","content":PRIVATE[4]}],
            "continuity":{"task":PRIVATE[5]}, "capabilities":[{"name":PRIVATE[6]}],
        })},
        {"role":"assistant","content":PRIVATE[2]},
        {"role":"user","content":PRIVATE[6]},
    ]

class DestinationContract(unittest.TestCase):
    def setUp(self):
        for target in ("socket.create_connection","socket.socket.connect",
                       "http.client.HTTPConnection.connect"):
            blocked=self.enterContext(patch(target,side_effect=AssertionError("offline only")))
            self.addCleanup(blocked.assert_not_called)

    def test_destination_switch_and_retry_default_deny(self):
        messages=synthetic_messages()
        calls={"local-ollama":[], "openai":[], "openrouter":[]}
        def attempt(destination, policy, rows):
            # Deliberately fake adapters. No provider imports or transports.
            projected=chat.project_context_for_destination(destination, policy, rows)
            calls[destination].append(chat.canonical(projected))
            if destination == "local-ollama":
                raise RuntimeError("synthetic primary adapter unavailable")
        with self.assertRaisesRegex(RuntimeError,"synthetic primary adapter unavailable"):
            attempt("local-ollama",grant(),messages)
        before=calls["local-ollama"][0]
        self.assertEqual(before,chat.canonical(messages))
        for destination in ("openai","openrouter","openai","openrouter"):
            for rows in (messages, messages+[{"role":"assistant","content":PRIVATE[0]}]):
                # Neither a local grant nor invented remote scopes can authorize export.
                with self.assertRaisesRegex(chat.ChatBoundaryError,"remote context disclosure denied") as denied:
                    attempt(destination,grant("cloud.chat","openai.context","openrouter.context"),rows)
                self.assertFalse(any(value in str(denied.exception) for value in PRIVATE))
        self.assertEqual(calls["openai"],[])
        self.assertEqual(calls["openrouter"],[])
        self.assertEqual(chat.canonical(messages),before)
        projected=chat.project_context_for_destination("local-ollama",grant(),messages)
        projected[0]["content"]="modified by fake adapter"
        self.assertEqual(chat.canonical(messages),before)

    def test_adapter_attempt_switch_failure_and_retry(self):
        rows=synthetic_messages()
        original=chat.canonical(rows)
        models=("fixture-local-one","fixture-local-two")
        local=[chat.LocalOllama(name) for name in models]
        calls=[];projections=[];fail=[True]

        class FakeOpenAI:
            def generate(self,*args,**kwargs):
                raise AssertionError("denied OpenAI adapter invoked")
        class FakeOpenRouter:
            def generate(self,*args,**kwargs):
                raise AssertionError("denied OpenRouter adapter invoked")

        def wire_for(name):
            def offline(method,path,payload=None):
                if path=="/api/tags":return {"models":[{"name":name}]}
                if path=="/api/show":return {"model_info":{"general.architecture":"fixture"}}
                if path=="/api/chat":
                    calls.append((name,chat.canonical(payload["messages"]),payload["format"]))
                    self.assertEqual(payload["model"],name)
                    if fail[0]:
                        fail[0]=False
                        raise chat.ChatBoundaryError("synthetic local inference failure")
                    # Mutate received envelope to prove subsequent projections are detached.
                    payload["messages"][0]["content"]="adapter mutated its copy"
                    return {"done":True,"model":name,"message":{"content":'{"answer":"fixture"}'}}
                raise AssertionError(path)
            return offline

        project=chat.project_context_for_destination
        def observe(destination,policy,messages):
            projections.append(destination)
            return project(destination,policy,messages)
        with patch.object(chat,"project_context_for_destination",side_effect=observe),patch.object(
                local[0],"_request",side_effect=wire_for(models[0])),patch.object(
                local[1],"_request",side_effect=wire_for(models[1])):
            with self.assertRaisesRegex(chat.ChatBoundaryError,"synthetic local inference failure"):
                chat.invoke_context_adapter("local-ollama",grant(),rows,local[0])
            for dest,adapter in (("openai",FakeOpenAI()),("openrouter",FakeOpenRouter()),
                                 ("openai",FakeOpenAI())):
                with self.assertRaisesRegex(chat.ChatBoundaryError,"remote context disclosure denied") as error:
                    chat.invoke_context_adapter(dest,grant("cloud.chat"),rows,adapter)
                self.assertFalse(any(marker in str(error.exception) for marker in PRIVATE))
            for model in (local[0],local[1]):
                self.assertEqual(chat.invoke_context_adapter("local-ollama",grant(),rows,model),
                                 '{"answer":"fixture"}')
        self.assertEqual(projections,["local-ollama","openai","openrouter","openai","local-ollama","local-ollama"])
        self.assertEqual(calls,[(models[0],original,"json"),(models[0],original,"json"),(models[1],original,"json")])
        self.assertEqual(chat.canonical(rows),original)

    def test_adapter_invalid_identity_never_reads_or_invokes(self):
        class Untouchable:
            def __getattribute__(self,name):
                raise AssertionError("adapter attributes accessed")
        class Unreadable:
            def __iter__(self):
                raise AssertionError("denied payload inspected")
            def __repr__(self):
                raise AssertionError("denied payload logged")
        adapter=Untouchable()
        for dest in ("openai","openrouter","",None,{}, "ollama", PRIVATE[0]):
            with self.subTest(dest=dest):
                with self.assertRaises(chat.ChatBoundaryError) as error:
                    chat.invoke_context_adapter(dest,grant(),Unreadable(),adapter)
                self.assertNotIn(PRIVATE[0],str(error.exception))
        # An arbitrary or subclassed adapter cannot claim the allowed identity.
        for impostor in (adapter,type("Subclass",(chat.LocalOllama,),{})("fixture")):
            with self.assertRaisesRegex(chat.ChatBoundaryError,"strict local model required"):
                chat.invoke_context_adapter("local-ollama",grant(),Unreadable(),impostor)
        model=chat.LocalOllama("fixture")
        with patch.object(model,"_request",side_effect=AssertionError("transport invoked")) as wire:
            for policy,rows in ((None,synthetic_messages()),
                                (grant(),[{"role":"user","content":"x"*chat.PROMPT_BYTE_CAP}])):
                with self.assertRaises(chat.ChatBoundaryError):
                    chat.invoke_context_adapter("local-ollama",policy,rows,model)
            # A real local adapter labeled remote must still be refused.
            with self.assertRaisesRegex(chat.ChatBoundaryError,"remote context disclosure denied"):
                chat.invoke_context_adapter("openai",grant(),Unreadable(),model)
            wire.assert_not_called()

    def test_malformed_destination_and_policy_fail_closed(self):
        for dest in ("", "LOCAL-OLLAMA", "ollama", "https://127.0.0.1", None, {}, PRIVATE[0]):
            with self.subTest(dest=dest):
                with self.assertRaisesRegex(chat.ChatBoundaryError,"unknown context destination") as denied:
                    chat.project_context_for_destination(dest,grant(),synthetic_messages())
                self.assertNotIn(PRIVATE[0],str(denied.exception))
        for malformed in (None, {}, object(),
                chat.ManualAuthorization("",True,True,frozenset(("local.chat","memory.read"))),
                chat.ManualAuthorization("offline",True,True,"local.chat memory.read"),
                chat.ManualAuthorization("offline",1,True,frozenset(("local.chat","memory.read"))),
                chat.ManualAuthorization("offline",True,False,frozenset(("local.chat","memory.read"))),
                chat.ManualAuthorization("offline",True,True,frozenset(("local.chat",)))):
            with self.subTest(policy=type(malformed)):
                with self.assertRaises(chat.ChatBoundaryError):
                    chat.project_context_for_destination("local-ollama",malformed,synthetic_messages())
                with self.assertRaises(chat.ChatBoundaryError):
                    chat.project_context_for_destination("openai",malformed,synthetic_messages())

    def test_denial_does_not_inspect_or_serialize_payload_and_local_budget(self):
        class NeverInspect:
            def __iter__(self):
                raise AssertionError("denied payload inspected")
            def __repr__(self):
                raise AssertionError("denied payload logged")
        for dest in ("openai","openrouter","unknown"):
            with self.assertRaises(chat.ChatBoundaryError):
                chat.project_context_for_destination(dest,grant(),NeverInspect())
        for rows in ([], [{"role":"user","content":None}],
                     [{"role":"user","content":"hello","metadata":PRIVATE[0]}],
                     [{"role":"user","content":"x"*chat.PROMPT_BYTE_CAP}]):
            with self.assertRaises(chat.ChatBoundaryError):
                chat.project_context_for_destination("local-ollama",grant(),rows)

class ActualContainedContract(unittest.TestCase):
    setUpClass=classmethod(fixtures.StructuredMemoryAnswerChat.setUpClass.__func__)
    setUp=fixtures.StructuredMemoryAnswerChat.setUp
    store=fixtures.StructuredMemoryAnswerChat.store
    save=fixtures.StructuredMemoryAnswerChat.save
    ask_wire=fixtures.StructuredMemoryAnswerChat.ask_wire
    other=fixtures.StructuredMemoryAnswerChat.other

    def test_memory_location_stays_on_host_before_digest(self):
        source = self.save(125)
        identity = self.adapter.store_identity()
        self.assertEqual(identity["filepath"], str(Path(self.adapter.memory.filepath).resolve()))
        with patch.object(self.adapter, "store_identity", return_value={
                "module": "private-module", "filepath": PRIVATE[7]}) as lookup:
            bundle = chat.build_context_from_adapter(self.adapter, fixtures.LOOKUP, HEADERS)
            lookup.assert_not_called()
        self.assertEqual(self.adapter.store_identity(), identity)
        self.assertNotIn("memory_store", bundle)
        self.assertEqual(bundle["evidence"][0]["source_id"], source)
        self.assertEqual(bundle, chat.build_context_from_adapter(self.adapter, fixtures.LOOKUP, HEADERS))
        digest = bundle.pop("bundle_sha256")
        self.assertEqual(digest, hashlib.sha256(chat.canonical(bundle).encode()).hexdigest())

    def test_fresh_model_switch_rebuilds_prompt_from_current_evidence(self):
        """Two synthetic model names, one local adapter. No provider or network."""
        source = self.save(125)
        turns = []

        def ask(name, amount, revision):
            prior_calls = len(turns)
            self.cid = self.store().create()["conversation_id"]
            self.adapter = self.other()  # reopen the same durable store
            before = Path(self.adapter.memory.filepath).read_bytes()

            def offline(method, path, payload=None):
                if (method, path) == ("GET", "/api/tags"):
                    return {"models": [{"name": name}]}
                if (method, path) == ("POST", "/api/show"):
                    return {"model_info": {"general.architecture": "fixture"}}
                if (method, path) != ("POST", "/api/chat"):
                    raise AssertionError(path)
                turns.append((payload["model"], chat.canonical(payload["messages"])))
                proposal = {"answer": f"The saved price was ${amount}.",
                            "citations": [{"source_id": source, "revision": revision}]}
                return {"done": True, "model": name,
                        "message": {"content": json.dumps(proposal)}}

            with patch.dict(os.environ, {chat.LOCAL_MODEL_ENV: name}), patch.object(
                    self.model, "_request", side_effect=offline):
                response = self.scope["_contained_local_model_chat"](
                    self.panel, fixtures.LOOKUP, operator_headers=HEADERS,
                    allow_calculator=False, conversation_id=self.cid)
            self.assertEqual(len(turns), prior_calls + 1)
            self.assertTrue(response["success"])
            self.assertEqual(response["reply"], f"The saved price was ${amount}.")
            self.assertEqual([(r["source_id"], r["revision"]) for r in response["answer_sources"]],
                             [(source, revision)])
            self.assertEqual(Path(self.adapter.memory.filepath).read_bytes(), before)
            wire = turns[-1][1]
            self.assertLessEqual(len(wire.encode("utf-8")), chat.PROMPT_BYTE_CAP)
            users = [m["content"] for m in json.loads(wire) if m["role"] == "user"]
            self.assertEqual(len(users), 1)
            payload = json.loads(users[0])
            self.assertNotIn("memory_store", payload["context_bundle"])
            self.assertNotIn(Path(self.adapter.memory.filepath).parent.name, wire)
            self.assertEqual(payload["question"], fixtures.LOOKUP)
            self.assertEqual(payload["recent_conversation"], [])
            evidence = payload["context_bundle"]["evidence"]
            self.assertEqual([(row["source_id"], row["revision"]) for row in evidence],
                             [(source, revision)])
            self.assertIn(f"${amount}", chat.canonical(evidence))
            if revision == 2:
                self.assertNotIn("$125", wire)
            return evidence

        ask("fixture-a", 125, 1)
        self.save(275, source)
        after_switch = ask("fixture-b", 275, 2)
        self.assertEqual(ask("fixture-a", 275, 2), after_switch)
        self.assertEqual([name for name, _ in turns], ["fixture-a", "fixture-b", "fixture-a"])

    def test_actual_local_context_projection_and_stale_evidence(self):
        source=self.save(125)
        question=fixtures.LOOKUP
        original=chat.project_context_for_destination
        seen=[]
        def observe(destination,policy,messages):
            result=original(destination,policy,messages)
            self.assertEqual(destination,"local-ollama")
            self.assertEqual(chat.canonical(result),chat.canonical(messages))
            seen.append(result)
            return result
        with patch.object(chat,"project_context_for_destination",side_effect=observe):
            result,_=self.ask_wire(question,lambda bundle:{
                "answer":"The saved price was $125.",
                "citations":[{"source_id":source,"revision":1}]})
        self.assertEqual(len(seen),1)
        payload=json.loads(seen[0][1]["content"])
        self.assertEqual(payload["context_bundle"]["evidence"],result["evidence_supplied"])
        self.assertEqual(payload["context_bundle"]["schema"],"elysia.local-context.v1")
        self.assertLessEqual(len(chat.canonical(seen[0]).encode()),chat.PROMPT_BYTE_CAP)
        self.assertLessEqual(len(chat.canonical(result["evidence_supplied"]).encode()),chat.EVIDENCE_BYTE_CAP)
        self.assertFalse(result["tools_executed"])
        self.save(275,source)
        # A previously projected local payload is not a permit to export stale evidence.
        for dest in ("openai","openrouter"):
            with self.assertRaises(chat.ChatBoundaryError):
                original(dest,grant(),seen[0])
        self.cid=self.store().create()["conversation_id"]
        result,_=self.ask_wire(question,lambda bundle:{
            "answer":"The saved price was $275.",
            "citations":[{"source_id":source,"revision":2}]})
        self.assertEqual(result["answer_sources"][0]["revision"],2)

    def test_actual_retry_and_tool_result_each_projected(self):
        root=Path(self.adapter.memory.filepath).parent
        folder=root/"docs";folder.mkdir()
        (folder/"atlas.txt").write_text("Atlas synthetic workshop price was 125.",encoding="utf-8")
        bundle=chat.build_context_from_adapter(self.adapter,"Search the Atlas file",HEADERS)
        # A legacy bundle also needs a fresh digest over the minimized view.
        expected_digest = bundle["bundle_sha256"]
        bundle = dict(bundle, memory_store={"filepath": PRIVATE[7]}, bundle_sha256="old")
        model=self.model("fixture")
        original=chat.project_context_for_destination
        projected=[];wire=[]
        def observe(destination,policy,messages):
            result=original(destination,policy,messages)
            projected.append(chat.canonical(result))
            return result
        def offline(method,path,payload=None):
            if path=="/api/tags":return {"models":[{"name":"fixture"}]}
            if path=="/api/show":return {"model_info":{"general.architecture":"fixture"}}
            if path=="/api/chat":
                wire.append(chat.canonical(payload["messages"]))
                proposals=[{"answer":"Skipped the search."},
                           {"tool":"local.documents.search","arguments":{"query":"Atlas"}},
                           {"answer":"Atlas synthetic workshop price was 125 (atlas.txt)."}]
                return {"done":True,"model":"fixture","message":{"content":json.dumps(proposals[len(wire)-1])}}
            raise AssertionError(path)
        with patch.object(chat,"project_context_for_destination",side_effect=observe),patch.object(
                chat,"invoke_context_adapter",wraps=chat.invoke_context_adapter) as attempts,patch.object(self.model,"_request",side_effect=offline):
            result=chat.converse_bundle(bundle,"Search the Atlas file",grant("documents.search"),model,document_folder=str(folder))
        self.assertEqual(len(attempts.call_args_list),3)
        self.assertTrue(all(call.args[0]=="local-ollama" and call.args[3] is model
                            for call in attempts.call_args_list))
        self.assertEqual(len(projected),3)
        self.assertEqual(projected,wire)
        self.assertTrue(result["document_search_verified"])
        self.assertEqual(bundle["memory_store"]["filepath"], PRIVATE[7])
        self.assertEqual(bundle["bundle_sha256"], "old")
        self.assertEqual(result["bundle_sha256"], expected_digest)
        self.assertIn(expected_digest, wire[0])
        self.assertIn(expected_digest, wire[1])
        self.assertNotIn("context_bundle", wire[2])  # document-only final answer
        for rows in wire:
            self.assertNotIn(PRIVATE[7], rows)
            self.assertNotIn("memory_store", rows)
            self.assertLessEqual(len(rows.encode()),chat.PROMPT_BYTE_CAP)
            for dest in ("openai","openrouter"):
                with self.assertRaises(chat.ChatBoundaryError):
                    original(dest,grant(),json.loads(rows))

    def test_actual_local_failure_does_not_reach_fallback_or_persist_answer(self):
        self.save(125)
        before=Path(self.adapter.memory.filepath).read_bytes()
        prior=self.store().get(self.cid)["messages"]
        original=chat.project_context_for_destination
        with patch.object(chat,"project_context_for_destination",wraps=original) as gate,patch.object(
                self.model,"_request",side_effect=chat.ChatBoundaryError("local model unavailable")) as wire:
            response=self.scope["_contained_local_model_chat"](
                self.panel, fixtures.LOOKUP, operator_headers=HEADERS,
                allow_calculator=False, conversation_id=self.cid)
        self.assertEqual(response[1],503)
        self.assertFalse(response[0]["success"])
        self.assertEqual([call.args[0] for call in gate.call_args_list],["local-ollama"])
        wire.assert_called_once_with("GET","/api/tags")
        history=self.store().get(self.cid)["messages"]
        self.assertEqual(history[:len(prior)],prior)
        self.assertEqual([(m["role"],m["content"]) for m in history[len(prior):]],
                         [("user",fixtures.LOOKUP)])
        self.assertEqual(Path(self.adapter.memory.filepath).read_bytes(),before)

    def test_production_gate_stays_exact_and_tools_are_not_granted(self):
        class FakeRemote:
            def generate(self,*args,**kwargs):
                raise AssertionError("remote adapter must not be called")
        bundle=chat.build_context_from_adapter(self.adapter,"Search the Atlas file",HEADERS)
        for model in (FakeRemote(),type("Subclass",(self.model,),{})("fixture")):
            with self.assertRaisesRegex(chat.ChatBoundaryError,"strict local model required"):
                chat.converse_bundle(bundle,"Search the Atlas file",grant(),model)
        result,_=self.ask_wire("Search the Atlas file",lambda _: {
            "tool":"local.documents.search","arguments":{"query":"Atlas"}})
        self.assertFalse(result["tools_executed"])
        self.assertIn("did not authorize",result["reply"])
