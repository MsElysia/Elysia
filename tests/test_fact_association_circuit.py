"""Actual embedded fact JavaScript payload -> authenticated adapter -> reopened chat."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
import test_structured_memory_answer as fixtures

ROOT = Path(__file__).resolve().parents[1]
FIELD = "approved_semantic_links_v1"
HEADERS = {"X-Elysia-Identity":"dashboard-operator","X-Elysia-Token":"offline"}
STATEMENT = "Warehouse clerk selected amber packaging."
REPLACEMENT = "Warehouse clerk selected silver packaging."
ALIAS = "shipping wrap"
LOOKUP = "Which shipping wrap did we decide on?"
LINK = {"concept":"packaging_choice","aliases":[ALIAS],"state":"selected_existing"}

class FactAssociationCircuit(unittest.TestCase):
    setUpClass = classmethod(fixtures.StructuredMemoryAnswerChat.setUpClass.__func__)
    setUp = fixtures.StructuredMemoryAnswerChat.setUp
    store = fixtures.StructuredMemoryAnswerChat.store
    other = fixtures.StructuredMemoryAnswerChat.other

    def form(self, mode, statement, fact=None, approve=True, project=""):
        args={"mode":mode,"statement":statement,"fact":fact,"approve":approve,
              "concept":LINK["concept"],"alias":ALIAS,"project":project}
        value=subprocess.check_output(["node","tests/test_fact_association_ui.js","--emit"],
                                      cwd=ROOT,input=json.dumps(args),text=True)
        calls=json.loads(value)
        self.assertEqual(len(calls),1,calls)
        return calls[0]

    def write(self, call, status):
        result=self.adapter.handle("POST",call["url"],call["headers"],call["body"])
        self.assertEqual(result.status,status,result.body)
        if status in (200,201):
            self.assertTrue(result.body["persistence_verified"])
            return result.body["fact"]
        return result.body

    def ask(self, model, question, fact, expected):
        self.adapter=self.other()
        self.cid=self.store().create()["conversation_id"]
        source=fact["fact_id"]
        before=Path(self.adapter.memory.filepath).read_bytes()
        captured=[]
        def wire(method,path,payload=None):
            if path=="/api/tags":return {"models":[{"name":model}]}
            if path=="/api/show":
                self.assertEqual(payload["model"],model)
                return {"model_info":{"general.architecture":"fixture"}}
            if path=="/api/chat":
                self.assertEqual(payload["model"],model)
                bundle=json.loads(payload["messages"][1]["content"])["context_bundle"]
                captured.append(bundle)
                answer=({"answer":fact["statement"],"citations":[{"source_id":source,"revision":fact["revision"]}]}
                        if bundle["evidence"] else {"answer":"No matching evidence."})
                return {"done":True,"model":model,"message":{"content":json.dumps(answer)}}
            raise AssertionError((method,path))
        with patch.dict(os.environ,ELYSIA_LOCAL_MODEL=model),patch.object(self.model,"_request",side_effect=wire):
            result=self.scope["_contained_local_model_chat"](self.panel,question,operator_headers={"X-Elysia-Identity":"dashboard-operator", "X-Elysia-Token":self.panel._dashboard_operator_token()},allow_calculator=False,conversation_id=self.cid)
        self.assertTrue(result["success"],result)
        self.assertEqual(len(captured),1)
        self.assertEqual(result["evidence_supplied"],captured[0]["evidence"])
        self.assertEqual(Path(self.adapter.memory.filepath).read_bytes(),before)
        self.assertFalse(result["tools_executed"]);self.assertFalse(result["memory_written"])
        saved=self.store().get(self.cid)["messages"][-1]
        self.assertEqual(saved["content"],result["reply"])
        if expected:
            refs=result["evidence_supplied"]
            self.assertEqual([(r["source_id"],r["revision"]) for r in refs],[(source,fact["revision"])])
            self.assertEqual(refs[0]["source_sha256"],hashlib.sha256(fact["statement"].encode()).hexdigest())
            self.assertEqual(result["answer_sources"][0]["revision"],fact["revision"])
            self.assertEqual(saved["source_references"][0]["revision"],str(fact["revision"]))
            if question==LOOKUP:
                self.assertEqual(refs[0]["matched_tokens"],[])
                self.assertEqual(refs[0]["recall_reasons"][0]["matched_alias"],ALIAS)
        else:
            self.assertFalse(result["evidence_supplied"]);self.assertFalse(result["answer_sources"])

    def test_normal_save_approved_alias(self):
        fact=self.write(self.form("save",STATEMENT),201)
        self.ask("llama3.2:3b","What amber packaging did the warehouse clerk select?",fact,True)
        for model in ("llama3.2:3b","qwen3:4b"):self.ask(model,LOOKUP,fact,True)

    def test_normal_correction_reapproval_and_untagged_revision(self):
        response=self.adapter.handle("POST",self.facts,HEADERS,{"statement":STATEMENT,FIELD:[LINK]})
        self.assertEqual(response.status,201)
        initial=response.body["fact"]
        self.ask("llama3.2:3b",LOOKUP,initial,True)
        call=self.form("correct",REPLACEMENT,initial)
        current=self.write(call,200)
        self.assertEqual(current["revision"],2)
        self.ask("llama3.2:3b","What silver packaging did the warehouse clerk select?",current,True)
        for model in ("llama3.2:3b","qwen3:4b"):self.ask(model,LOOKUP,current,True)
        plain=self.write(self.form("correct","Warehouse clerk selected golden packaging.",current,approve=False),200)
        self.assertEqual(plain["revision"],3)
        self.ask("qwen3:4b",LOOKUP,plain,False)
        self.ask("llama3.2:3b","What golden packaging did the warehouse clerk select?",plain,True)
        history=self.adapter.handle("GET",self.facts+"/"+plain["fact_id"]+"/history",HEADERS).body["revisions"]
        self.assertEqual([r["revision"] for r in history],[1,2,3])
        self.assertEqual([r["current"] for r in history],[False,False,True])

    def test_stale_revision_statement_and_denied_approval(self):
        initial=self.write(self.form("save",STATEMENT),201)
        call=self.form("correct",REPLACEMENT,initial)
        # Same-instance correction while a previously reviewed request is pending.
        newer=self.adapter.handle("POST",call["url"],HEADERS,{"statement":"Warehouse clerk selected copper packaging."})
        self.assertEqual(newer.status,200)
        primary=Path(self.adapter.memory.filepath)
        before=primary.read_bytes()
        self.assertEqual(self.write(call,409)["error"],"revision_conflict")
        self.assertEqual(primary.read_bytes(),before)
        # A fresh reviewed request cannot be committed against an independently
        # advanced primary, even if this adapter's writer cache is stale.
        call=self.form("correct",REPLACEMENT,newer.body["fact"])
        external=self.other()
        res=external.handle("POST",call["url"],HEADERS,{"statement":"Warehouse clerk selected paper packaging."})
        self.assertEqual(res.status,200)
        before=primary.read_bytes()
        self.assertEqual(self.write(call,409)["error"],"writer_reopen_required")
        self.assertEqual(primary.read_bytes(),before)
        self.adapter=self.other()
        call=self.form("correct",REPLACEMENT,res.body["fact"])
        call["body"]["expected_statement"]="A different prior statement."
        self.assertEqual(self.write(call,409)["error"],"revision_conflict")
        call["body"]["expected_revision"]=True
        self.assertEqual(self.write(call,400)["error"],"invalid_request")
        call=self.form("correct",REPLACEMENT,res.body["fact"])
        call["headers"]={}
        self.assertEqual(self.write(call,401)["error"],"unauthorized")
        self.assertEqual(primary.read_bytes(),before)
        call=self.form("correct",REPLACEMENT,res.body["fact"])
        call["body"][FIELD][0]["state"]="not_approved"
        self.assertEqual(self.write(call,400)["error"],"invalid_request")
        self.assertEqual(primary.read_bytes(),before)
        # Explicit candidate proposals remain quarantined, not promoted by correction.
        call["body"][FIELD][0]["state"]="candidate_proposed"
        current=self.write(call,200)
        self.ask("qwen3:4b",LOOKUP,current,False)

    def test_project_scoped_ui_associations_and_unavailable_primary(self):
        first=self.write(self.form("save",STATEMENT,project="cedar_deck"),201)
        second=self.write(self.form("save","Warehouse clerk selected violet cartons.",project="river_deck"),201)
        self.ask("llama3.2:3b","Which shipping wrap for project cedar deck?",first,True)
        self.ask("qwen3:4b","Which shipping wrap for project river deck?",second,True)
        call=self.form("correct",REPLACEMENT,first,project="cedar_deck")
        before=Path(self.adapter.memory.filepath).read_bytes()
        with patch.object(self.adapter.memory,"verified_primary_snapshot",side_effect=RuntimeError("unavailable")):
            self.assertEqual(self.write(call,503)["error"],"persistence_unavailable")
        self.assertEqual(Path(self.adapter.memory.filepath).read_bytes(),before)
        corrected=self.write(call,200)
        self.ask("llama3.2:3b","Which shipping wrap for project cedar deck?",corrected,True)

    def test_separate_adapter_recovery(self):
        initial=self.write(self.form("save",STATEMENT),201)
        call=self.form("correct","Warehouse clerk selected golden packaging.",initial)
        external=self.other()
        changed=external.handle("POST",call["url"],HEADERS,{"statement":REPLACEMENT})
        self.assertEqual(changed.status,200)
        primary=Path(self.adapter.memory.filepath)
        before=primary.read_bytes()
        conflict=self.adapter.handle("POST",call["url"],call["headers"],call["body"])
        stale=self.adapter.handle("POST",self.facts+"/retrieve",HEADERS,{"query":"Warehouse clerk selected packaging"})
        history=self.adapter.handle("GET",self.facts+"/"+initial["fact_id"]+"/history",HEADERS)
        self.assertEqual(primary.read_bytes(),before)
        self.assertEqual(stale.status,409,stale.body)
        self.assertEqual(conflict.status,409)
        for result in (conflict,stale,history):
            self.assertEqual(result.body["error"],"writer_reopen_required")
            self.assertIn("reopen",result.body["detail"].lower())
        config={"fact":initial,"statement":call["body"]["statement"],
                "conflict":{"status":conflict.status,"data":conflict.body},
                "retrieve":{"status":stale.status,"data":stale.body}}
        subprocess.run(
            ["node","tests/test_fact_association_ui.js","--recover"],cwd=ROOT,
            input=json.dumps(config),text=True,check=True)
        self.assertEqual(primary.read_bytes(),before)
        self.adapter=self.other()
        fresh=self.adapter.handle("POST",self.facts+"/retrieve",HEADERS,{"query":"Warehouse clerk selected packaging"})
        self.assertEqual(fresh.status,200)
        current=fresh.body["matches"][0]
        self.assertEqual((current["revision"],current["statement"]),(2,REPLACEMENT))
        repaired=self.write(self.form("correct",call["body"]["statement"],current),200)
        self.assertEqual(repaired["revision"],3)
        for model in ("llama3.2:3b","qwen3:4b"):self.ask(model,LOOKUP,repaired,True)

    def test_same_adapter_revision_retry(self):
        initial=self.write(self.form("save",STATEMENT),201)
        call=self.form("correct","Warehouse clerk selected golden packaging.",initial)
        newer=self.write(self.form("correct",REPLACEMENT,initial),200)
        self.assertEqual(self.write(call,409)["error"],"revision_conflict")
        retrieved=self.adapter.handle("POST",self.facts+"/retrieve",HEADERS,{"query":"Warehouse clerk selected packaging"})
        self.assertEqual(retrieved.status,200,retrieved.body)
        self.assertEqual(retrieved.body["matches"][0]["revision"],newer["revision"])
        result=self.write(self.form("correct",call["body"]["statement"],retrieved.body["matches"][0]),200)
        self.assertEqual(result["revision"],3)

    def test_failed_observation_and_interleaved_write(self):
        initial=self.write(self.form("save",STATEMENT),201)
        call=self.form("correct","Warehouse clerk selected golden packaging.",initial)
        primary=Path(self.adapter.memory.filepath)
        before=primary.read_bytes()
        primary.write_bytes(b"not valid JSON")
        for method,path,body in (("POST",self.facts+"/retrieve",{"query":"Warehouse packaging"}),
                                 ("POST",call["url"],call["body"])):
            response=self.adapter.handle(method,path,HEADERS,body)
            self.assertEqual(response.status,503,response.body)
            self.assertEqual(primary.read_bytes(),b"not valid JSON")
        primary.write_bytes(before)
        external=self.other()
        original=self.adapter.memory.verified_primary_snapshot
        def interpose():
            evidence=original()
            response=external.handle("POST",call["url"],HEADERS,{"statement":REPLACEMENT})
            self.assertEqual(response.status,200)
            return evidence
        with patch.object(self.adapter.memory,"verified_primary_snapshot",side_effect=interpose):
            response = self.adapter.handle("POST",call["url"],HEADERS,call["body"])
            self.assertEqual(response.status, 503)
            self.assertEqual(response.body["error"], "persistence_unavailable")
            self.assertTrue(self.adapter.memory.persistence_blocked)
        self.adapter=self.other()
        result=self.adapter.handle("POST",self.facts+"/retrieve",HEADERS,{"query":"Warehouse packaging"})
        self.assertEqual(result.status,200,result.body)
        self.assertEqual([(r["revision"],r["statement"]) for r in result.body["matches"]],[(2,REPLACEMENT)])
