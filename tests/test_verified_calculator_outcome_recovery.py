"""Actual contained execute callback, durable outcome interruption and retry."""
import ast
import hashlib
import json
import os
from pathlib import Path
import tempfile
import subprocess
import shutil
import types
import unittest
from unittest.mock import patch

from project_guardian import conversation_continuity as cc
from project_guardian import local_memory_chat as chat

ROOT = Path(__file__).resolve().parents[1]
EID = "exec_bbbbbbbbbbbbbbbb"

class CalculatorRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = ROOT / "project_guardian/ui_control_panel.py"
        names = {"api_execute_task_step", "api_composition_outcome_feedback", "api_conversation_detail"}
        methods = [n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                   if isinstance(n, ast.FunctionDef) and n.name in names]
        for node in methods:
            node.decorator_list=[]
        cls.code=compile(ast.Module(methods,type_ignores=[]),str(path),"exec")

    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store=cc.ConversationStore(cc.resolve_conversation_root(self.root))
        self.body={}
        self.request=types.SimpleNamespace(remote_addr="127.0.0.1",method="POST",
            get_json=lambda **kwargs:dict(self.body))
        self.panel=types.SimpleNamespace(_contained_startup_active=lambda:True,
            _conversation_store=lambda:self.store)
        self.scope={"request":self.request,"jsonify":lambda x:x,"self":self.panel,
                    "_is_loopback_addr":lambda x:x=="127.0.0.1"}
        exec(self.code,self.scope)
        for target in ("socket.create_connection","socket.socket.connect","http.client.HTTPConnection.connect"):
            blocked=self.enterContext(patch(target,side_effect=AssertionError("offline only")))
            self.addCleanup(blocked.assert_not_called)

    def seed(self):
        cid=self.store.create(objective="Fictional workshop labor",
            completion_condition="verified labor amount")["conversation_id"]
        saved=self.store.commit_operator_task_state(cid,expected_revision=0,
            outstanding_steps=["Calculate labor","Review materials"],next_safe_action="Calculate labor")
        step=saved["conversation"]["task_steps"][0]["step_id"]
        bound=self.store.bind_operator_step(cid,step_id=step,expected_revision=1,
            capability="calculator.labor",arguments={"hourly_rate_usd":"35","painters":2,"days":3,"hours_per_day":8})
        return cid,step,bound["checkpoint"]["revision"]

    def execute(self,task,eid=EID,calc=True,record=True,recovery=False):
        cid,step,rev=task
        self.body={"execution_id":eid,"expected_revision":rev,
                   "authorize_calculator":calc,"authorize_record_completion":record}
        if recovery: self.body["recover_calculator_feedback_only"]=True
        result=self.scope["api_execute_task_step"](cid,step)
        return result if isinstance(result,tuple) else (result,200)

    def entries(self):
        self.request.method="GET"
        result=self.scope["api_composition_outcome_feedback"]()
        self.request.method="POST"
        self.assertTrue(result["success"],result)
        return result["store"]["entries"]

    def fail_outcome_replace(self):
        target=self.store.outcome_store.path
        real=os.replace
        def replace(src,dst):
            if Path(dst)==target:raise OSError("synthetic outcome replacement interruption")
            return real(src,dst)
        return patch("os.replace",side_effect=replace)

    def reopen(self):
        self.store=cc.ConversationStore(cc.resolve_conversation_root(self.root))

    def test_failed_write_then_reopen_retry_no_execution_replay(self):
        prior_task=self.seed()
        prior,status=self.execute(prior_task,"exec_aaaaaaaaaaaaaaaa")
        self.assertEqual(status,200)
        old=self.entries()
        self.assertEqual(len(old),1)
        task=self.seed()
        with self.fail_outcome_replace():
            initial,status=self.execute(task)
        self.assertEqual(status,200)
        self.assertTrue(initial["verified"])
        self.assertEqual(initial["receipt"]["result"],"1680")
        self.assertEqual(self.entries(),old)
        self.reopen()
        cid,step,rev=task
        before=(self.store._conv_path(cid).read_bytes(),self.store._checkpoint_path(cid).read_bytes())
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
            with self.fail_outcome_replace():
                pending,status=self.execute(task)
            self.assertEqual(status,200)
            self.assertEqual(self.entries(),old)
            recovered,status=self.execute(task)
            self.assertEqual(status,200)
            self.assertTrue(recovered["idempotent"])
            entries=self.entries()
            self.assertEqual(len(entries),2,entries)
            self.assertEqual(entries[0],old[0])
            self.assertEqual(entries[1]["receipt_id"],EID)
            self.assertEqual(entries[1]["task_instance_id"],cid)
            self.assertTrue(entries[1]["success"])
            self.assertEqual(entries[1]["provenance"],"host_verified_receipt")
            self.assertEqual(recovered["outcome_feedback_status"],"recorded")
            self.assertEqual(initial["outcome_feedback_status"],"pending")
            self.assertEqual(pending["outcome_feedback_status"],"pending")
            self.assertEqual(recovered["receipt"],initial["checkpoint"]["last_execution_receipt"])
            self.reopen()
            again,status=self.execute(task)
            self.assertEqual(status,200)
            self.assertEqual(again["outcome_feedback_status"],"recorded")
            self.assertEqual(self.entries(),entries)
        self.assertEqual((self.store._conv_path(cid).read_bytes(),self.store._checkpoint_path(cid).read_bytes()),before)
        self.assertEqual(recovered["checkpoint"]["revision"],rev+1)

    def test_unauthorized_retry_and_malformed_receipt_never_credit(self):
        task=self.seed()
        with self.fail_outcome_replace():
            result,status=self.execute(task)
        self.assertEqual(status,200)
        self.reopen()
        for calc,record in ((False,True),(True,False)):
            denied,status=self.execute(task,calc=calc,record=record)
            self.assertEqual(status,403,denied)
            self.assertEqual(self.entries(),[])
        path=self.store._checkpoint_path(task[0])
        original=path.read_bytes()
        for field,value in (("verified",False),("step_id","step_000000000000"),("result","9876"),("capability","compose.synthesize")):
            checkpoint=json.loads(original)
            checkpoint["last_execution_receipt"][field]=value
            # Even a recomputed unkeyed checksum cannot conceal inconsistent step provenance.
            fields={k:v for k,v in checkpoint.items() if k not in {"created_utc","revision","reason","content_sha256"}}
            checkpoint["content_sha256"]=hashlib.sha256(cc._canonical(fields).encode()).hexdigest()
            path.write_text(json.dumps(checkpoint))
            rejected,status=self.execute(task)
            self.assertEqual(status,400,rejected)
            self.assertEqual(self.entries(),[])
        path.write_bytes(original)
        good,status=self.execute(task)
        self.assertEqual(status,200)
        self.assertEqual(good["outcome_feedback_status"],"recorded")

    def test_legacy_receipt_and_conflicting_credit(self):
        task=self.seed()
        with self.fail_outcome_replace():
            result,status=self.execute(task)
        self.assertEqual(status,200)
        path=self.store._checkpoint_path(task[0])
        checkpoint=json.loads(path.read_bytes())
        # Prior canonical persisted the receipt before adding outcome metadata.
        checkpoint["last_execution_receipt"].pop("outcome",None)
        fields={k:v for k,v in checkpoint.items() if k not in {"created_utc","revision","reason","content_sha256"}}
        checkpoint["content_sha256"]=hashlib.sha256(cc._canonical(fields).encode()).hexdigest()
        path.write_text(json.dumps(checkpoint))
        self.reopen()
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
            result,status=self.execute(task)
        self.assertEqual(status,200)
        self.assertEqual(result["outcome_feedback_status"],"recorded")
        self.assertNotIn("outcome",result["receipt"])
        entries=self.entries()
        self.assertEqual(len(entries),1)
        # An execution ID collision from a different task cannot steal credit.
        other=self.seed()
        result,status=self.execute(other)
        self.assertEqual(status,200)
        self.assertEqual(result["outcome_feedback_status"],"pending")
        self.assertEqual(self.entries(),entries)

    def test_already_committed_and_corrected_step_no_duplicate(self):
        task=self.seed()
        first,status=self.execute(task)
        self.assertEqual(status,200)
        entries=self.entries()
        self.assertEqual(len(entries),1)
        self.reopen()
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")),patch.object(
                self.store.outcome_store,"ingest_receipt",side_effect=AssertionError("already recorded")) as ingest:
            retry,status=self.execute(task)
            self.assertEqual(status,200)
            self.assertEqual(retry["outcome_feedback_status"],"recorded")
            ingest.assert_not_called()
        self.assertEqual(self.entries(),entries)
        cid,step,rev=task
        reopened=self.store.reopen_operator_step(cid,step_id=step,expected_revision=rev+1)
        stale,status=self.execute(task)
        self.assertEqual(status,409)
        reused,status=self.execute((cid,step,reopened["checkpoint"]["revision"]))
        self.assertEqual(status,400)
        self.assertEqual(self.entries(),entries)
        self.assertEqual(self.store.get(cid)["task_steps"][0]["status"],"pending")

    def detail(self,cid):
        self.request.method="GET"
        try:
            return self.scope["api_conversation_detail"](cid)
        finally:
            self.request.method="POST"

    def test_dashboard_recovery_projection_and_explicit_retry(self):
        task=self.seed()
        cid,step,rev=task
        with self.fail_outcome_replace():
            initial,status=self.execute(task,eid=None)
        self.assertEqual(status,200)
        eid=initial["receipt"]["execution_id"]
        self.reopen()
        before=(self.store._conv_path(cid).read_bytes(),
                self.store._checkpoint_path(cid).read_bytes(),
                self.store.outcome_store.path.read_bytes())
        detail=self.detail(cid)
        self.assertEqual(detail["calculator_learning_feedback"], {
            step:{"status":"pending","execution_id":eid,"expected_revision":rev}})
        self.assertEqual(before,(self.store._conv_path(cid).read_bytes(),
            self.store._checkpoint_path(cid).read_bytes(),self.store.outcome_store.path.read_bytes()))
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
            for calc,record in ((False,True),(True,False)):
                denied,status=self.execute(task,eid,calc,record,recovery=True)
                self.assertEqual(status,403)
            recovered,status=self.execute(task,eid,recovery=True)
            self.assertEqual(status,200)
            self.assertFalse(recovered["executed"])
            self.assertTrue(recovered["verified"])
            self.assertEqual(recovered["outcome_feedback_status"],"recorded")
            self.assertEqual(self.detail(cid)["calculator_learning_feedback"],{step:{"status":"recorded"}})
            self.reopen()
            repeated,status=self.execute(task,eid,recovery=True)
            self.assertEqual(status,200)
            self.assertEqual(len(self.entries()),1)
        self.assertEqual(before[:2],(self.store._conv_path(cid).read_bytes(),self.store._checkpoint_path(cid).read_bytes()))
        reopened=self.store.reopen_operator_step(cid,step_id=step,expected_revision=rev+1)
        current=(cid,step,reopened["checkpoint"]["revision"])
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
            for bad_id in (eid,None,"exec_cccccccccccccccc"):
                rejected,status=self.execute(current,bad_id,recovery=True)
                self.assertGreaterEqual(status,400)
        self.assertEqual(len(self.entries()),1)

    def test_dashboard_missing_conflicting_and_corrupt_evidence_is_unavailable(self):
        task=self.seed()
        cid,step,rev=task
        with self.fail_outcome_replace():
            self.execute(task)
        path=self.store.outcome_store.path
        original=path.read_bytes()
        path.write_text("broken evidence")
        self.assertEqual(self.detail(cid)["calculator_learning_feedback"],{step:{"status":"unavailable"}})
        self.assertEqual(path.read_text(),"broken evidence")
        denied,status=self.execute(task,recovery=True)
        self.assertGreaterEqual(status,400)
        self.assertEqual(path.read_text(),"broken evidence")
        path.write_bytes(original)
        checkpoint=self.store._checkpoint_path(cid)
        saved=checkpoint.read_bytes()
        altered=json.loads(saved)
        altered.pop("last_execution_receipt")
        checkpoint.write_text(json.dumps(altered))
        self.assertEqual(self.detail(cid)["calculator_learning_feedback"],{step:{"status":"unavailable"}})
        altered=json.loads(saved)
        altered["revision"]="invalid"
        checkpoint.write_text(json.dumps(altered))
        denied,status=self.execute(task,recovery=True)
        self.assertGreaterEqual(status,400)
        checkpoint.write_bytes(saved)
        for bad_revision in (True, float(rev), str(rev)):
            denied,status=self.execute((cid,step,bad_revision),recovery=True)
            self.assertGreaterEqual(status,400)
        other=self.seed()
        self.execute(other)
        self.assertEqual(self.detail(cid)["calculator_learning_feedback"],{step:{"status":"unavailable"}})

    @unittest.skipUnless(shutil.which("node"), "Node required for embedded dashboard round trip")
    def test_actual_dashboard_request_round_trip_after_interruption(self):
        task=self.seed()
        cid,step,rev=task
        with self.fail_outcome_replace():
            initial,status=self.execute(task,eid=None)
        self.assertEqual(status,200)
        self.reopen()
        def render():
            response=subprocess.run(
                ["node","tests/test_calculator_learning_recovery_ui.js","--bridge"],
                cwd=ROOT,input=json.dumps(self.detail(cid)),text=True,capture_output=True,check=True)
            return json.loads(response.stdout)
        request=render()
        self.assertEqual(request["url"],f"/api/conversations/{cid}/task-steps/{step}/execute")
        self.body=request["body"]
        self.assertEqual(self.body["execution_id"],initial["receipt"]["execution_id"])
        self.assertEqual(self.body["expected_revision"],rev)
        before=self.store._checkpoint_path(cid).read_bytes()
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
            recovered=self.scope["api_execute_task_step"](cid,step)
        self.assertTrue(recovered["success"])
        self.assertFalse(recovered["executed"])
        self.assertEqual(recovered["outcome_feedback_status"],"recorded")
        self.reopen()
        self.assertEqual(render(),{"recorded":True})
        self.assertEqual(len(self.entries()),1)
        self.assertEqual(before,self.store._checkpoint_path(cid).read_bytes())

    @unittest.skipUnless(shutil.which("node"), "Node required for embedded dashboard round trip")
    def test_damaged_matching_credit_is_unavailable_without_repair(self):
        task=self.seed()
        cid,step,rev=task
        result,status=self.execute(task)
        self.assertEqual(status,200)
        self.assertEqual(result["outcome_feedback_status"],"recorded")
        path=self.store.outcome_store.path
        original=path.read_bytes()
        credit=json.loads(original)["entries"][0]
        key=credit["comparison_key"]
        self.assertEqual(self.store.outcome_store.stats_for("calculator.labor",comparison_key=key)["sample_size"],1)
        before=(self.store._conv_path(cid).read_bytes(),self.store._checkpoint_path(cid).read_bytes())
        def render(detail):
            response=subprocess.run(
                ["node","tests/test_calculator_learning_recovery_ui.js","--bridge"],
                cwd=ROOT,input=json.dumps(detail),text=True,capture_output=True,check=True)
            return json.loads(response.stdout)
        self.assertEqual(render(self.detail(cid)),{"recorded":True})
        # Every persisted field is required, even when its legitimate value is null.
        mutations=[("missing "+k,lambda e,k=k:e.pop(k)) for k in credit]
        mutations += [
            ("different comparison key",lambda e:e.update(comparison_key="ck_"+"0"*16)),
            ("different entry ID",lambda e:e.update(entry_id="out_"+"0"*20)),
            ("different class",lambda e:e.update(task_class="grounded_synthesis")),
            ("not eligible",lambda e:e.update(counts_toward_reliability=False)),
            ("forged numeric true",lambda e:e.update(counts_toward_reliability=1)),
            ("incomplete context",lambda e:e["strategy_context"].update(context_complete=False)),
            ("wrong completion condition",lambda e:e["strategy_context"].update(completion_condition="other")),
            ("wrong verification",lambda e:e["strategy_context"].update(verification_mode="source_span")),
            ("unmet completion",lambda e:e["strategy_context"].update(completion_condition_met=False)),
            ("missing context field",lambda e:e["strategy_context"].pop("input_structure")),
            ("invalid timestamp",lambda e:e.update(created_utc="broken")),
            ("invalid duration",lambda e:e.update(duration_ms=-1)),
        ]
        def coherent_alternate_context(entry):
            from project_guardian.composition_outcome_feedback import comparison_key_for, _entry_id
            entry["strategy_context"]["verification_mode"]="source_span"
            ctx=dict(entry["strategy_context"],task_class=entry["task_class"])
            entry["comparison_key"]=comparison_key_for(ctx)
            entry["entry_id"]=_entry_id(entry["receipt_id"],entry["capability"],
                                        entry["task_class"],True,entry["comparison_key"])
        mutations.append(("internally coherent wrong comparison",coherent_alternate_context))
        mutations.append(("wrong receipt ID with matching entry ID",lambda e:e.update(receipt_id="exec_"+"0"*16)))
        mutations.sort(key=lambda x:x[0]!="missing comparison_key")
        for label,damage in mutations:
            with self.subTest(label=label):
                raw=json.loads(original)
                damage(raw["entries"][0])
                path.write_text(json.dumps(raw))
                damaged=path.read_bytes()
                self.reopen()
                if label=="missing comparison_key":
                    self.assertEqual(self.store.outcome_store.stats_for("calculator.labor",comparison_key=key)["sample_size"],0)
                with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")),patch.object(
                        self.store.outcome_store,"ingest_receipt",side_effect=AssertionError("credit overwrite")) as ingest:
                    detail=self.detail(cid)
                    self.assertEqual(render(detail),{"unavailable":True})
                    self.assertEqual(detail["calculator_learning_feedback"],{step:{"status":"unavailable"}})
                    rejected,status=self.execute(task,recovery=True)
                    self.assertEqual(status,400)
                    self.assertIn("unavailable",rejected["error"])
                    self.assertEqual(rejected["outcome_feedback_status"],"unavailable")
                    self.assertFalse(rejected["executed"])
                    ingest.assert_not_called()
                self.assertEqual(path.read_bytes(),damaged)
                self.assertEqual(before,(self.store._conv_path(cid).read_bytes(),self.store._checkpoint_path(cid).read_bytes()))
        path.write_bytes(original)
        self.reopen()
        self.assertEqual(render(self.detail(cid)),{"recorded":True})
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
            result,status=self.execute(task,recovery=True)
        self.assertEqual(status,200)
        self.assertEqual(result["outcome_feedback_status"],"recorded")
        self.assertEqual(path.read_bytes(),original)
