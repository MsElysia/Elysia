import json
import tempfile
import unittest
from pathlib import Path

from project_guardian.review_queue import ReviewQueue


class ReviewQueueReopenTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.queue_file = Path(self.tempdir.name) / "review_queue.jsonl"
        self.queue = ReviewQueue(self.queue_file)

    def tearDown(self):
        self.tempdir.cleanup()

    def _enqueue(self, component):
        return self.queue.enqueue(component, "review", {"synthetic": True})

    def _append(self, value):
        with self.queue_file.open("a", encoding="utf-8") as stream:
            if isinstance(value, str):
                stream.write(value + "\n")
            else:
                stream.write(json.dumps(value) + "\n")

    def test_reopen_uses_latest_state_and_preserves_original_bytes(self):
        finalized_id = self._enqueue("finalized")
        pending_id = self._enqueue("pending")
        original_bytes = self.queue_file.read_bytes()

        self.assertTrue(self.queue.update_status(finalized_id, "approved", "operator", "done"))
        self.assertTrue(self.queue_file.read_bytes().startswith(original_bytes))

        reopened = ReviewQueue(self.queue_file)
        self.assertEqual([request.request_id for request in reopened.list_pending()], [pending_id])
        self.assertEqual(reopened.get_request(finalized_id).status, "approved")

    def test_extra_audit_fields_and_malformed_siblings_do_not_break_reopen(self):
        sibling_id = self._enqueue("valid-sibling")
        sibling = self.queue.get_request(sibling_id).to_dict()
        sibling.update({"approver": "legacy", "notes": "audit", "updated_at": "legacy"})
        self._append("not-json")
        self._append(["wrong", "shape"])
        damaged = dict(sibling)
        damaged["request_id"] = []
        self._append(damaged)
        self._append(sibling)

        reopened = ReviewQueue(self.queue_file)
        self.assertEqual([request.request_id for request in reopened.list_pending()], [sibling_id])
        self.assertEqual(reopened.get_request(sibling_id).component, "valid-sibling")

    def test_malformed_update_cannot_revive_or_grant(self):
        ambiguous_id = self._enqueue("ambiguous-pending")
        malformed = self.queue.get_request(ambiguous_id).to_dict()
        malformed["context"] = "not-a-dict"
        self._append(malformed)

        finalized_id = self._enqueue("finalized")
        self.assertTrue(self.queue.update_status(finalized_id, "denied"))
        reversal = self.queue.get_request(finalized_id).to_dict()
        reversal["status"] = "pending"
        self._append(reversal)

        reopened = ReviewQueue(self.queue_file)
        self.assertNotIn(ambiguous_id, [request.request_id for request in reopened.list_pending()])
        self.assertNotIn(finalized_id, [request.request_id for request in reopened.list_pending()])
        self.assertEqual(reopened.get_request(finalized_id).status, "denied")

    def test_ambiguity_is_sticky_after_exact_pending_or_final_replay(self):
        request_id = self._enqueue("ambiguous")
        sibling_id = self._enqueue("sibling")
        original = self.queue.get_request(request_id).to_dict()
        malformed = dict(original)
        malformed["context"] = None
        self._append(malformed)
        self._append(original)
        final = dict(original)
        final["status"] = "approved"
        self._append(final)

        reopened = ReviewQueue(self.queue_file)
        before = self.queue_file.read_bytes()
        self.assertIsNone(reopened.get_request(request_id))
        self.assertEqual([request.request_id for request in reopened.list_pending()], [sibling_id])
        self.assertFalse(reopened.update_status(request_id, "approved"))
        self.assertEqual(self.queue_file.read_bytes(), before)

    def test_request_identity_is_immutable_and_orphan_final_is_rejected(self):
        pending_id = self._enqueue("identity")
        conflicting = self.queue.get_request(pending_id).to_dict()
        conflicting["context"] = {"synthetic": False}
        self._append(conflicting)

        conflicting_final_id = self._enqueue("conflicting-final")
        conflicting_final = self.queue.get_request(conflicting_final_id).to_dict()
        conflicting_final["context"] = {"synthetic": False}
        conflicting_final["status"] = "approved"
        self._append(conflicting_final)

        orphan = dict(conflicting)
        orphan["request_id"] = "legacy-orphan-id"
        orphan["status"] = "denied"
        self._append(orphan)

        reopened = ReviewQueue(self.queue_file)
        self.assertIsNone(reopened.get_request(pending_id))
        self.assertIsNone(reopened.get_request(conflicting_final_id))
        self.assertIsNone(reopened.get_request("legacy-orphan-id"))
        self.assertEqual(reopened.list_pending(), [])

    def test_exact_duplicate_pending_and_matching_final_are_valid(self):
        request_id = self._enqueue("valid-transition")
        original = self.queue.get_request(request_id).to_dict()
        duplicate = dict(original)
        duplicate.update({"approver": "legacy", "notes": "duplicate", "updated_at": "legacy"})
        self._append(duplicate)

        reopened = ReviewQueue(self.queue_file)
        self.assertEqual([request.request_id for request in reopened.list_pending()], [request_id])
        self.assertTrue(reopened.update_status(request_id, "approved", "operator"))
        final = ReviewQueue(self.queue_file).get_request(request_id)
        self.assertIsNotNone(final)
        self.assertEqual(final.status, "approved")
        self.assertEqual(final.context, original["context"])

    def test_decisions_are_monotonic_and_invalid_status_does_not_append(self):
        request_id = self._enqueue("decision")
        before_invalid = self.queue_file.read_bytes()
        self.assertFalse(self.queue.update_status(request_id, "pending"))
        self.assertFalse(self.queue.update_status(request_id, "invalid"))
        self.assertEqual(self.queue_file.read_bytes(), before_invalid)

        self.assertTrue(self.queue.update_status(request_id, "approved"))
        after_approval = self.queue_file.read_bytes()
        self.assertFalse(self.queue.update_status(request_id, "denied"))
        self.assertEqual(self.queue_file.read_bytes(), after_approval)
        self.assertEqual(ReviewQueue(self.queue_file).get_request(request_id).status, "approved")


if __name__ == "__main__":
    unittest.main()
