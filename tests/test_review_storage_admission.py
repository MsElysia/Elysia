"""Durable review decisions must refuse inadmissible synthetic storage."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from project_guardian.approval_store import ApprovalStore
from project_guardian.review_queue import ReviewQueue
from project_guardian.ui import app as ui


def link(destination, target, *, directory=False, hard=False):
    try:
        if hard:
            os.link(target, destination)
        else:
            destination.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        raise unittest.SkipTest("Link fixture unavailable") from exc


class TestReviewStorageAdmission(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.queue = ReviewQueue(self.root / "queue" / "reviews.jsonl")
        self.store = ApprovalStore(self.root / "authority" / "approvals.json")
        self.client = TestClient(ui.app, client=("127.0.0.1", 12345))
        for name, replacement in (("review_queue", self.queue), ("approval_store", self.store)):
            p = patch.object(ui, name, replacement)
            p.start()
            self.addCleanup(p.stop)
        self.prior = self.queue.enqueue("Synthetic", "draft_review", {"draft": "prior"})
        self.pending = self.queue.enqueue("Synthetic", "draft_review", {"draft": "pending"})
        self.assertEqual(self.post(self.prior, "deny").status_code, 200)

    def post(self, request_id, decision):
        return self.client.post(f"/reviews/{request_id}/{decision}", data={"notes": "synthetic"})

    def snapshot(self):
        return (self.queue.queue_file.read_bytes(), self.store.store_file.read_bytes())

    def refuse_both(self):
        before = self.snapshot()
        for decision in ("deny", "approve"):
            response = self.post(self.pending, decision)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(str(self.root), response.text)
            self.assertEqual(self.snapshot(), before)

    def test_redirected_queue_parent(self):
        directory = self.queue.queue_file.parent
        separate = self.root / "separate-queue"
        directory.rename(separate)
        (separate / "sentinel").write_bytes(b"unrelated")
        link(directory, separate, directory=True)
        self.refuse_both()
        self.assertEqual((separate / "sentinel").read_bytes(), b"unrelated")
        self.assertEqual(self.client.get(f"/reviews/{self.pending}").status_code, 503)

    def test_redirected_approval_parent(self):
        directory = self.store.store_file.parent
        separate = self.root / "separate-authority"
        directory.rename(separate)
        (separate / "sentinel").write_bytes(b"unrelated")
        link(directory, separate, directory=True)
        self.refuse_both()
        self.assertEqual((separate / "sentinel").read_bytes(), b"unrelated")

    def _redirect_leaf(self, filename, hard):
        original = self.root / "original"
        filename.rename(original)
        link(filename, original, hard=hard)
        before = original.read_bytes()
        self.refuse_both()
        self.assertEqual(original.read_bytes(), before)

    def test_queue_symlink(self):
        self._redirect_leaf(self.queue.queue_file, False)

    def test_queue_hardlink(self):
        self._redirect_leaf(self.queue.queue_file, True)

    def test_approval_symlink(self):
        self._redirect_leaf(self.store.store_file, False)

    def test_approval_hardlink(self):
        self._redirect_leaf(self.store.store_file, True)

    def _redirect_temp(self, hard):
        separate = self.root / "unrelated"
        separate.write_bytes(b"unrelated")
        link(self.store.store_file.with_suffix(".tmp"), separate, hard=hard)
        self.refuse_both()
        self.assertEqual(separate.read_bytes(), b"unrelated")

    def test_approval_temp_symlink(self):
        self._redirect_temp(False)

    def test_approval_temp_hardlink(self):
        self._redirect_temp(True)

    def test_approval_temp_directory(self):
        self.store.store_file.with_suffix(".tmp").mkdir()
        self.refuse_both()

    def test_direct_queue_enqueue_refuses_redirected_storage(self):
        directory = self.queue.queue_file.parent
        separate = self.root / "separate"
        directory.rename(separate)
        link(directory, separate, directory=True)
        before = self.queue.queue_file.read_bytes()
        with self.assertRaises(OSError):
            self.queue.enqueue("Synthetic", "draft_review", {})
        self.assertEqual(self.queue.queue_file.read_bytes(), before)

    def test_direct_queue_constructor_checks_before_creating_parent(self):
        separate = self.root / "separate"
        separate.mkdir()
        redirected = self.root / "linked"
        link(redirected, separate, directory=True)
        with self.assertRaises(OSError):
            ReviewQueue(redirected / "new" / "reviews.jsonl")
        self.assertFalse((separate / "new").exists())

    def test_direct_approval_constructor_checks_before_creating_parent(self):
        separate = self.root / "separate"
        separate.mkdir()
        redirected = self.root / "linked"
        link(redirected, separate, directory=True)
        with self.assertRaises(RuntimeError):
            ApprovalStore(redirected / "new" / "approvals.json")
        self.assertFalse((separate / "new").exists())

    def test_direct_queue_reads_and_transition_refuse_redirected_storage(self):
        original = self.root / "original-queue"
        self.queue.queue_file.rename(original)
        link(self.queue.queue_file, original)
        before = original.read_bytes()
        for operation in (
            self.queue.list_requests,
            self.queue.list_pending,
            lambda: self.queue.get_request(self.pending),
            lambda: self.queue.update_status(self.pending, "denied"),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(OSError):
                    operation()
                self.assertEqual(original.read_bytes(), before)

    def test_direct_approval_refuses_redirected_authority(self):
        self.assertEqual(self.post(self.pending, "approve").status_code, 200)
        original = self.root / "original-approval"
        self.store.store_file.rename(original)
        link(self.store.store_file, original)
        before = original.read_bytes()
        self.assertFalse(self.store.is_approved(self.pending, {"draft": "pending"}))
        for operation in (
            lambda: self.store.get_approval(self.pending),
            lambda: self.store.approve("synthetic-new"),
            lambda: self.store.deny("synthetic-new"),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(RuntimeError):
                    operation()
                self.assertEqual(original.read_bytes(), before)

    def test_first_use_with_redirected_temp_refuses_before_queue_write(self):
        first_store = ApprovalStore(self.root / "first-use" / "approvals.json")
        first_queue = ReviewQueue(self.root / "new-queue" / "reviews.jsonl")
        request_id = first_queue.enqueue("Synthetic", "draft_review", {})
        before = first_queue.queue_file.read_bytes()
        unrelated = self.root / "unrelated"
        unrelated.write_bytes(b"original")
        link(first_store.store_file.with_suffix(".tmp"), unrelated)
        with patch.object(ui, "approval_store", first_store), patch.object(ui, "review_queue", first_queue):
            self.assertEqual(self.post(request_id, "deny").status_code, 503)
        self.assertFalse(first_store.store_file.exists())
        self.assertEqual(first_queue.queue_file.read_bytes(), before)
        self.assertEqual(unrelated.read_bytes(), b"original")

    def test_queue_first_io_failure_preserves_history_and_requires_reconciliation(self):
        before_queue, before_store = self.snapshot()
        with patch.object(self.store, "_save_store", side_effect=OSError("synthetic write failure")):
            self.assertEqual(self.post(self.pending, "deny").status_code, 500)
        self.assertTrue(self.queue.queue_file.read_bytes().startswith(before_queue))
        self.assertEqual(self.queue.get_request(self.pending).status, "denied")
        self.assertEqual(self.store.store_file.read_bytes(), before_store)
        self.assertFalse(self.store.is_approved(self.pending))
        self.assertEqual(self.post(self.pending, "deny").status_code, 400)
        other = self.queue.enqueue("Synthetic", "draft_review", {})
        self.assertEqual(self.post(other, "deny").status_code, 503)

    def test_healthy_review_and_reopen(self):
        before_queue, before_store = self.snapshot()
        self.assertEqual(self.post(self.pending, "approve").status_code, 200)
        queue = ReviewQueue(self.queue.queue_file)
        store = ApprovalStore(self.store.store_file)
        self.assertEqual(queue.get_request(self.pending).status, "approved")
        self.assertTrue(store.is_approved(self.pending, {"draft": "pending"}))
        self.assertFalse(store.is_approved(self.pending, {"draft": "other"}))
        self.assertFalse(store.is_approved(self.prior))
        self.assertTrue(queue.queue_file.read_bytes().startswith(before_queue))
        self.assertEqual(json.loads(store.store_file.read_bytes())[self.prior],
                         json.loads(before_store)[self.prior])
        self.assertEqual(self.post(self.pending, "deny").status_code, 400)

    def test_missing_history_still_requires_restoration(self):
        original = self.root / "retained"
        self.store.store_file.rename(original)
        before = self.queue.queue_file.read_bytes()
        self.assertEqual(self.post(self.pending, "deny").status_code, 503)
        self.assertEqual(self.queue.queue_file.read_bytes(), before)
        self.assertFalse(self.store.store_file.exists())
        self.store.store_file.write_bytes(original.read_bytes())
        self.assertEqual(self.post(self.pending, "deny").status_code, 200)


if __name__ == "__main__":
    unittest.main()
