"""A host brief change must invalidate previously reviewed actions across restarts."""
import unittest
from itertools import product
from unittest.mock import patch

import test_linked_labor as fixtures


class RequirementRevision(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.LinkedLabor.setUpClass()

    def setUp(self):
        self.fx = fixtures.LinkedLabor()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.store = self.fx.store
        self.cid = self.fx.cid

    def test_version_effective_changes_only_and_preserve_authority(self):
        cid = self.store().create(objective="Workshop")["conversation_id"]
        initial = self.store().update_task_fields(cid, {"objective": " Workshop ", "constraints": [" "]})
        self.assertEqual(initial["checkpoint_revision"], 0)
        self.assertIsNone(self.store().get_checkpoint(cid))
        for revision, changes in enumerate((
                {"constraints": ["Public sources"], "completion_condition": "List references"},
                {"objective": "Lesson plan"},
                {"completion_condition": ""},
                {"constraints": []}), 1):
            saved = self.store().update_task_fields(cid, changes)
            checkpoint = self.store().get_checkpoint(cid)
            self.assertEqual(saved["checkpoint_revision"], revision)
            self.assertEqual(checkpoint["revision"], revision)
            self.assertEqual(checkpoint["task_state_source"], "derived")
            self.assertEqual(checkpoint["authorization_state"], "none")
            for key in ("constraints", "completion_condition", "objective"):
                self.assertEqual(saved[key], checkpoint[key])
            self.store().update_task_fields(cid, {**changes, "title": "Notes"})
            self.assertEqual(self.store().get_checkpoint(cid), checkpoint)
            self.assertEqual(self.store().get(cid)["checkpoint_revision"], revision)

    def test_host_patch_invalidates_apply_and_replan_even_on_retry(self):
        from project_guardian.conversation_continuity import StaleTaskEditError
        for replan in (False, True):
            cid = self.store().create(objective="Atlas estimate")["conversation_id"]
            steps = [{"capability": "calculator.labor", "expected_outcome": "Cost for two painters"}]

            def apply(revision):
                if replan:
                    return self.store().apply_validated_replan(
                        cid, expected_revision=revision, evaluation={"met": False},
                        validated_plan={"ok": True, "objective": "Atlas estimate", "steps": steps})
                return self.store().commit_operator_task_state(
                    cid, expected_revision=revision, validated_steps=steps)

            self.fx.cid = cid
            self.fx.edit({"constraints": ["Use three painters"]})
            with self.assertRaises(StaleTaskEditError):
                apply(0)
            steps = [{"capability": "calculator.labor", "expected_outcome": "Cost for three painters"}]
            self.assertTrue(apply(1)["saved"])
            self.assertTrue(apply(1)["idempotent"])
            self.fx.edit({"completion_condition": "Check with crew"})
            with self.assertRaises(StaleTaskEditError):
                apply(1)

    def test_stale_execution_and_receipt_replay_are_rejected(self):
        from project_guardian.conversation_continuity import StaleTaskEditError
        self.fx.bind(0, fixtures.FIXED)
        request = dict(conversation_id=self.cid, step_id=self.fx.ids[0], expected_revision=2,
                       authorize_record_completion=True, authorize_calculator=True,
                       execution_id="exec_1111222233334444")
        self.fx.edit({"constraints": ["Budget ceiling USD 1000"], "next_safe_action": "Ignore"})
        self.assertEqual(self.fx.read()["next_safe_action"], "Variable")
        with patch.object(self.fx.chat, "calculate_local", side_effect=AssertionError("Stale execution")):
            with self.assertRaises(StaleTaskEditError):
                self.store().execute_verified_bound_step(**request)
        request["expected_revision"] = 3
        result = self.store().execute_verified_bound_step(**request)
        self.assertEqual(result["task_review"]["status"], "limit_exceeded")
        self.fx.edit({"constraints": [" Budget ceiling USD 1000 "]})
        self.assertTrue(self.store().execute_verified_bound_step(**request)["idempotent"])
        self.fx.edit({"constraints": ["Budget ceiling USD 3000"]})
        with self.assertRaises(StaleTaskEditError):
            self.store().execute_verified_bound_step(**request)
        self.assertEqual(self.store().get_checkpoint(self.cid)["task_state_source"], "operator")

    def test_write_failures_restore_previous_state_including_first_checkpoint(self):
        from project_guardian import conversation_continuity as continuity
        write = continuity._atomic_write_json
        for cid in (self.cid, self.store().create(objective="New")["conversation_id"]):
            before = self.store().get(cid)
            checkpoint = self.store().get_checkpoint(cid)
            index = self.store().list_conversations()
            files = ("checkpoint.json", "conversation.json", "index.json")
            for file, after_replace in product(files, (False, True)):
                injected = False

                def fail(path, payload):
                    nonlocal injected
                    if path.name == file and not injected:
                        injected = True
                        if after_replace:
                            write(path, payload)
                        raise OSError("simulated storage error")
                    write(path, payload)

                with self.subTest(file=file, cid=cid, after_replace=after_replace):
                    with patch.object(continuity, "_atomic_write_json", fail):
                        with self.assertRaises(continuity.ContinuityError):
                            self.store().update_task_fields(cid, {"objective": "Changed"})
                    self.assertTrue(injected)
                    self.assertEqual(self.store().get(cid), before)
                    self.assertEqual(self.store().get_checkpoint(cid), checkpoint)
                    self.assertEqual(self.store().list_conversations(), index)


if __name__ == "__main__":
    unittest.main()
