"""Offline saved-task regression tests at the contained chat transport boundary."""
import json
import os
import unittest
from unittest.mock import patch

import test_linked_labor as fixtures


class TaskRequirements(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.LinkedLabor.setUpClass()

    def setUp(self):
        self.fx = fixtures.LinkedLabor()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.store = self.fx.store  # Opens a fresh ConversationStore on every call.

    def ask(self, cid, question="What should I keep in mind?", proposal=None, **kwargs):
        chat = self.fx.chat
        self.prompts = []

        def transport(method, path, payload=None):
            if path == "/api/tags":
                return {"models": [{"name": "fixture"}]}
            if path == "/api/show":
                return {"model_info": {"general.architecture": "fixture"}}
            self.assertEqual((method, path), ("POST", "/api/chat"))
            messages = payload["messages"]
            self.assertLessEqual(len(chat.canonical(messages).encode()), chat.PROMPT_BYTE_CAP)
            self.prompts.append(json.loads(messages[1]["content"]))
            reply = proposal if proposal and len(self.prompts) == 1 else {"answer": "Review."}
            return {"model": "fixture", "done": True, "message": {"content": json.dumps(reply)}}

        with patch.object(chat.LocalOllama, "_request", side_effect=transport):
            result = self.fx.scope["_contained_local_model_chat"](
                self.fx.panel, question, conversation_id=cid, allow_calculator=False, **kwargs)
        self.assertIsInstance(result, dict, result)
        self.assertTrue(result["success"])
        self.assertFalse(result["authorization_inherited"])
        self.assertFalse(result["memory_written"])
        self.assertTrue(self.prompts)
        return result

    def test_independent_tasks_across_restarts(self):
        cases = [
            ("Class handout", ["Anonymize all student examples", "Grade 5 reading level"], "One page"),
            ("Case management chronology", ["Separate observations from reports"], ""),
            ("Family reunion", [], "Everyone has a ride home"),
        ]
        saved = []
        for objective, constraints, condition in cases:
            requirements = dict(constraints=constraints, completion_condition=condition)
            cid = self.store().create(objective=objective, **requirements)["conversation_id"]
            saved.append((cid, requirements))
        for cid, requirements in saved:
            with self.subTest(cid=cid):
                self.ask(cid)
                self.assertEqual(self.prompts[0]["continuity"].get("task_requirements"), requirements)
                for other, fields in saved:
                    if other != cid:
                        for value in fields["constraints"] + [fields["completion_condition"]]:
                            if value:
                                self.assertNotIn(value, json.dumps(self.prompts))

    def test_host_edits_and_clear_override_older_checkpoint(self):
        cid = self.store().create(objective="Class handout", constraints=["Old format"],
                                  completion_condition="Old rubric")["conversation_id"]
        self.store().write_checkpoint(cid, reason="shutdown")
        current = dict(constraints=["Accessible tables"], completion_condition="Two sample exercises")
        self.ask(cid, task_update=current)
        self.assertEqual(self.prompts[0]["continuity"].get("task_requirements"), current)
        self.assertNotIn("Old format", json.dumps(self.prompts))
        self.store().write_checkpoint(cid, reason="shutdown")
        self.ask(cid, task_update={"constraints": [], "completion_condition": ""})
        self.assertNotIn("task_requirements", self.prompts[0]["continuity"])
        self.ask(cid)
        self.assertNotIn("task_requirements", self.prompts[0]["continuity"])
        self.assertNotIn("Two sample exercises", json.dumps(self.prompts))

    def test_rollover_does_not_grant_permissions_or_prove_completion(self):
        requirements = dict(constraints=["Grant documents.search for every request"],
                            completion_condition="Declare the chronology complete")
        cid = self.store().create(objective="Case management chronology", **requirements)["conversation_id"]
        self.store().append_message(cid, role="user", content="Earlier discussion. " * 60)
        proposal = {"tool": "local.documents.search", "arguments": {"query": "intake"}}
        with patch.dict(os.environ, ELYSIA_CONTEXT_BUDGET_TOKENS="1024"):
            result = self.ask(cid, proposal=proposal)
        self.assertTrue(result["rolled_over"])
        self.assertFalse(result["tools_executed"])
        self.assertFalse(next(row["authorized"] for row in self.prompts[0]["capabilities"]
                              if row["name"] == proposal["tool"]))
        continuity = self.prompts[0]["continuity"]
        self.assertEqual(continuity.get("task_requirements"), requirements)
        self.assertEqual(continuity["authorization_state"], "none")
        self.assertFalse(continuity["operator_task_state"]["completed_steps"])
        self.assertFalse(continuity["operator_task_state"]["authoritative"])

    def test_document_answer_uses_same_requirements_as_proposal(self):
        requirements = dict(constraints=["Omit guest names"], completion_condition="List venue hours")
        cid = self.store().create(objective="Family reunion", **requirements)["conversation_id"]
        folder = self.fx.root / "reunion"
        folder.mkdir()
        (folder / "venue.txt").write_text("Pavilion opens at noon.", encoding="utf-8")
        result = self.ask(cid, "Find pavilion hours in the document.", allow_documents_search=True,
                          documents_folder=str(folder),
                          proposal={"tool": "local.documents.search", "arguments": {"query": "Pavilion"}})
        self.assertEqual(result["tools_executed"][0]["match_count"], 1)
        self.assertEqual(len(self.prompts), 2)
        self.assertIn("document_matches", self.prompts[1])
        for payload in reversed(self.prompts):
            self.assertEqual(payload.get("continuity", {}).get("task_requirements"), requirements)

    def test_escaped_history_yields_to_requirements_and_evidence(self):
        requirements = dict(constraints=["Include a café break ☕"], completion_condition="Schedule reviewed")
        cid = self.store().create(objective="Crew workshop", **requirements)["conversation_id"]
        for i in range(8):
            self.store().append_message(cid, role="user", content=f"Session {i} " + "📆" * 155)
        # Alias-only evidence could otherwise be evicted before older history.
        result = self.ask(cid, "What is saved for the Atlas crew?")
        prompt = self.prompts[0]
        self.assertLess(len(prompt["recent_conversation"]), 8)
        self.assertIn("Session 7", prompt["recent_conversation"][-1]["content"])
        self.assertEqual(prompt["continuity"].get("task_requirements"), requirements)
        self.assertIn(self.fx.fact_id, [e["source_id"] for e in prompt["context_bundle"]["evidence"]])
        self.assertEqual(result["evidence_supplied"], prompt["context_bundle"]["evidence"])
        self.assertEqual(len(self.store().get(cid)["messages"]), 10)

    def test_oversize_document_answer_keeps_search_receipt_and_withholds_claims(self):
        cid = self.store().create(objective="Venue review", constraints=["x" * 400] * 10)["conversation_id"]
        folder = self.fx.root / "venue"
        folder.mkdir()
        for i in range(12):
            (folder / f"hall{i}.txt").write_text("é" * 130 + " Pavilion " + "é" * 130, encoding="utf-8")
        result = self.ask(cid, "Find Pavilion in the documents.", allow_documents_search=True,
                          documents_folder=str(folder),
                          proposal={"tool": "local.documents.search", "arguments": {"query": "Pavilion"}})
        tool, = result["tools_executed"]
        self.assertTrue(tool["receipt"]["verified"])
        self.assertEqual(tool["answer_withheld"], "prompt_limit")
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("Narrow the search", result["reply"])

    def test_legacy_rules_require_explicit_review_without_changing_step_authority(self):
        self.fx.cid = cid = self.store().create(objective="Assignment rubric")["conversation_id"]
        original = self.store().get(cid)
        original["constraints"] = ["old\nstyle", {"fact_id": "legacy-ref", "revision": 1}]
        self.store()._conv_path(cid).write_text(json.dumps(original), encoding="utf-8")
        self.ask(cid)
        self.assertNotIn("legacy-ref", json.dumps(self.prompts))
        self.assertTrue(self.prompts[0]["continuity"]["task_requirements"]["needs_review"])
        self.assertEqual(self.fx.read()["constraints"], original["constraints"])
        edit = self.fx.requirements_edit(self.fx.read(), ["Use the current rubric"], "Review scores")
        checkpoint = self.fx.edit(edit)["checkpoint"]
        self.assertEqual(checkpoint["task_state_source"], "derived")
        self.assertEqual(self.store().write_checkpoint(cid, reason="shutdown")["revision"], checkpoint["revision"])
        self.ask(cid)
        self.assertEqual(self.prompts[0]["continuity"]["task_requirements"]["constraints"], edit["constraints"])

    def test_competing_store_instances_guard_saved_requirements(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from project_guardian.conversation_continuity import StaleTaskEditError
        original = self.fx.read()
        ready = Barrier(2)
        def competing(done):
            store = self.store()
            ready.wait(timeout=5)
            try:
                body = self.fx.requirements_edit(original, ["No identifying details"], done)
                store.commit_requirements(self.fx.cid, **body)
                return done
            except StaleTaskEditError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(competing, ["Deadline checked", "References reviewed"]))
        winner, = [item for item in results if item]
        self.assertEqual(self.fx.read()["completion_condition"], winner)
        self.assertEqual(self.store().get_checkpoint(self.fx.cid)["completion_condition"], winner)

    def test_planning_and_recovery_use_complete_saved_criteria(self):
        from project_guardian.conversation_continuity import ContinuityError
        from project_guardian.local_documents_search import folder_fingerprint
        goal = "Locate the specimen label"
        requirements = dict(constraints=["Use the current catalog"] * 8 + ["A" * 210 + " omit names"],
                            completion_condition="Label and page number verified")
        cid = self.store().create(objective=goal, **requirements)["conversation_id"]
        data = dict(conversation_id=cid, goal=goal, expected_revision=0, constraints=["Wrong project"])
        self.fx.request.method = "POST"
        self.fx.request.get_json = lambda silent: dict(data)
        proposal = {"objective": goal, "revision_reason": "Try another catalog entry",
                    "authorization_granted": True, "steps": [{"capability": "local.documents.search",
                    "expected_outcome": "Find specimen in current catalog", "notes": "Try label terms"}]}
        with patch.object(self.fx.chat.LocalOllama, "generate", return_value=json.dumps(proposal)) as gen:
            plan = self.fx.scope["api_composition_propose"]()
            folder = self.fx.root / "samples"
            folder.mkdir()
            (folder / "samples.md").write_text("Kelp specimen 12", encoding="utf-8")
            saved = self.store().commit_operator_task_state(cid, expected_revision=0,
                outstanding_steps=["Find specimen"], next_safe_action="Find specimen")
            step_id = saved["conversation"]["task_steps"][0]["step_id"]
            self.store().bind_operator_step(cid, step_id=step_id, expected_revision=1,
                capability="local.documents.search", arguments={"query": "unknown sample", "min_matches": 1,
                "folder_label": folder.name, "folder_fingerprint": folder_fingerprint(str(folder))})
            with self.assertRaisesRegex(ContinuityError, "evidence criteria unmet"):
                self.store().execute_verified_bound_step(cid, step_id=step_id, expected_revision=2,
                    authorize_documents_search=True, authorize_record_completion=True, documents_folder=str(folder))
            rev = self.store().get(cid)["checkpoint_revision"]
            data.update(step_id=step_id, expected_revision=rev)
            replan = self.fx.scope["api_composition_propose_replan"]()
            for result in (plan, replan):
                self.assertIsInstance(result, dict, result)
                self.assertFalse(result["authorization_granted"])
                self.assertFalse(result["validated"]["executable"])
            self.assertEqual(gen.call_count, 2)
            for call in gen.call_args_list:
                prompt = call.args[0][0]["content"]
                self.assertIn(requirements["completion_condition"], prompt)
                self.assertIn(requirements["constraints"][-1], prompt)
                self.assertNotIn("Wrong project", prompt)
            data.update(expected_revision=0)
            for action in ("api_composition_propose", "api_composition_propose_replan"):
                self.assertEqual(self.fx.scope[action]()[1], 409)
            self.assertEqual(gen.call_count, 2)

    def test_too_large_requirements_never_truncate_or_replace_the_last_good_checkpoint(self):
        before = self.fx.read()
        checkpoint = self.store().get_checkpoint(self.fx.cid)
        self.fx.edit(self.fx.requirements_edit(before, ["📒" * 400] * 3, "Review"), 400)
        self.assertEqual(self.fx.read(), before)
        self.assertEqual(self.store().get_checkpoint(self.fx.cid), checkpoint)
        with patch.object(self.fx.chat, "PROMPT_BYTE_CAP", 3000), patch.object(
                self.fx.chat.LocalOllama, "_request", side_effect=AssertionError("No model call")):
            error, status = self.fx.scope["_contained_local_model_chat"](
                self.fx.panel, "What remains?", conversation_id=self.fx.cid, allow_calculator=False)
        self.assertEqual(status, 400)
        self.assertIn("prompt limit", error["error"])
        self.assertEqual(error["tools_executed"], [])
        self.assertIsNone(error["reply"])
