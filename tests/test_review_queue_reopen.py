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
