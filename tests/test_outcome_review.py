"""Offline checks separating verified tool receipts from saved task criteria."""
import json
import runpy
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CALC = "calculator.labor"
SEARCH = "local.documents.search"
LIMIT = dict(constraints=["Budget ceiling USD 1700"], completion_condition="Confirm before quoting")


class OutcomeReview(unittest.TestCase):
    def setUp(self):
        if "project_guardian" not in sys.modules:
            package = types.ModuleType("project_guardian")
            package.__path__ = [str(ROOT / "project_guardian")]
            self.enterContext(patch.dict(sys.modules, project_guardian=package))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("No network")))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def store(self):
        from project_guardian.composition_outcome_feedback import OutcomeFeedbackStore, resolve_outcome_feedback_root
        from project_guardian.conversation_continuity import ConversationStore, resolve_conversation_root
        feedback = OutcomeFeedbackStore(resolve_outcome_feedback_root(self.root),
                                        min_attempts=10, min_task_instances=3)
        return ConversationStore(resolve_conversation_root(self.root), outcome_store=feedback)

    def bind(self, capability, arguments, objective, step, **criteria):
        store = self.store()
        cid = store.create(objective=objective, **criteria)["conversation_id"]
        saved = store.commit_operator_task_state(cid, expected_revision=0,
                                                 outstanding_steps=[step], next_safe_action=step)
        sid = saved["conversation"]["task_steps"][0]["step_id"]
        bound = store.bind_operator_step(cid, step_id=sid, expected_revision=1,
                                         capability=capability, arguments=arguments)
        return dict(conversation_id=cid, step_id=sid, authorize_record_completion=True,
                    expected_revision=bound["conversation"]["checkpoint_revision"])

    def calculate(self, rate=40, **criteria):
        args = dict(hourly_rate_usd=str(rate), painters=2, days=3, hours_per_day=8)
        request = self.bind(CALC, args, "Prepare a quote", "Calculate labor", **criteria)
        request["authorize_calculator"] = True
        result = self.store().execute_verified_bound_step(**request)
        self.assertTrue(result["verified"])
        self.assertEqual(result["receipt"]["result"], str(48 * rate))
        return request, result

    def check_review(self, request, result, status):
        cid, sid = request["conversation_id"], request["step_id"]
        self.assertEqual(result["task_review"]["status"], status)
        self.assertTrue(result["receipt"]["verified"])
        replay = self.store().execute_verified_bound_step(
            **request, execution_id=result["receipt"]["execution_id"])
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["task_review"]["status"], status)
        self.assertEqual(replay["checkpoint"]["revision"], request["expected_revision"] + 1)
        step = next(s for s in self.store().get(cid)["task_steps"] if s["step_id"] == sid)
        self.assertEqual((step["status"], step["verification_status"]), ("completed", "verified"))
        report = self.store().evaluate_bound_step(cid, step_id=sid)
        self.assertFalse(report["authorization_granted"])
        self.assertFalse(report["authorization_inherited"])
        self.assertIs(report["evaluation"]["met"], True)
        self.assertEqual(report["evaluation"]["task_review"]["status"], status)

    def check_unassessed(self, count):
        exported = self.store().outcome_store.export_store()
        self.assertFalse(exported["authorization_granted"])
        self.assertEqual(exported["entry_count"], count)
        self.assertEqual(len({e["receipt_id"] for e in exported["entries"]}), count)
        self.assertEqual(len({e["task_instance_id"] for e in exported["entries"]}), count)
        for entry in exported["entries"]:
            self.assertEqual(entry["verification_status"], "verified")
            self.assertIsNone(entry["success"])
            self.assertIsNone(entry["strategy_context"]["completion_condition_met"])
            self.assertIs(entry["counts_toward_reliability"], False)

    def rank(self):
        from project_guardian.composition_outcome_feedback import build_strategy_context
        ranked, = self.store().outcome_store.rank_capabilities(
            [CALC], strategy_context=build_strategy_context(CALC))
        self.assertFalse(ranked["authorization_granted"])
        return ranked

    def test_verified_cost_is_separate_from_budget_and_confirmation_after_restart(self):
        self.check_review(*self.calculate(**LIMIT), "limit_exceeded")
        self.check_review(*self.calculate(rate=35, **LIMIT), "review_required")
        self.check_unassessed(2)

    def test_constraint_alone_requires_review_even_without_a_completion_condition(self):
        request, result = self.calculate(constraints=["Use rates approved by the coordinator"])
        self.check_review(request, result, "review_required")
        self.check_unassessed(1)

    def test_ten_overruns_do_not_supply_a_measured_history_bonus(self):
        for rate in range(40, 50):
            self.calculate(rate, **LIMIT)
        self.check_unassessed(10)
        ranked = self.rank()
        self.assertEqual(ranked["stats"]["sample_size"], 0)
        self.assertEqual(ranked["reliability"], "unknown")
        self.assertEqual(ranked["history_bonus"], 0)

    def test_ordinary_verified_steps_still_earn_the_bonus_at_ten(self):
        for rate in range(40, 49):
            self.calculate(rate)
        self.assertEqual(self.rank()["history_bonus"], 0)
        self.calculate(49)
        ranked = self.rank()
        self.assertEqual(ranked["recommendation_basis"], "measured_history")
        self.assertEqual(ranked["history_bonus"], 100)
        for field in ("sample_size", "task_instance_count", "verified_success_count"):
            self.assertEqual(ranked["stats"][field], 10)

    def test_old_conversation_wins_are_quarantined_without_rewriting_history(self):
        for rate in range(40, 50):
            self.calculate(rate)
        store = self.store().outcome_store
        payload = json.loads(store.path.read_text(encoding="utf-8"))
        for i, row in enumerate(payload["entries"]):
            row.pop("assessment", None)
            # Older conversations never recorded constraints in the feedback file.
            if i % 2:
                row["strategy_context"]["completion_condition"] = "Verify the booking"
        store.path.write_text(json.dumps(payload), encoding="utf-8")
        before = store.path.read_bytes()
        self.check_unassessed(10)
        stats = self.rank()["stats"]
        self.assertEqual((stats["unassessed_count"], stats["sample_size"]), (10, 0))
        old = payload["entries"][1]
        retried = store.ingest_receipt(
            {"execution_id": old["receipt_id"], "capability": CALC, "verified": True},
            evaluation={"met": True}, conversation_id=old["task_instance_id"],
            strategy_context={**old["strategy_context"], "task_class": old["task_class"]})
        self.assertTrue(retried["idempotent"])
        self.assertEqual(store.path.read_bytes(), before)

    def test_strategy_context_alone_retains_review_scope_without_copying_task_text(self):
        from project_guardian.composition_outcome_feedback import build_strategy_context
        store = self.store().outcome_store
        for i, criteria in enumerate((LIMIT, {"constraints": ["Private task detail"]})):
            ctx = build_strategy_context(CALC, conversation=criteria, completion_condition_met=True)
            self.assertIsNone(ctx["completion_condition_met"])
            store.ingest_receipt({"execution_id": "exec_" + str(i)*16, "capability": CALC, "verified": True},
                                 evaluation={"met": True}, strategy_context=ctx,
                                 conversation_id="conv_" + str(i)*16)
        self.check_unassessed(2)
        raw = store.path.read_text(encoding="utf-8")
        self.assertNotIn("Confirm before quoting", raw)
        self.assertNotIn("Private task detail", raw)

    def test_only_explicit_unambiguous_currency_supports_a_definite_overrun(self):
        from project_guardian.conversation_continuity import task_review
        for rule in ("Budget ceiling USD 1700", "Budget ceiling: $1,700.00"):
            review = task_review({"constraints": [rule]}, amount_usd="1700.01")
            self.assertEqual(review["status"], "limit_exceeded")
            self.assertIn("USD 0.01", review["message"])
            self.assertIsNone(review["completion_condition_met"])
            self.assertFalse(review["authorization_granted"])
            self.assertEqual(task_review({"constraints": [rule]}, amount_usd="1700")["status"], "review_required")
        for rules in (["Budget ceiling 1700"], ["Budget ceiling EUR 1700"],
                      ["Budget ceiling USD 1700 per month"], ["Budget ceiling USD 1700", "Budget ceiling USD 2000"]):
            self.assertEqual(task_review({"constraints": rules}, amount_usd="1920")["status"], "review_required")
        self.assertIn("currency", task_review({"constraints": ["Budget ceiling 1700"]}, amount_usd="1920")["message"])

    def test_replay_requires_fresh_grant_and_same_document_folder(self):
        from project_guardian.conversation_continuity import ContinuityError
        for req in (self.search_request("Seating capacity"), self.calculate(**LIMIT)[0]):
            store = self.store()
            if req.get("authorize_documents_search"):
                store.execute_verified_bound_step(**req)
            cid = req["conversation_id"]
            record = store.get(cid)
            req["execution_id"] = record["task_steps"][0]["execution_receipt_id"]
            grant = "authorize_calculator" if req.get("authorize_calculator") else "authorize_documents_search"
            with self.assertRaisesRegex(ContinuityError, "not authorized"):
                store.execute_verified_bound_step(**{**req, grant: False})
            if grant == "authorize_documents_search":
                with self.assertRaisesRegex(ContinuityError, "fingerprint"):
                    store.execute_verified_bound_step(**{**req, "documents_folder": str(self.root)})
            self.assertEqual(record, store.get(cid))

    def test_aggregate_and_dependencies_must_still_verify(self):
        store = self.store()
        cid = store.create(objective="Event budget", **LIMIT)["conversation_id"]
        saved = store.commit_operator_task_state(cid, expected_revision=0,
                    outstanding_steps=["Setup", "Teardown", "Total"], next_safe_action="Setup")
        ids = [s["step_id"] for s in saved["conversation"]["task_steps"]]
        for i, sid in enumerate(ids):
            args = ({"source_step_ids": ids[:2]} if i == 2 else
                    dict(hourly_rate_usd="40", painters=1, days=3, hours_per_day=8))
            bound = store.bind_operator_step(cid, step_id=sid, expected_revision=2*i+1,
                        capability="compose.aggregate_usd" if i == 2 else CALC, arguments=args)
            request = dict(conversation_id=cid, step_id=sid, authorize_record_completion=True,
                           authorize_compose_aggregate=i == 2, authorize_calculator=i != 2,
                           expected_revision=bound["conversation"]["checkpoint_revision"])
            result = store.execute_verified_bound_step(**request)
        self.check_review(request, result, "limit_exceeded")
        saved = store.get(cid)
        self.assertIn("220.00", self.store().review_result(saved)["message"])
        saved["task_steps"][0]["result_reference"]["amount_usd"] = "777777"
        self.assertEqual(store.review_result(saved)["status"], "review_required")
        self.assertEqual(store.review_result(saved, saved["task_steps"][0])["status"], "review_required")

    def test_saved_document_amounts_never_trigger_comparison_without_current_evidence(self):
        fixtures = runpy.run_path(str(ROOT / "tests" / "test_resumed_document_totals.py"))
        fixture = fixtures["ResumedTotals"]()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.store.update_task_fields(fixture.cid, {"constraints": ["Budget ceiling USD 180"]})
        (fixture.folder / "Travel.txt").write_text("Travel USD 10", encoding="utf-8")
        record = fixture.store.get(fixture.cid)
        self.assertEqual(fixture.store.review_result(record)["status"], "review_required")

    def search_request(self, query):
        from project_guardian.local_documents_search import folder_fingerprint
        folder = self.root / "venues"
        folder.mkdir()
        (folder / "hall.txt").write_text("Seating capacity: 72. Booking pending.", encoding="utf-8")
        args = dict(query=query, min_matches=1, folder_label=folder.name,
                    folder_fingerprint=folder_fingerprint(str(folder)))
        request = self.bind(SEARCH, args, "Arrange a reunion", "Find venue details",
                            completion_condition="Confirm a booking for at least 100 guests")
        return dict(request, documents_folder=str(folder), authorize_documents_search=True)

    def test_verified_search_does_not_confirm_booking(self):
        request = self.search_request("Seating capacity")
        result = self.store().execute_verified_bound_step(**request)
        self.assertEqual(result["receipt"]["match_count"], 1)
        self.check_review(request, result, "review_required")
        self.check_unassessed(1)

    def test_denied_search_is_not_an_attempt_and_missing_evidence_remains_a_failure(self):
        from project_guardian.conversation_continuity import ContinuityError
        request = self.search_request("Confirmed reservation")
        for grant in ("authorize_documents_search", "authorize_record_completion"):
            with self.assertRaisesRegex(ContinuityError, "not authorized"):
                self.store().execute_verified_bound_step(**{**request, grant: False})
        self.assertEqual(self.store().outcome_store.export_store()["entry_count"], 0)
        with self.assertRaisesRegex(ContinuityError, "evidence criteria unmet"):
            self.store().execute_verified_bound_step(**request)
        cid = request["conversation_id"]
        self.assertEqual(self.store().get(cid)["task_steps"][0]["status"], "pending")
        report = self.store().evaluate_bound_step(cid, step_id=request["step_id"])
        self.assertFalse(report["evaluation"]["met"])
        stats = self.store().outcome_store.stats_for(SEARCH)
        self.assertEqual(stats["failure_count"], 1)
        self.assertEqual(stats["failure_class_counts"]["insufficient_evidence"], 1)


if __name__ == "__main__":
    unittest.main()
