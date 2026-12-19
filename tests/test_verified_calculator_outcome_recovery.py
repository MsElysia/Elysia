"""Actual contained execute callback, durable outcome interruption and retry."""
import ast
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path
import tempfile
import subprocess
import shutil
import types
from typing import Optional
import unittest
from unittest.mock import patch

from project_guardian import conversation_continuity as cc
from project_guardian import local_memory_chat as chat

ROOT = Path(__file__).resolve().parents[1]
EID = "exec_bbbbbbbbbbbbbbbb"


class _JsonResponse(dict):
    """Minimal Flask jsonify response surface used by the real admission helper."""
    def get_json(self):
        return dict(self)


class CalculatorRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = ROOT / "project_guardian/ui_control_panel.py"
        routes = {"api_execute_task_step", "api_composition_outcome_feedback",
                  "api_conversation_detail", "api_composition_rank_capabilities"}
        cls.panel_methods = {
            "_contained_workflow_admission_failure", "_contained_data_admission_failure",
            "_dashboard_operator_auth_failure", "_dashboard_operator_token_matches",
            "_dashboard_operator_token", "_restricted_routes_enabled",
            "_contained_startup_active",
        }
        names = routes | cls.panel_methods | {"_normalize_loopback_addr", "_is_loopback_addr"}
        tree = ast.parse(path.read_text(encoding="utf-8"))
        methods = [n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name in names]
        constants = [n for n in tree.body if isinstance(n, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id in {
                         "_DASHBOARD_OPERATOR_IDENTITY", "_LOOPBACK_HOSTS"} for t in n.targets)]
        if {n.name for n in methods} != names or len(methods) != len(names) or len(constants) != 2:
            raise AssertionError("calculator harness must extract the current route and admission definitions")
        for node in methods:
            node.decorator_list = []
        cls.code = compile(ast.Module(constants + methods, type_ignores=[]), str(path), "exec")

    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store=cc.ConversationStore(cc.resolve_conversation_root(self.root))
        self.body={}
        self.request = types.SimpleNamespace(remote_addr="127.0.0.1", method="POST",
            get_json=lambda **kwargs: dict(self.body), headers={})
        # Only replace transport and disposable store plumbing. Bind the real
        # admission helpers and use a fresh synthetic process-local credential.
        token = secrets.token_urlsafe(32)
        self.panel = types.SimpleNamespace(
            host="127.0.0.1",
            orchestrator=types.SimpleNamespace(config={"contained_startup": True}),
            _dashboard_operator_token_value=token,
            _conversation_store=lambda: self.store,
        )
        self.scope = {"request": self.request, "jsonify": _JsonResponse, "self": self.panel,
                      "hashlib": hashlib, "hmac": hmac, "Optional": Optional,
                      "os": os, "secrets": secrets}
        exec(self.code, self.scope)
        for name in self.panel_methods:
            setattr(self.panel, name, types.MethodType(self.scope[name], self.panel))
        self.request.headers = {"X-Elysia-Identity": self.scope["_DASHBOARD_OPERATOR_IDENTITY"],
                                "X-Elysia-Token": token}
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

    def test_shared_admission_denies_before_request_or_store_access(self):
        cid, step, rev = self.seed()
        self.body = {"expected_revision": rev, "authorize_calculator": True,
                     "authorize_record_completion": True, "execution_id": EID}
        auth = dict(self.request.headers)
        cases = [
            ("missing", {}, "127.0.0.1", "127.0.0.1", True, 401),
            ("wrong token", dict(auth, **{"X-Elysia-Token": "invalid"}), "127.0.0.1", "127.0.0.1", True, 401),
            ("wrong identity", dict(auth, **{"X-Elysia-Identity": "invalid"}), "127.0.0.1", "127.0.0.1", True, 401),
            ("remote peer", auth, "127.0.0.1", "192.0.2.1", True, 403),
            ("remote bind", auth, "0.0.0.0", "127.0.0.1", True, 403),
            ("not contained", auth, "127.0.0.1", "127.0.0.1", False, 400),
        ]
        calls = [
            ("POST", "api_execute_task_step", (cid, step)),
            ("GET", "api_conversation_detail", (cid,)),
            ("GET", "api_composition_outcome_feedback", ()),
            ("POST", "api_composition_rank_capabilities", ()),
        ]
        def snapshot():
            return {p.relative_to(self.root): p.read_bytes()
                    for p in self.root.rglob("*") if p.is_file()}
        before = snapshot()
        with patch.object(self.request, "get_json", side_effect=AssertionError("denied request parsed")) as parse, \
                patch.object(self.panel, "_conversation_store", side_effect=AssertionError("denied state access")) as store:
            for label, headers, host, peer, contained, expected in cases:
                self.request.headers = dict(headers)
                self.panel.host = host
                self.request.remote_addr = peer
                self.panel.orchestrator.config["contained_startup"] = contained
                for method, route, args in calls:
                    with self.subTest(case=label, route=route):
                        self.request.method = method
                        response, status = self.scope[route](*args)
                        self.assertEqual(status, expected, response)
                        self.assertIs(response["success"], False)
                        self.assertIs(response["saved"], False)
                        self.assertIs(response["executed"], False)
                        self.assertEqual(snapshot(), before)
            parse.assert_not_called()
            store.assert_not_called()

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
        checkpoint["task_steps"][0]["execution_history"][0].pop("calculator_recovery",None)
        record_path=self.store._conv_path(task[0])
        record=json.loads(record_path.read_bytes())
        record["task_steps"][0]["execution_history"][0].pop("calculator_recovery",None)
        record_path.write_text(json.dumps(record))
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

    def _sequential_calculators(self,count,*,interrupt=False,constraints=None):
        cid=self.store.create(objective="Prepare independent labor estimates",
            completion_condition="Verified labor amounts")["conversation_id"]
        if constraints:
            self.store.update_task_fields(cid,{"constraints":constraints})
        saved=self.store.commit_operator_task_state(cid,expected_revision=0,
            outstanding_steps=[f"Calculate labor for room {i+1}" for i in range(count)],
            next_safe_action="Calculate labor for room 1")
        steps=[s["step_id"] for s in saved["conversation"]["task_steps"]]
        receipts=[]
        for index,step in enumerate(steps):
            current=self.store.get(cid)["checkpoint_revision"]
            bound=self.store.bind_operator_step(cid,step_id=step,expected_revision=current,
                capability="calculator.labor",arguments={"hourly_rate_usd":"35","painters":2,"days":3,"hours_per_day":8})
            eid="exec_"+hashlib.sha256(f"{cid}:{index}".encode()).hexdigest()[:16]
            task=(cid,step,bound["checkpoint"]["revision"])
            if interrupt and index in (0,count-1):
                with self.fail_outcome_replace():
                    result,status=self.execute(task,eid)
            else:
                result,status=self.execute(task,eid)
            self.assertEqual(status,200,f"step {index+1}/{count}: {result}")
            self.assertEqual(result["receipt"]["result"],"1680")
            receipts.append(result["receipt"])
            checkpoint=self.store.get_checkpoint(cid)
            record=self.store.get(cid)
            self.assertLessEqual(len(cc._canonical(checkpoint).encode("utf-8")),cc.MAX_CHECKPOINT_BYTES)
            self.assertEqual(record["task_steps"],checkpoint["task_steps"])
            self.assertEqual(record["checkpoint_revision"],checkpoint["revision"])
        return cid,steps,receipts

    def test_sequential_calculator_capacity(self):
        for count in (4,6,8,10):
            with self.subTest(count=count):
                cid,steps,receipts=self._sequential_calculators(count)
                self.reopen()
                rows=self.store.get(cid)["task_steps"]
                self.assertEqual(len(rows),count)
                for row,receipt in zip(rows,receipts):
                    self.assertEqual(row["status"],"completed")
                    self.assertEqual(row["execution_receipt_id"],receipt["execution_id"])
                    self.assertEqual(row["execution_history"][0]["result"],"1680")
                self.assertEqual(len([e for e in self.entries() if e["task_instance_id"]==cid]),count)

    def test_receipt_pressure_rollover_retains_newest_and_abstains_when_evicted(self):
        cid,steps,receipts=self._sequential_calculators(8,interrupt=True)
        def retained():
            return {row["step_id"] for row in self.store.get(cid)["task_steps"]
                    if "calculator_recovery" in row["execution_history"][0]}
        initial=retained()
        self.assertIn(steps[-1],initial)
        self.assertNotIn(steps[0],initial)
        # Add ordinary host context sufficient to force another eviction during rollover,
        # but not enough to exceed the unchanged limit with reduced receipt rows.
        self.store.update_task_fields(cid,{"constraints":["A"*400,"B"*400,"C"*400,"D"*400]})
        self.store.append_message(cid,role="user",content="Unrelated note")
        paths=(self.store._conv_path(cid),self.store._checkpoint_path(cid))
        before_write=tuple(p.read_bytes() for p in paths)
        real_replace=os.replace
        def fail_checkpoint_replace(src,dst):
            if Path(dst)==paths[1]:
                raise OSError("synthetic checkpoint interruption")
            return real_replace(src,dst)
        with patch("os.replace",side_effect=fail_checkpoint_replace):
            with self.assertRaisesRegex(cc.ContinuityError,"previous checkpoint retained"):
                self.store.write_checkpoint(cid,reason="rollover",force=True)
        self.assertEqual(before_write,tuple(p.read_bytes() for p in paths))
        self.assertEqual(initial,retained())
        self.store.write_checkpoint(cid,reason="rollover",force=True)
        self.reopen()
        remaining=retained()
        self.assertTrue(remaining < initial,(initial,remaining))
        self.assertIn(steps[-1],remaining)
        checkpoint=self.store.get_checkpoint(cid)
        record=self.store.get(cid)
        self.assertEqual(record["task_steps"],checkpoint["task_steps"])
        self.assertLessEqual(len(cc._canonical(checkpoint).encode("utf-8")),cc.MAX_CHECKPOINT_BYTES)
        for row,receipt in zip(record["task_steps"],receipts):
            history=row["execution_history"][0]
            self.assertEqual({k:v for k,v in history.items() if k!="calculator_recovery"},
                {"execution_id":receipt["execution_id"],"result":receipt["result"],"verified":True,
                 "created_utc":receipt["created_utc"],"checkpoint_revision":receipt["checkpoint_revision"]})
            self.assertEqual(row["execution_receipt_id"],receipt["execution_id"])
        detail=self.detail(cid)["calculator_learning_feedback"]
        self.assertEqual(detail[steps[0]],{"status":"unavailable"})
        self.assertEqual(detail[steps[-1]],{"status":"pending","execution_id":receipts[-1]["execution_id"],
            "expected_revision":checkpoint["revision"]})
        for step in remaining-{steps[-1]}:
            self.assertEqual(detail[step],{"status":"recorded"})
        paths=(self.store._conv_path(cid),self.store._checkpoint_path(cid))
        before=tuple(p.read_bytes() for p in paths)
        prior=self.entries()
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
            _,denied=self.execute((cid,steps[0],checkpoint["revision"]),receipts[0]["execution_id"],recovery=True)
            self.assertGreaterEqual(denied,400)
            self.assertEqual(self.entries(),prior)
            recovered,status=self.execute((cid,steps[-1],checkpoint["revision"]),receipts[-1]["execution_id"],recovery=True)
            self.assertEqual(status,200)
            self.assertFalse(recovered["executed"])
            self.assertEqual(recovered["outcome_feedback_status"],"recorded")
            self.assertEqual(self.entries()[-1]["strategy_context"]["completion_condition"],"Verified labor amounts")
        self.assertEqual(before,tuple(p.read_bytes() for p in paths))
        # Even after optional proof eviction, genuine oversized baseline content still fails closed.
        self.store.update_task_fields(cid,{"constraints":["Z"*400]*12})
        blocked=tuple(p.read_bytes() for p in paths)
        with self.assertRaisesRegex(cc.ContinuityError,"checkpoint too large"):
            self.store.write_checkpoint(cid,reason="rollover",force=True)
        self.assertEqual(blocked,tuple(p.read_bytes() for p in paths))

    def test_latest_receipt_survives_when_all_optional_proofs_are_evicted(self):
        cid,steps,receipts=self._sequential_calculators(10,interrupt=True,
            constraints=["A"*400,"B"*400,"C"*400,"D"*200])
        checkpoint=self.store.get_checkpoint(cid)
        self.assertEqual(checkpoint["last_execution_receipt"],receipts[-1])
        self.assertFalse(any("calculator_recovery" in history
            for row in checkpoint["task_steps"] for history in row["execution_history"]))
        self.reopen()
        detail=self.detail(cid)["calculator_learning_feedback"]
        self.assertEqual(detail[steps[-1]],{"status":"pending","execution_id":receipts[-1]["execution_id"],
            "expected_revision":checkpoint["revision"]-1})
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
            recovered,status=self.execute((cid,steps[-1],checkpoint["revision"]-1),
                receipts[-1]["execution_id"],recovery=True)
        self.assertEqual(status,200)
        self.assertEqual(recovered["outcome_feedback_status"],"recorded")
        self.assertFalse(recovered["executed"])
        self.store.write_checkpoint(cid,reason="rollover",force=True)
        self.reopen()
        self.assertEqual(self.detail(cid)["calculator_learning_feedback"][steps[-1]],{"status":"unavailable"})
        self.assertTrue(self.store.recommendation_observation_matches(self.entries()[-1]))

    def _synthesis_request(self,cid,step,revision,eid,*,synthesis=True,record=True,recovery=False):
        self.body={"expected_revision":revision,"execution_id":eid,
                   "authorize_compose_synthesize":synthesis,"authorize_record_completion":record}
        if recovery:
            self.body.update(recover_calculator_feedback_only=True,authorize_calculator=True)
        result=self.scope["api_execute_task_step"](cid,step)
        return result if isinstance(result,tuple) else (result,200)

    def _prepare_synthesis_id_guard(self, *, strict=False):
        cid,calc,rev=self.seed()
        result,status=self.execute((cid,calc,rev),eid="exec_"+hashlib.sha256(cid.encode()).hexdigest()[:16])
        self.assertEqual(status,200,result)
        synth=self.store.get(cid)["task_steps"][1]["step_id"]
        args={"evidence_step_ids":[calc],"banner":"WORKING DRAFT"}
        if strict: args["required_phrases"]=["inspection: complete"]
        bound=self.store.bind_operator_step(cid,step_id=synth,expected_revision=rev+1,
            capability="compose.synthesize",arguments=args)
        return cid,synth,bound["checkpoint"]["revision"],result["receipt"]["execution_id"]

    def test_evicted_same_revision_synthesis_failure_id_cannot_reexecute(self):
        cid,step,rev,_=self._prepare_synthesis_id_guard(strict=True)
        eids=["exec_%016x"%n for n in range(1000,1013)]
        model=types.SimpleNamespace(generate=lambda *args,**kwargs: '{"draft":"bad"}')
        with patch.object(chat,"configured_local_model_name",return_value="synthetic-model"),patch.object(
                chat,"LocalOllama",return_value=model),patch.object(model,"generate",wraps=model.generate) as generate:
            for eid in eids:
                failed,status=self._synthesis_request(cid,step,rev,eid)
                self.assertEqual(status,400,failed)
                self.assertTrue(failed.get("failure_recorded"),failed)
                self.assertTrue(failed.get("checkpoint_saved"),failed)
                self.assertEqual(self.store.get(cid)["checkpoint_revision"],rev)
            self.assertEqual(generate.call_count,26)
            self.reopen()
            history=self.store.get(cid)["task_steps"][1]["execution_history"]
            self.assertEqual([row["execution_id"] for row in history],eids[1:])
            old=self.entries()
            self.assertEqual(len([e for e in old if e["receipt_id"]==eids[0] and not e["success"]]),1)
            paths=(self.store._conv_path(cid),self.store._checkpoint_path(cid),self.store.outcome_store.path)
            before=tuple(p.read_bytes() for p in paths)
            generate.side_effect=None
            generate.return_value=json.dumps({"draft":"WORKING DRAFT\nVerified amount USD 1680. inspection: complete"})
            for eid in (eids[1],eids[0]):
                denied,status=self._synthesis_request(cid,step,rev,eid)
                self.assertGreaterEqual(status,400,denied)
                self.assertFalse(denied.get("executed"))
            self.assertEqual(generate.call_count,26)
            self.assertEqual(before,tuple(p.read_bytes() for p in paths))
            self.assertEqual(self.entries(),old)
            self.assertEqual(self.store.get(cid)["task_steps"][1]["status"],"pending")

    def _ordinary_document_feedback(self,name):
        from project_guardian.local_documents_search import folder_fingerprint
        folder=self.root/name
        folder.mkdir()
        (folder/"notes.md").write_text("Workshop checklist: inspect surface.",encoding="utf-8")
        cid=self.store.create(objective="Find workshop checklist")["conversation_id"]
        state=self.store.commit_operator_task_state(cid,expected_revision=0,
            outstanding_steps=["Find checklist"],next_safe_action="Find checklist")["conversation"]
        step=state["task_steps"][0]["step_id"]
        bound=self.store.bind_operator_step(cid,step_id=step,expected_revision=state["checkpoint_revision"],
            capability="local.documents.search",arguments={"query":"workshop","min_matches":1,
                "required_substring":"inspect surface","expected_relative_path":"notes.md",
                "folder_label":folder.name,"folder_fingerprint":folder_fingerprint(str(folder))})
        self.body={"expected_revision":bound["checkpoint"]["revision"],"authorize_documents_search":True,
            "authorize_record_completion":True,"documents_folder":str(folder)}
        result=self.scope["api_execute_task_step"](cid,step)
        result,status=result if isinstance(result,tuple) else (result,200)
        self.assertEqual(status,200,result.get("error"))
        self.assertTrue(result["verified"])
        return result["receipt"]["execution_id"]

    def test_damage_marker_survives_ordinary_feedback_write_and_restart(self):
        root=self.root
        for damage in ("nonlist","missing","nondict"):
            with self.subTest(damage=damage):
                self.root=root/damage
                self.reopen()
                cid,step,rev,_=self._prepare_synthesis_id_guard(strict=True)
                eids=["exec_%016x"%n for n in range(1000,1013)]
                model=types.SimpleNamespace(generate=lambda *args,**kwargs: '{"draft":"bad"}')
                with patch.object(chat,"configured_local_model_name",return_value="synthetic-model"),patch.object(
                        chat,"LocalOllama",return_value=model),patch.object(model,"generate",wraps=model.generate) as generate:
                    for eid in eids:
                        failed,status=self._synthesis_request(cid,step,rev,eid)
                        self.assertEqual(status,400)
                        self.assertTrue(failed.get("failure_recorded"))
                    self.assertEqual(generate.call_count,26)
                    self.assertNotIn(eids[0],[h["execution_id"] for h in self.store.get(cid)["task_steps"][1]["execution_history"]])
                    path=self.store.outcome_store.path
                    raw=json.loads(path.read_bytes())
                    self.assertTrue(any(row["receipt_id"]==eids[0] and row["success"] is False for row in raw["entries"]))
                    if damage=="nonlist":raw["entries"]={"damaged":"entries"}
                    elif damage=="missing":raw.pop("entries")
                    else:
                        idx=next(i for i,row in enumerate(raw["entries"]) if row["receipt_id"]==eids[0])
                        raw["entries"][idx]="damaged row"
                    path.write_text(json.dumps(raw))
                    damaged_bytes=path.read_bytes()
                    paths=(self.store._conv_path(cid),self.store._checkpoint_path(cid))
                    original=tuple(p.read_bytes() for p in paths)
                    _,status=self._synthesis_request(cid,step,rev,eids[0])
                    self.assertGreaterEqual(status,400)
                    self.assertEqual(path.read_bytes(),damaged_bytes)
                    self.assertEqual(generate.call_count,26)
                    doc_id=self._ordinary_document_feedback("first-document")
                    self.reopen()
                    persisted=json.loads(path.read_bytes())
                    self.assertTrue(any(row.get("receipt_id")==doc_id for row in persisted["entries"]))
                    generate.return_value=json.dumps({"draft":"WORKING DRAFT\nVerified amount USD 1680. inspection: complete"})
                    before=path.read_bytes()
                    denied,status=self._synthesis_request(cid,step,rev,eids[0])
                    self.assertGreaterEqual(status,400, f"{damage}: executed={denied.get('executed')}")
                    self.assertEqual(generate.call_count,26)
                    self.assertEqual(path.read_bytes(),before)
                    self.assertEqual(original,tuple(p.read_bytes() for p in paths))
                    self.assertIn("recovery_note",persisted)
                    self.assertEqual(self.store.get(cid)["task_steps"][1]["status"],"pending")
                    # A second normal write and reopen cannot clear the marker.
                    second=self._ordinary_document_feedback("second-document")
                    self.reopen()
                    current=json.loads(path.read_bytes())
                    self.assertEqual(current["recovery_note"],persisted["recovery_note"])
                    self.assertTrue(any(row.get("receipt_id")==second for row in current["entries"]))
                    _,status=self._synthesis_request(cid,step,rev,eids[0])
                    self.assertGreaterEqual(status,400)
                    self.assertEqual(generate.call_count,26)
                    self.assertEqual(original,tuple(p.read_bytes() for p in paths))
        self.root=root

    def test_identity_damage_marker_outlasts_bounded_row_eviction(self):
        from project_guardian import composition_outcome_feedback as feedback
        cid,step,rev,_=self._prepare_synthesis_id_guard(strict=True)
        old="exec_0000000000000181"
        model=types.SimpleNamespace(generate=lambda *args,**kwargs: '{"draft":"bad"}')
        with patch.object(chat,"configured_local_model_name",return_value="synthetic-model"),patch.object(
                chat,"LocalOllama",return_value=model),patch.object(model,"generate",wraps=model.generate) as generate:
            failed,status=self._synthesis_request(cid,step,rev,old)
            self.assertEqual(status,400)
            self.assertTrue(failed.get("failure_recorded"))
            path=self.store.outcome_store.path
            raw=json.loads(path.read_bytes())
            self.assertEqual(len(raw["entries"]),2)
            failed_entry=next(row for row in raw["entries"] if row["receipt_id"]==old)
            failed_entry["receipt_id"]="exec_ffffffffffffffff"  # valid shape, mismatched identity digest
            path.write_text(json.dumps(raw))
            # Shrink only the test's cap to exercise normal bounded eviction
            # without manufacturing thousands of feedback receipts.
            with patch.object(feedback,"MAX_ENTRIES",2):
                self._ordinary_document_feedback("eviction-first")
                first=json.loads(path.read_bytes())
                self.assertIn("recovery_note",first)
                self._ordinary_document_feedback("eviction-second")
                self.reopen()
                last=json.loads(path.read_bytes())
                self.assertEqual(len(last["entries"]),2)
                self.assertFalse(any(row["receipt_id"]=="exec_ffffffffffffffff" for row in last["entries"]))
                self.assertTrue(all(feedback._retained_outcome_identities_intact([row]) for row in last["entries"]))
                self.assertEqual(first["recovery_note"],last["recovery_note"])
                fresh="exec_0000000000000182"
                before=path.read_bytes()
                denied,status=self._synthesis_request(cid,step,rev,fresh)
                self.assertGreaterEqual(status,400,denied.get("error"))
                self.assertFalse(denied.get("executed"))
                self.assertEqual(generate.call_count,2)
                self.assertEqual(path.read_bytes(),before)

    def test_healthy_bounded_feedback_eviction_does_not_mark_damage(self):
        from project_guardian import composition_outcome_feedback as feedback
        cid,step,rev,_=self._prepare_synthesis_id_guard()
        path=self.store.outcome_store.path
        with patch.object(feedback,"MAX_ENTRIES",1):
            self._ordinary_document_feedback("healthy-eviction")
            self.reopen()
            raw=json.loads(path.read_bytes())
            self.assertEqual(len(raw["entries"]),1)
            self.assertNotIn("recovery_note",raw)
            model=types.SimpleNamespace(generate=lambda *args,**kwargs:
                json.dumps({"draft":"WORKING DRAFT\nVerified amount USD 1680."}))
            with patch.object(chat,"configured_local_model_name",return_value="synthetic-model"),patch.object(
                    chat,"LocalOllama",return_value=model):
                verified,status=self._synthesis_request(cid,step,rev,"exec_0000000000000183")
            self.assertEqual(status,200,verified.get("error"))
            self.assertNotIn("recovery_note",json.loads(path.read_bytes()))

    def test_synthesis_new_execution_checks_retained_outcome_identity_read_only(self):
        first,firststep,firstrev,calc_eid=self._prepare_synthesis_id_guard()
        good=types.SimpleNamespace(generate=lambda *args,**kwargs:
            json.dumps({"draft":"WORKING DRAFT\nVerified amount USD 1680."}))
        success_eid="exec_0000000000000191"
        with patch.object(chat,"configured_local_model_name",return_value="synthetic"),patch.object(
                chat,"LocalOllama",return_value=good),patch.object(good,"generate",wraps=good.generate) as generate:
            done,status=self._synthesis_request(first,firststep,firstrev,success_eid)
            self.assertEqual(status,200,done)
            self.assertEqual(generate.call_count,1)
            cid,step,rev,_=self._prepare_synthesis_id_guard()
            self.reopen()
            path=self.store.outcome_store.path
            paths=(self.store._conv_path(cid),self.store._checkpoint_path(cid))
            before=tuple(p.read_bytes() for p in paths)
            original=path.read_bytes()
            backup=path.with_suffix(path.suffix+".bak")
            backup_before=backup.read_bytes()
            for eid in (calc_eid,success_eid):
                denied,status=self._synthesis_request(cid,step,rev,eid)
                self.assertGreaterEqual(status,400,denied)
                self.assertFalse(denied.get("executed"))
                self.assertEqual(path.read_bytes(),original)
                self.assertEqual(backup.read_bytes(),backup_before)
            fresh="exec_0000000000000192"
            for damage in ("bad_json","missing_id","changed_id","bad_entry_id","missing_file","missing_file_reopen","recovery_note","missing_store"):
                with self.subTest(damage=damage):
                    if damage=="bad_json":path.write_text("broken")
                    elif damage in ("missing_file","missing_file_reopen"):path.unlink()
                    elif damage=="missing_store":pass
                    else:
                        raw=json.loads(original)
                        row=raw["entries"][0]
                        if damage=="missing_id":row.pop("receipt_id")
                        elif damage=="changed_id":row["receipt_id"]="exec_ffffffffffffffff"
                        elif damage=="bad_entry_id":row["entry_id"]="out_00000000000000000000"
                        elif damage=="recovery_note":raw["recovery_note"]="recovered from backup"
                        path.write_text(json.dumps(raw))
                    damaged=path.read_bytes() if path.exists() else None
                    if damage=="missing_file_reopen":
                        self.assertTrue(path.with_suffix(path.suffix+".bak").exists())
                        self.reopen()
                        self.assertFalse(path.exists())
                    store=self.store.outcome_store
                    if damage=="missing_store":self.store.outcome_store=None
                    try:
                        denied,status=self._synthesis_request(cid,step,rev,fresh)
                        self.assertGreaterEqual(status,400,denied)
                        self.assertFalse(denied.get("executed"))
                        self.assertEqual(path.read_bytes() if path.exists() else None,damaged)
                        self.assertEqual(backup.read_bytes(),backup_before)
                        self.assertEqual(before,tuple(p.read_bytes() for p in paths))
                    finally:
                        self.store.outcome_store=store
                        path.write_bytes(original)
            # Existing general-reader recovery may restore a backup, but it
            # cannot certify that newer receipt IDs were not lost.
            path.write_text("broken")
            self.store.outcome_store.export_store()
            recovered_bytes=path.read_bytes()
            self.assertIn("recovery_note",json.loads(recovered_bytes))
            denied,status=self._synthesis_request(cid,step,rev,fresh)
            self.assertGreaterEqual(status,400,denied)
            self.assertEqual(path.read_bytes(),recovered_bytes)
            path.write_bytes(original)
            self.assertEqual(generate.call_count,1)
            done,status=self._synthesis_request(cid,step,rev,fresh)
            self.assertEqual(status,200,done)
            self.assertTrue(done["executed"])
            self.assertEqual(generate.call_count,2)
            self.assertEqual(len([e for e in self.entries() if e["receipt_id"]==fresh]),1)

    def test_synthesis_replay_route_fresh_grants_and_no_calculator_crossover(self):
        cid,calc,rev=self.seed()
        with self.fail_outcome_replace():
            initial,status=self.execute((cid,calc,rev))
        self.assertEqual(status,200)
        synth=self.store.get(cid)["task_steps"][1]["step_id"]
        bound=self.store.bind_operator_step(cid,step_id=synth,expected_revision=rev+1,
            capability="compose.synthesize",arguments={"evidence_step_ids":[calc],"banner":"WORKING DRAFT"})
        revision=bound["checkpoint"]["revision"]
        eid="exec_0000000000000061"
        model=types.SimpleNamespace(generate=lambda *args,**kwargs: json.dumps({"draft":"WORKING DRAFT\nVerified amount USD 1680."}))
        with patch.object(chat,"configured_local_model_name",return_value="synthetic-model"),patch.object(
                chat,"LocalOllama",return_value=model),patch.object(model,"generate",wraps=model.generate) as generate:
            done,status=self._synthesis_request(cid,synth,revision,eid)
            self.assertEqual(status,200,done)
            self.assertTrue(done["executed"])
            self.reopen()
            paths=(self.store._conv_path(cid),self.store._checkpoint_path(cid))
            before=tuple(p.read_bytes() for p in paths)
            prior=self.entries()
            for args in ((cid,synth,revision,eid,False,True), (cid,synth,revision,eid,True,False),
                         (cid,"step_000000000000",revision,eid,True,True),
                         (cid,calc,revision,eid,True,True)):
                _,denied=self._synthesis_request(*args[:4],synthesis=args[4],record=args[5])
                self.assertGreaterEqual(denied,400)
            _,denied=self._synthesis_request(cid,synth,revision,eid,synthesis=False,recovery=True)
            self.assertGreaterEqual(denied,400)
            replay,status=self._synthesis_request(cid,synth,revision,eid)
            self.assertEqual(status,200,replay)
            self.assertTrue(replay["idempotent"])
            self.assertFalse(replay["executed"])
            self.assertFalse(replay["advanced"])
            self.assertEqual(replay["receipt"],done["receipt"])
            self.assertEqual(generate.call_count,1)
            self.assertEqual(self.entries(),prior)
            self.assertEqual(before,tuple(p.read_bytes() for p in paths))
            pending=self.detail(cid)["calculator_learning_feedback"][calc]
            self.assertEqual(pending,{"status":"pending","execution_id":EID,"expected_revision":revision+1})
            with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
                recovered,status=self.execute((cid,calc,revision+1),recovery=True)
            self.assertEqual(status,200,recovered)
            self.assertFalse(recovered["executed"])
            self.assertEqual(recovered["receipt"],initial["receipt"])
            self.assertEqual(len(self.entries()),len(prior)+1)
            self.assertEqual(before,tuple(p.read_bytes() for p in paths))

    def test_same_revision_synthesis_failure_preserves_immediate_calculator_retry(self):
        cid,calc,rev=self.seed()
        synth=self.store.get(cid)["task_steps"][1]["step_id"]
        bound=self.store.bind_operator_step(cid,step_id=synth,expected_revision=rev,
            capability="compose.synthesize",arguments={"evidence_step_ids":[calc],"banner":"WORKING DRAFT",
                "required_phrases":["inspection: complete"]})
        base=bound["checkpoint"]["revision"]
        with self.fail_outcome_replace():
            initial,status=self.execute((cid,calc,base))
        self.assertEqual(status,200)
        model=types.SimpleNamespace(generate=lambda *args,**kwargs: '{"draft":"bad"}')
        with patch.object(chat,"configured_local_model_name",return_value="synthetic-model"),patch.object(
                chat,"LocalOllama",return_value=model):
            failed,status=self._synthesis_request(cid,synth,base+1,"exec_0000000000000063")
        self.assertEqual(status,400,failed)
        self.assertTrue(failed.get("checkpoint_saved"),failed)
        self.reopen()
        checkpoint=self.store.get_checkpoint(cid)
        self.assertEqual(checkpoint["revision"],base+1)
        self.assertEqual(checkpoint["last_execution_receipt"],initial["receipt"])
        self.assertEqual(self.detail(cid)["calculator_learning_feedback"][calc],
            {"status":"pending","execution_id":EID,"expected_revision":base})
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
            recovered,status=self.execute((cid,calc,base),recovery=True)
        self.assertEqual(status,200,recovered)
        self.assertEqual(recovered["receipt"],initial["receipt"])
        self.assertFalse(recovered["executed"])

    def test_synthesis_failure_at_checkpoint_pressure_keeps_calculator_recovery(self):
        cid,steps,receipts=self._sequential_calculators(8,interrupt=True)
        rev=self.store.get(cid)["checkpoint_revision"]
        self.store.update_task_fields(cid,{"constraints":["A"*400,"B"*400]})
        saved=self.store.commit_operator_task_state(cid,expected_revision=rev,
            outstanding_steps=["Draft labor summary"],next_safe_action="Draft labor summary")
        synth=next(s["step_id"] for s in saved["conversation"]["task_steps"] if s["status"]=="pending")
        bound=self.store.bind_operator_step(cid,step_id=synth,expected_revision=saved["checkpoint"]["revision"],
            capability="compose.synthesize",arguments={"evidence_step_ids":[steps[-1]],"banner":"WORKING DRAFT",
                "required_phrases":["inspection: complete"]})
        rev=bound["checkpoint"]["revision"]
        def retained():
            return {row["step_id"] for row in self.store.get(cid)["task_steps"]
                    if any("calculator_recovery" in history for history in row["execution_history"])}
        previous=retained()
        self.assertIn(steps[-1],previous)
        eid="exec_0000000000000062"
        model=types.SimpleNamespace(generate=lambda *args,**kwargs: '{"draft":"bad"}')
        with patch.object(chat,"configured_local_model_name",return_value="synthetic-model"),patch.object(
                chat,"LocalOllama",return_value=model),patch.object(model,"generate",wraps=model.generate) as generate:
            failed,status=self._synthesis_request(cid,synth,rev,eid)
            self.assertEqual(status,400,failed)
            self.assertTrue(failed.get("failure_recorded"),failed)
            self.assertTrue(failed["checkpoint_saved"],failed)
            self.assertEqual(generate.call_count,2)
            self.reopen()
            state=self.store.get(cid)
            checkpoint=self.store.get_checkpoint(cid)
            self.assertEqual(state["checkpoint_revision"],rev)
            self.assertEqual(state["task_steps"],checkpoint["task_steps"])
            self.assertLessEqual(len(cc._canonical(checkpoint).encode()),cc.MAX_CHECKPOINT_BYTES)
            self.assertTrue(retained() < previous,(retained(),previous))
            self.assertIn(steps[-1],retained())
            self.assertEqual(state["task_steps"][-1]["execution_status"],"failed")
            paths=(self.store._conv_path(cid),self.store._checkpoint_path(cid))
            before=tuple(p.read_bytes() for p in paths)
            _,denied=self._synthesis_request(cid,synth,rev,eid)
            self.assertGreaterEqual(denied,400)
            self.assertEqual(generate.call_count,2)
            self.assertEqual(before,tuple(p.read_bytes() for p in paths))
            detail=self.detail(cid)["calculator_learning_feedback"]
            self.assertEqual(detail[steps[0]],{"status":"unavailable"})
            self.assertEqual(detail[steps[-1]],{"status":"pending","execution_id":receipts[-1]["execution_id"],
                "expected_revision":rev})
            with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
                recovered,status=self.execute((cid,steps[-1],rev),receipts[-1]["execution_id"],recovery=True)
            self.assertEqual(status,200,recovered)
            self.assertFalse(recovered["executed"])
            self.assertEqual(recovered["receipt"],receipts[-1])
            self.assertEqual(before,tuple(p.read_bytes() for p in paths))

    def test_historical_recovery_after_unrelated_revisions(self):
        for path in ("bind", "edit", "rollover", "execute"):
            with self.subTest(path=path):
                task=self.seed()
                cid,step,rev=task
                eid="exec_"+hashlib.sha256(path.encode()).hexdigest()[:16]
                with self.fail_outcome_replace():
                    initial,status=self.execute(task,eid)
                self.assertEqual(status,200)
                if path in ("bind","execute"):
                    other=self.store.get(cid)["task_steps"][1]["step_id"]
                    self.store.bind_operator_step(cid,step_id=other,expected_revision=rev+1,
                        capability="calculator.labor",arguments={"hourly_rate_usd":"10","painters":1,"days":1,"hours_per_day":2})
                    if path=="execute":
                        _,status=self.execute((cid,other,rev+2),"exec_1111111111111111")
                        self.assertEqual(status,200)
                elif path=="edit":
                    self.store.update_task_fields(cid,{"completion_condition":"New unrelated comparison target"})
                    self.store.commit_operator_task_state(cid,expected_revision=rev+1,next_safe_action="Review other work")
                else:
                    self.store.append_message(cid,role="user",content="Unrelated note")
                    self.store.write_checkpoint(cid,reason="rollover",force=True)
                self.reopen()
                current=self.store.get(cid)["checkpoint_revision"]
                before=(self.store._conv_path(cid).read_bytes(),self.store._checkpoint_path(cid).read_bytes())
                prior=self.entries()
                self.assertNotIn("calculator_recovery",json.dumps(self.store._model_facing_checkpoint(self.store.get_checkpoint(cid))))
                self.assertEqual(self.detail(cid)["calculator_learning_feedback"][step],
                    {"status":"pending","execution_id":eid,"expected_revision":current})
                with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")):
                    for args in ((task,eid,True,True,True),((cid,step,current-1),eid,True,True,True),
                                 ((cid,step,current),eid,False,True,True),((cid,step,current),eid,True,False,True),
                                 ((cid,step,current),"exec_ffffffffffffffff",True,True,True),
                                 ((cid,step,current),eid,True,True,False)):
                        _,denied=self.execute(*args)
                        self.assertGreaterEqual(denied,400)
                    self.assertEqual(self.entries(),prior)
                    with self.fail_outcome_replace():
                        pending,status=self.execute((cid,step,current),eid,recovery=True)
                    self.assertEqual(status,200)
                    self.assertEqual(pending["outcome_feedback_status"],"pending")
                    if shutil.which("node"):
                        bridge=subprocess.run(["node","tests/test_calculator_learning_recovery_ui.js","--bridge"],
                            cwd=ROOT,input=json.dumps(self.detail(cid)),text=True,capture_output=True,check=True)
                        self.body=json.loads(bridge.stdout)["body"]
                        recovered=self.scope["api_execute_task_step"](cid,step)
                        status=200 if not isinstance(recovered,tuple) else recovered[1]
                    else:
                        recovered,status=self.execute((cid,step,current),eid,recovery=True)
                    self.assertEqual(status,200)
                    self.assertFalse(recovered["executed"])
                    self.assertEqual(recovered["receipt"],initial["receipt"])
                    self.assertEqual(recovered["outcome_feedback_status"],"recorded")
                    self.reopen()
                    self.assertEqual(self.detail(cid)["calculator_learning_feedback"][step],{"status":"recorded"})
                    _,status=self.execute((cid,step,current),eid,recovery=True)
                    self.assertEqual(status,200)
                    entries=self.entries()
                    self.assertEqual(entries[:-1],prior)
                    self.assertEqual(entries[-1]["receipt_id"],eid)
                    self.assertEqual(entries[-1]["strategy_context"]["completion_condition"],"verified labor amount")
                    self.assertTrue(self.store.recommendation_observation_matches(entries[-1]))
                self.assertEqual(before,(self.store._conv_path(cid).read_bytes(),self.store._checkpoint_path(cid).read_bytes()))

    def test_already_recorded_historical_credit_is_read_only(self):
        cid,step,rev=self.seed()
        _,status=self.execute((cid,step,rev))
        self.assertEqual(status,200)
        prior=self.entries()
        self.store.commit_operator_task_state(cid,expected_revision=rev+1,next_safe_action="Other work")
        self.reopen()
        before=(self.store._conv_path(cid).read_bytes(),self.store._checkpoint_path(cid).read_bytes(),
                self.store.outcome_store.path.read_bytes())
        with patch.object(chat,"calculate_local",side_effect=AssertionError("execution replay")), patch.object(
                self.store.outcome_store,"ingest_receipt",side_effect=AssertionError("duplicate credit")):
            self.assertEqual(self.detail(cid)["calculator_learning_feedback"][step],{"status":"recorded"})
            self.assertTrue(self.store.recommendation_observation_matches(prior[0]))
            result,status=self.execute((cid,step,rev+2),recovery=True)
            self.assertEqual(status,200)
            self.assertEqual(result["outcome_feedback_status"],"recorded")
        self.assertEqual(before,(self.store._conv_path(cid).read_bytes(),self.store._checkpoint_path(cid).read_bytes(),
                self.store.outcome_store.path.read_bytes()))

    def test_historical_missing_or_damaged_proof_abstains(self):
        cid,step,rev=self.seed()
        with self.fail_outcome_replace():
            self.execute((cid,step,rev))
        self.store.commit_operator_task_state(cid,expected_revision=rev+1,next_safe_action="Review other work")
        current=rev+2
        paths=[self.store._conv_path(cid),self.store._checkpoint_path(cid)]
        original=[p.read_bytes() for p in paths]
        for mutation in ("missing","digest","receipt","context","rehashed_result","changed_description","duplicate"):
            for p,raw in zip(paths,original):
                obj=json.loads(raw)
                history=obj["task_steps"][0]["execution_history"][0]
                proof=history.get("calculator_recovery")
                if proof is not None:
                    if mutation=="missing": history.pop("calculator_recovery")
                    elif mutation=="digest": proof["sha256"]="0"*64
                    elif mutation=="receipt": proof["receipt"]["result"]="99"
                    elif mutation=="context": proof["context"]["completion_condition"]="different"
                    elif mutation=="rehashed_result":
                        proof["receipt"]["result"]="99"
                        proof["sha256"]=hashlib.sha256(cc._canonical({
                            "conversation_id":cid,**{k:v for k,v in proof.items() if k!="sha256"}
                        }).encode()).hexdigest()
                    elif mutation=="changed_description":
                        obj["task_steps"][0]["description"]="Changed table task"
                    elif mutation=="duplicate":
                        obj["task_steps"][0]["execution_history"].append(history.copy())
                if p==paths[1]:
                    fields={k:v for k,v in obj.items() if k not in {"created_utc","revision","reason","content_sha256"}}
                    obj["content_sha256"]=hashlib.sha256(cc._canonical(fields).encode()).hexdigest()
                p.write_text(json.dumps(obj))
            self.reopen()
            self.assertEqual(self.detail(cid)["calculator_learning_feedback"][step],{"status":"unavailable"})
            _,status=self.execute((cid,step,current),recovery=True)
            self.assertGreaterEqual(status,400)
            self.assertEqual(self.entries(),[])
        for p,raw in zip(paths,original): p.write_bytes(raw)
        self.reopen()
        self.store.reopen_operator_step(cid,step_id=step,expected_revision=current)
        _,status=self.execute((cid,step,current+1),recovery=True)
        self.assertGreaterEqual(status,400)
        self.assertEqual(self.entries(),[])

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

    @unittest.skipUnless(shutil.which("node"), "Node required for embedded ranking round trip")
    def test_actual_selected_strategy_recommendation_history(self):
        from project_guardian.composition_outcome_feedback import build_strategy_context
        # Explicit thresholds, same default policy: 10 attempts, at least 3 task instances.
        self.store.outcome_store.min_attempts=10
        self.store.outcome_store.min_task_instances=3
        cold=self.seed()
        cold_cid,cold_step,cold_rev=cold
        self.body={"conversation_id":cold_cid,"step_id":cold_step,"expected_revision":cold_rev}
        cold_result=self.scope["api_composition_rank_capabilities"]()
        self.assertEqual(cold_result["recommendation_basis"],"current_suitability")
        self.assertEqual(cold_result["alternatives"][0]["stats"]["sample_size"],0)
        self.assertFalse(cold_result["authorization_granted"])
        for i in range(11):
            task=self.seed()
            result,status=self.execute(task,f"exec_{i+100:016x}")
            self.assertEqual(status,200)
        cid,step,rev=task
        detail=self.detail(cid)
        def bridge(**extra):
            response=subprocess.run(["node","tests/test_strategy_recommendation_ui.js","--bridge"],
                cwd=ROOT,input=json.dumps(dict(detail=detail,step=step,**extra)),
                text=True,capture_output=True,check=True)
            return json.loads(response.stdout)
        def rank(body):
            self.body=body
            response=self.scope["api_composition_rank_capabilities"]()
            return response if isinstance(response,tuple) else (response,200)
        request=bridge()
        immutable_paths=(self.store._conv_path(cid),self.store._checkpoint_path(cid),self.store.outcome_store.path)
        immutable_bytes=[p.read_bytes() for p in immutable_paths]
        response,status=rank(request["body"])
        self.assertEqual(status,200)
        view=bridge(response=response)["view"]
        # Demonstrate the already functioning explicit-context API before demanding the normal UI result.
        context=build_strategy_context("calculator.labor",step=detail["conversation"]["task_steps"][0],
                                       conversation=detail["conversation"])
        explicit,status=rank({"candidates":["calculator.labor"],"strategy_context":context})
        self.assertEqual(explicit["recommendation_basis"],"measured_history")
        self.assertEqual(response["recommendation_basis"],"measured_history",view)
        self.assertIn("11/11",view)
        self.assertIn("Authorization granted: false",view)
        self.assertEqual(request["body"]["conversation_id"],cid)
        self.assertEqual(request["body"]["step_id"],step)
        self.assertEqual(request["body"]["expected_revision"],rev+1)
        self.assertEqual(response["alternatives"][0]["stats"]["sample_size"],11)
        self.assertEqual([p.read_bytes() for p in immutable_paths],immutable_bytes)
        path=self.store.outcome_store.path
        original=path.read_bytes()
        raw=json.loads(original)
        # Preserve the matching comparison key, but destroy reliability eligibility/identity.
        raw["entries"][0].pop("entry_id")
        raw["entries"][1]["strategy_context"]["verification_mode"]="source_span"
        raw["entries"][2]["strategy_context"]["completion_condition"]="damaged retained context"
        path.write_text(json.dumps(raw))
        damaged=path.read_bytes()
        self.reopen()
        self.store.outcome_store.min_attempts=10
        self.store.outcome_store.min_task_instances=3
        response,status=rank(request["body"])
        self.assertEqual(status,200)
        self.assertEqual(response["recommendation_basis"],"current_suitability")
        self.assertEqual(response["alternatives"][0]["stats"]["sample_size"],8)
        view=bridge(response=response)["view"]
        self.assertIn("reliability unknown",view)
        self.assertEqual(path.read_bytes(),damaged)
        self.assertIn("excluded 3 damaged",view)
        # A different bound capability cannot borrow calculator successes.
        other_task=self.seed()
        other_cid,other_step,other_rev=other_task
        other_record=self.store.get(other_cid)
        other_record_step=other_record["task_steps"][1]["step_id"]
        bound=self.store.bind_operator_step(other_cid,step_id=other_record_step,
            expected_revision=other_rev,capability="local.documents.search",arguments={"query":"workshop"})
        wrong,status=rank({"candidates":["calculator.labor","local.documents.search"],
            "conversation_id":other_cid,"step_id":other_record_step,
            "expected_revision":bound["checkpoint"]["revision"]})
        self.assertEqual(status,200)
        self.assertEqual(wrong["recommended_capability"],"local.documents.search")
        self.assertEqual(wrong["recommendation_basis"],"current_suitability")
        self.assertEqual(wrong["alternatives"][0]["stats"]["sample_size"],0)
        # Missing/noncomparable context cannot borrow the calculator samples.
        no_context,status=rank({"candidates":["calculator.labor"]})
        self.assertEqual(no_context["recommendation_basis"],"current_suitability")
        for body in (dict(request["body"],expected_revision=rev),dict(request["body"],step_id="step_000000000000")):
            denied,status=rank(body)
            self.assertGreaterEqual(status,400)
        self.request.remote_addr="192.0.2.1"
        denied,status=rank(request["body"])
        self.assertEqual(status,403)
        self.request.remote_addr="127.0.0.1"
        self.panel.orchestrator.config["contained_startup"]=False
        denied,status=rank(request["body"])
        self.assertEqual(status,400)
        self.panel.orchestrator.config["contained_startup"]=True
        self.assertEqual(path.read_bytes(),damaged)
        path.write_text("broken history")
        self.reopen()
        response,status=rank(request["body"])
        self.assertEqual(status,200)
        self.assertEqual(response["recommendation_basis"],"current_suitability")
        self.assertIn("stored history unavailable",response["selection_rationale"])
        self.assertEqual(path.read_text(),"broken history")
        path.write_bytes(original)
