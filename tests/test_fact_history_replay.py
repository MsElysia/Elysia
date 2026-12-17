"""Offline regression for corrected facts in resumed contained chat."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_grounded_answer_chat as fixture


class CorrectedFactReplay(unittest.TestCase):
    def setUp(self):
        self.chat = fixture.GroundedAnswerChat()
        self.chat.setUpClass()
        self.addCleanup(self.chat.doCleanups)
        self.chat.setUp()

    def capture(self, question, reply):
        chat = self.chat
        with patch.object(chat.model, "generate", return_value=json.dumps({"answer": reply})) as generate:
            result = chat.scope["_contained_local_model_chat"](
                chat.panel, question, allow_calculator=False, conversation_id=chat.cid)
        generate.assert_called_once()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["conversation_id"], chat.cid)
        self.assertFalse(result["tools_executed"])
        self.assertFalse(result["memory_written"])
        self.assertEqual(result["reply"], reply)
        messages = generate.call_args.args[0]
        return json.loads(messages[-1]["content"]), json.dumps(messages)

    def test_corrected_citation_after_checkpoint_switch_and_reopen(self):
        from project_guardian import restricted_runtime_adapter as runtime

        chat = self.chat
        original = chat.cid
        source = chat.save(125)
        old = f"The saved price for Atlas was $125. Source {source} revision 1."
        current = f"The saved price for Atlas was $275. Source {source} revision 2."
        ordinary = "Let's use a short checklist."
        elsewhere = "A sunflower grows in the courtyard."
        self.assertEqual(chat.ask(fixture.LOOKUP, old)[0]["reply"], old)
        before, _ = self.capture(fixture.GREETING, ordinary)
        self.assertIn(old, [m["content"] for m in before["recent_conversation"]])
        original_messages = chat.store().get(original)["messages"]
        self.assertEqual(original_messages[1]["source_references"][0]["revision"], "1")
        self.assertEqual(chat.save(275, source), source)
        checkpoint = chat.store().write_checkpoint(original, reason="operator")

        chat.cid = chat.store().create()["conversation_id"]
        self.assertEqual(chat.ask(fixture.GREETING, elsewhere)[0]["reply"], elsewhere)
        root = Path(chat.panel.orchestrator.config["disposable_root"])
        principal = runtime.LocalPrincipal("dashboard-operator", "offline", runtime.OPERATOR_FACT_PERMISSIONS)
        chat.adapter = runtime.RestrictedRuntimeAdapter(
            principals=[principal], memory_filepath=str(root / "memory.json"))
        chat.cid = original
        self.assertEqual(chat.store().get_checkpoint(original), checkpoint)

        lookup, lookup_prompt = self.capture(fixture.LOOKUP, current)
        evidence = lookup["context_bundle"]["evidence"]
        self.assertEqual([(r["source_id"], r["revision"]) for r in evidence], [(source, 2)])
        self.assertIn("$275", json.dumps(evidence))
        followup, followup_prompt = self.capture(fixture.GREETING, "Hello again.")
        self.assertFalse(followup["context_bundle"]["evidence"])
        self.assertIn(current, [m["content"] for m in followup["recent_conversation"]])
        history = chat.store().get(original)["messages"]
        self.assertEqual(history[:len(original_messages)], original_messages)
        self.assertEqual(history[-3]["source_references"][0]["revision"], "2")
        for turn, payload, prompt in (("lookup", lookup, lookup_prompt),
                                      ("unrelated", followup, followup_prompt)):
            with self.subTest(turn=turn):
                recent = [m["content"] for m in payload["recent_conversation"]]
                self.assertIn(ordinary, recent)
                self.assertNotIn(elsewhere, prompt)
                self.assertFalse("$125" in prompt or f"{source} revision 1" in prompt,
                                 f"Superseded citation in model input. Recent history was {recent!r}")



    def test_repeated_amount_and_separately_supported_reply(self):
        chat = self.chat
        source = chat.save(125)
        chat.ask(fixture.LOOKUP, f"The saved price is $125. Source {source} revision 1.")
        draft = "Offer to supply the equipment for $125."
        chat.ask("Draft the Atlas offer.", draft)
        note = "Check room 125 after lunch."
        chat.ask("Give me a reminder.", note)
        chat.save(275, source)
        # The original citation may just have left the eight-message prompt.
        for n in range(3):
            chat.store().append_message(chat.cid, role="system", content="system marker")
            chat.store().append_message(chat.cid, role="user", content=f"Reminder {n}")
        chat.store().append_message(chat.cid, role="user", content="Confirm receipt")
        payload, prompt = self.capture("Summarize Atlas.", "Ready.")
        self.assertNotIn(draft, prompt)
        self.assertIn(note, prompt)
        self.assertNotIn("system marker", prompt)
        self.assertLessEqual(len(payload["recent_conversation"]), 8)
        self.assertIn(draft, json.dumps(chat.store().get(chat.cid)))
        # Independent current evidence for the same amount remains usable.
        other = chat.save(125)
        independent = f"Other record: $125. Source {other} revision 1."
        chat.ask(fixture.LOOKUP, independent)
        _, prompt = self.capture("Summarize Atlas.", "Done.")
        self.assertIn(independent, prompt)

    def test_history_get_is_a_view_and_missing_snapshots_fail_closed(self):
        import ast
        chat = self.chat
        source = chat.save(125)
        old = f"Atlas is $125. Source {source} revision 1."
        chat.ask(fixture.LOOKUP, old)
        path = fixture.ROOT / "project_guardian/ui_control_panel.py"
        route = next(n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                     if isinstance(n, ast.FunctionDef) and n.name == "api_conversation_detail")
        route.decorator_list = []
        scope = dict(chat.scope, self=chat.panel)
        scope["request"].method = "GET"
        exec(compile(ast.Module([route], type_ignores=[]), str(path), "exec"), scope)

        def read():
            result = scope["api_conversation_detail"](chat.cid)
            self.assertFalse(result["authorization_inherited"])
            row = result["conversation"]["messages"][-1]
            self.assertEqual(row["content"], old)
            return row.get("fact_history_status")

        original = chat.store().get(chat.cid)
        self.assertIsNone(read())
        with patch.object(chat.adapter, "current_fact_snapshots", side_effect=OSError("offline")):
            self.assertEqual(read(), "unverified")
            assembled = chat.store().assemble_model_context(chat.cid, "Continue")
            self.assertNotIn(old, json.dumps(assembled))
        chat.save(275, source)
        self.assertEqual(read(), "changed")
        self.assertEqual(chat.store().get(chat.cid), original)

    def test_legacy_truncated_and_ambiguous_history_is_never_support(self):
        chat = self.chat
        source = chat.save(125)
        old = f"Atlas is $125. Source {source} revision 1."
        chat.ask(fixture.LOOKUP, old)
        store = chat.store()
        msg = store.get(chat.cid)["messages"][-1]
        ref = msg["source_references"][0]
        for refs in (None, [], [dict(ref, revision="01")], [dict(ref, chunk_id="wrong")],
                     [dict(ref, source_sha256="0"*64)], [ref, ref], [{}]):
            with self.subTest(refs=refs):
                altered = dict(msg, source_references=refs)
                self.assertTrue(store.reviewed_messages([altered])[0].get("fact_history_status"))
        with patch.object(chat.adapter, "current_fact_snapshots", return_value=chat.adapter.current_fact_snapshots()*2):
            self.assertEqual(store.reviewed_messages([msg])[0]["fact_history_status"], "unverified")
        for bundle in ({"query":"Review project Nova"}, {"project_ambiguity":{"requires_clarification":True}},
                       {"evidence_budget":{"status":"incomplete"}}):
            projected = store.assemble_model_context(chat.cid, "Look again", memory_bundle=bundle)
            self.assertNotIn(old, json.dumps(projected))
        store.append_message(chat.cid, role="assistant", content="Prior amount $125 " + "x"*1800 + old)
        chat.save(275, source)
        self.assertNotIn("$125", json.dumps(store.assemble_model_context(chat.cid, "Reminder")))

    def test_dollar_echoes_and_unbound_text_are_not_current_evidence(self):
        chat = self.chat
        source = chat.save(125)
        old = f"Atlas rate $125. Source {source} revision 1."
        chat.ask(fixture.LOOKUP, old)
        store = chat.store()
        row = store.get(chat.cid)["messages"][-1]
        with self.subTest("missing citation"):
            detached = dict(row, content="Atlas rate $999.")
            self.assertEqual(store.reviewed_messages([detached])[0].get("fact_history_status"),
                             "unverified")
        with self.subTest("no bundle"):
            self.assertNotIn(old, json.dumps(store.assemble_model_context(chat.cid, "Review project Nova")))
        chat.save(275, source)
        for amount in ("$125.00", "125 dollars", "USD 125.0", "125 USD"):
            with self.subTest(amount=amount):
                draft = {"role": "assistant", "content": f"The estimate was {amount}."}
                self.assertEqual(store.reviewed_messages([row, draft])[1].get("fact_history_status"),
                                 "unverified")

    def test_unrelated_chat_does_not_read_facts_for_review(self):
        chat = self.chat
        store = chat.store()
        store.append_message(chat.cid, role="assistant", content="An ordinary reply.")
        with patch.object(chat.adapter, "current_fact_snapshots") as snapshots:
            data = store.assemble_model_context(chat.cid, "Hello")
            snapshots.assert_not_called()
        self.assertIn("An ordinary reply.", json.dumps(data))


if __name__ == "__main__":
    unittest.main()
